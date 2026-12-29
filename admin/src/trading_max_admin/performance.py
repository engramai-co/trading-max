"""Aggregate UTC buckets for the dashboard and weekly digest."""

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from html import escape
from itertools import accumulate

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
TASKS = {
    "all": "完整更新",
    "accounts": "账户同步",
    "research": "研究数据",
    "intraday": "盘中更新",
    "cfd": "差价合约",
    "live": "实时行情",
    "performance": "收益表现",
    "on_demand": "手动",
    "nightly": "夜间",
    "reconciliation": "对账",
    "system": "系统",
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
    today = raw["hour"] // 24 * DAY
    models.append((today, "", "", 0, 0, 0, 0))
    for day, count in raw.get("unsettled", {}).items():
        numbers([count])
        observed = (date.fromisoformat(day) - date(1970, 1, 1)).days * DAY
        if not today - WEEK <= observed <= today:
            raise ValueError
        models.append((observed, "", "unsettled", count, 0, 0, 0))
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
    today = raw["hour"] // 24 * DAY
    db.execute(
        "DELETE FROM model_days WHERE provider='' AND model='unsettled' AND observed BETWEEN ? AND ?",
        (today - WEEK, today),
    )
    db.executemany("INSERT OR REPLACE INTO model_days VALUES (?,?,?,?,?,?,?)", models)


def percentile(bins, p=95):
    total = sum(bins)
    for i, seen in enumerate(accumulate(bins)):
        if total and seen * 100 >= p * total:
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


def spending(days):
    if not days:
        return "未知"
    total = money(sum(days.values()))
    return f"合计 {total}" if len(days) == 7 else f"小计 {total}（覆盖 {len(days)}/7 天）"


def add(bins, values):
    for i, n in enumerate(values):
        bins[i] += n


@dataclass
class Report:
    compared: int = 0
    alerts: list = field(default_factory=list)
    api: list = field(default_factory=list)
    api_errors: list = field(default_factory=list)
    jobs: list = field(default_factory=list)
    models: list = field(default_factory=list)
    hours: dict = field(default_factory=lambda: defaultdict(lambda: [0] * 10))
    days: dict = field(default_factory=Counter)
    previous_days: dict = field(default_factory=Counter)
    unsettled: dict = field(default_factory=dict)


def compare_p95(report, label, bins, prior, limits):
    now, old = percentile(bins), percentile(prior)
    if min(sum(bins), sum(prior)) >= (20 if limits == API else 3):
        report.compared += 1
        if now > old:
            report.alerts.append(f"变慢 · {label} p95 {bound(old, limits)} → {bound(now, limits)}")
    return bound(now, limits), bound(old, limits)


def read_performance(db, start, end):
    report = Report()
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='api_hours'").fetchone():
        return report
    api = "SELECT observed,name,failed,bins,NULL FROM api_hours WHERE observed>=? AND observed<?"
    jobs = "SELECT observed,name,failed,run,queue FROM job_hours WHERE observed>=? AND observed<?"
    for limits, sql, rows in ((API, api, report.api), (JOB, jobs, report.jobs)):
        current, prior = defaultdict(lambda: [0] * 10), defaultdict(lambda: [0] * 10)
        queue, prior_queue = defaultdict(lambda: [0] * 9), defaultdict(lambda: [0] * 9)
        failures = Counter()
        for observed, name, failed, data, wait in db.execute(sql, (start - WEEK, end)):
            bins = json.loads(data)
            if wait is not None:
                add((prior_queue if observed < start else queue)[name], json.loads(wait))
            if observed < start:
                add(prior[name], bins)
                continue
            if limits == API:
                add(report.hours[observed], bins)
            add(current[name], bins)
            failures[name] += failed
        for name, bins in sorted(current.items()):
            label = GROUPS.get(name) or " · ".join(
                dict.fromkeys(TASKS.get(part, "其他") for part in name.split("/"))
            )
            if limits == API:
                if failures[name]:
                    report.api_errors.append((label, failures[name], sum(bins)))
                now, old = compare_p95(report, label, bins, prior[name], API)
                values = (bound(percentile(bins, 50)), now, bound(percentile(bins, 99)), old)
            else:
                now, old = compare_p95(report, f"{label} 运行", bins, prior[name], JOB)
                wait_p95, _ = compare_p95(
                    report, f"{label} 排队", queue[name], prior_queue[name], JOB
                )
                values = (now, wait_p95, old)
            rows.append((label, *values, str(failures[name])))
    start = (end - 1) // DAY * DAY - 6 * DAY
    costs, previous = Counter(), Counter()
    for day, provider, model, cost, requests in db.execute(
        "SELECT observed,provider,model,cost,requests FROM model_days WHERE observed>=? AND observed<?",
        (start - WEEK, end + WEEK),
    ):
        name = (provider, model)
        if not provider and model == "unsettled":
            if start <= day < end:
                report.unsettled[day] = requests
        elif not provider:
            for covered in range(max(start - WEEK, day - WEEK), min(end, day + DAY), DAY):
                days = report.previous_days if covered < start else report.days
                days.setdefault(covered, 0)
        elif day < start:
            previous[name] += cost
            report.previous_days[day] += cost
        elif day < end:
            costs[name] += cost
            report.days[day] += cost
    complete = len(report.days) == len(report.previous_days) == 7
    for key, cost in costs.most_common():
        name = " / ".join(key)
        before = previous[key] if complete else None
        report.compared += before is not None
        if before is not None and cost - before >= USD and 4 * cost >= 5 * before:
            report.alerts.append(f"变贵 · {name} {money(before)} → {money(cost)}")
        report.models.append((name, money(cost), money(before)))
    return report


def bars(report, end):
    if not report.days:
        return "<p>每日花费未知</p>"
    high = max(report.days.values()) or 1
    width = "min(54%, 100% - 12em)" if report.unsettled else "54%"
    html = [
        '<table aria-label="每日花费 UTC" style="width:100%;border-spacing:0 6px;font-size:14px">'
    ]
    for i in reversed(range(7)):
        day = (end - 1) // DAY * DAY - i * DAY
        label = datetime.fromtimestamp(day, UTC).strftime("%m/%d")
        cost = report.days.get(day)
        count = report.unsettled.get(day)
        note = f"<br>另有 {count} 次未结算" if count else ""
        html.append(f"""<tr><th scope="row" style="text-align:left;font-weight:400">{label}</th>
        <td style="width:{width}"><div style="height:8px;width:{(cost or 0) / high:.2%};background:var(--accent)"></div></td>
        <td style="text-align:right">{escape(money(cost))}{note}</td></tr>""")
    return "".join(html) + "</table>"
