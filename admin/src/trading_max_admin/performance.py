"""Aggregate UTC buckets for the dashboard and weekly digest."""

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from html import escape

DAY = 86400
WEEK = 7 * DAY
USD = 10**9
API = (50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000)
JOB = (10, 30, 60, 120, 300, 600, 900, 1800)
GROUPS = {
    "stream": "MaxAI 与估值流首响应",
    "overview": "总览",
    "holdings": "持仓",
    "analysis": "分析",
    "review": "复盘",
    "research": "研究",
    "sectors": "板块",
    "settings": "设置",
    "jobs": "任务和刷新",
    "other": "其他",
}


def numbers(values):
    if not all(type(n) is int and 0 <= n < 2**63 for n in values):
        raise ValueError


def unpack(raw):
    instance = raw["instance"]
    if not isinstance(instance, str) or not instance:
        raise ValueError
    numbers([raw["hour"]])
    api, jobs, models = [], [], []
    for kind in ("api", "jobs"):
        for name, rows in raw[kind].items():
            for age, count, failed, *bins in rows:
                observed = (raw["hour"] - age) * 3600
                numbers([observed, age, count, failed])
                if age >= 48 or failed > count:
                    raise ValueError
                if kind == "api":
                    numbers(bins)
                    if len(bins) != 10 or sum(bins) != count:
                        raise ValueError
                    api.append((observed, name, instance, count, failed, json.dumps(bins)))
                else:
                    queue, run = [0] * 9, [0] * 9
                    for value in bins:
                        n, i = divmod(abs(value), 10)
                        numbers([n, i])
                        (queue if value < 0 else run)[i] = n
                    jobs.append((observed, name, count, failed, json.dumps(queue), json.dumps(run)))
    for day, provider, model, *usage in raw["models"]:
        numbers(usage)
        if len(usage) != 4 or not isinstance(provider, str) or not isinstance(model, str):
            raise ValueError
        observed = (date.fromisoformat(day) - date(1970, 1, 1)).days * DAY
        models.append((observed, provider, model, *usage))
    return api, jobs, models


def save(db, raw):
    if raw is None:
        return
    try:
        api, jobs, models = unpack(raw)
    except (TypeError, ValueError, IndexError, KeyError, AttributeError, OverflowError):
        return
    db.executemany("INSERT OR REPLACE INTO api_hours VALUES (?,?,?,?,?,?)", api)
    db.executemany("INSERT OR REPLACE INTO job_hours VALUES (?,?,?,?,?,?)", jobs)
    db.executemany("INSERT OR REPLACE INTO model_days VALUES (?,?,?,?,?,?,?)", models)


def percentile(bins, p=95):
    total = sum(bins)
    if total:
        seen = 0
        for i, n in enumerate(bins):
            seen += n
            if seen * 100 >= p * total:
                return i
    return None


def bound(i, limits=API):
    if i is None:
        return "未知"
    unit = "ms" if limits == API else "s"
    value = f"≤ {limits[i]}" if i < len(limits) else f"> {limits[-1]}"
    return f"{value} {unit}"


def money(cost):
    if cost is None:
        return "未知"
    return "< $0.01" if 0 < cost < USD / 100 else f"${cost / USD:,.2f}"


def add(bins, values):
    for i, n in enumerate(values):
        bins[i] += n


@dataclass
class Report:
    alerts: list = field(default_factory=list)
    api: list = field(default_factory=list)
    jobs: list = field(default_factory=list)
    models: list = field(default_factory=list)
    hours: dict = field(default_factory=lambda: defaultdict(lambda: [0] * 10))
    days: dict = field(default_factory=Counter)


def read_performance(db, start, end):
    report = Report()
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='api_hours'").fetchone():
        return report
    for limits, sql, rows in (
        (
            API,
            "SELECT observed,name,failed,bins FROM api_hours WHERE observed>=? AND observed<?",
            report.api,
        ),
        (
            JOB,
            "SELECT observed,name,failed,run FROM job_hours WHERE observed>=? AND observed<?",
            report.jobs,
        ),
    ):
        current, prior = defaultdict(lambda: [0] * 10), defaultdict(lambda: [0] * 10)
        failures = Counter()
        for observed, name, failed, data in db.execute(sql, (start - WEEK, end)):
            bins = json.loads(data)
            if observed < start:
                add(prior[name], bins)
                continue
            if limits == API:
                add(report.hours[observed], bins)
            add(current[name], bins)
            failures[name] += failed
        for name, bins in sorted(current.items()):
            label = GROUPS.get(name, name)
            now, old = percentile(bins), percentile(prior[name])
            if old is not None and now is not None and now > old:
                report.alerts.append(
                    f"变慢 · {label} p95 {bound(old, limits)} → {bound(now, limits)}"
                )
            if limits == API:
                rows.append(
                    (
                        label,
                        bound(percentile(bins, 50)),
                        bound(now),
                        bound(percentile(bins, 99)),
                        bound(old),
                        str(failures[name]),
                    )
                )
            else:
                rows.append((label, bound(now, JOB), bound(old, JOB), str(failures[name])))
    start = (end - 1) // DAY * DAY - 6 * DAY
    costs, previous = Counter(), Counter()
    for day, provider, model, cost in db.execute(
        "SELECT observed,provider,model,cost FROM model_days WHERE observed>=? AND observed<?",
        (start - WEEK, end),
    ):
        name = (provider, model)
        if day < start:
            previous[name] += cost
        else:
            costs[name] += cost
            report.days[day] += cost
    for key, cost in costs.most_common():
        name = " / ".join(key)
        before = previous.get(key)
        if before is not None and cost - before >= USD and 4 * cost >= 5 * before:
            report.alerts.append(f"变贵 · {name} {money(before)} → {money(cost)}")
        report.models.append((name, money(cost), money(before)))
    return report


def sections(report):
    return [
        (("API", "p50", "p95", "p99", "前 7 天 p95", "5xx"), report.api),
        (("Worker", "运行 p95", "前 7 天 p95", "失败"), report.jobs),
        (("模型", "花费", "前 7 天"), report.models),
    ]


def bars(report, end, email=False):
    if not report.days:
        return "每日花费未知", "<p>每日花费未知</p>"
    high = max(report.days.values()) or 1
    text = ["每日花费 · UTC"]
    html = [
        '<table aria-label="每日花费 UTC" style="width:100%;border-spacing:0 6px;font-size:14px">'
    ]
    for i in reversed(range(7)):
        day = (end - 1) // DAY * DAY - i * DAY
        label = datetime.fromtimestamp(day, UTC).strftime("%m/%d")
        cost = report.days.get(day)
        text.append(f"{label} {money(cost)}")
        html.append(f"""<tr><th scope="row" style="text-align:left;font-weight:400">{label}</th>
        <td style="width:54%"><div style="height:8px;width:{(cost or 0) / high:.2%};background:{"#316bbb" if email else "var(--accent)"}"></div></td>
        <td style="text-align:right">{escape(money(cost))}</td></tr>""")
    return "\n".join(text), "".join(html) + "</table>"
