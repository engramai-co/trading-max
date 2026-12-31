"""Read-only, server-rendered operations dashboard."""

import base64
import binascii
import hmac
import os
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import groupby, pairwise
from pathlib import Path
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from .briefing import FAULTS, SAFETY_CHECKS, elapsed, guidance, priority
from .performance import bars, bound, percentile, spending
from .storage import GB, INVENTORY_FRESH, change, size
from .store import CHANGE_LABELS, DAY, FRESH, latest, reader, snapshot
from .transport import credential
from .trends import SINGLE_EVENTS, calendar_edges, intervals, is_recovered

ZONE = ZoneInfo("Asia/Taipei")
STYLE = Path(__file__).with_name("styles.css").read_text()
IMPACT = {"minor": "轻微影响", "degraded": "部分受影响", "outage": "功能不可用"}
SAFETY_LABELS = {
    "ok": ("正常", "good"),
    "degraded": ("降级", "bad"),
    "unknown": ("未知", "unknown"),
}
BRAND = """<svg aria-hidden="true" viewBox="160 160 680 680" width="28" height="28">
<path fill="currentColor" d="M180 250H820V348H558V750H442V348H180ZM180 366H280V750H180ZM720 366H820V750H720Z"/>
<path fill="var(--accent)" d="M280 366L424 528V684L280 522ZM720 366L576 528V684L720 522Z"/></svg>"""
REFRESH = """<svg aria-hidden="true" viewBox="0 0 24 24" width="17" height="17" fill="none"
stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
<path d="M20 10a8.2 8.2 0 1 0-.9 6M20 4v6h-6"/></svg>"""


def fmt(value, pattern="%m/%d %H:%M"):
    return datetime.fromtimestamp(value, ZONE).strftime(pattern) if value else "尚无记录"


def headline(fault, checks, active, lost, evaluated, today_events):
    if fault and fault != "partial":
        title, action = FAULTS[fault]
        if not evaluated and fault == "silent":
            return "看不见", "unknown", "还没有收到检查结果", "请确认 OVH 上的探针已启动。"
        last_seen = f"上次有效检查在 {fmt(evaluated)}。" if evaluated else ""
        return "看不见", "unknown", title, f"{action}{last_seen}"
    degraded = [name for name, state in checks if state == "degraded"]
    missing = [name for name, state in checks if state == "unknown"]
    partial = fault == "partial" or missing
    if active and (not degraded or active[0]["impact"] == "outage"):
        info = guidance(active[0])
        tone = "bad" if active[0]["impact"] == "outage" else "warn"
        return (
            "部分看不见" if fault == "partial" else "仍有影响",
            tone,
            info.headline,
            info.advice,
        )
    if degraded:
        return (
            "仍有影响",
            "bad",
            "、".join(degraded) + "已降级",
            "请先检查 Mac mini 上对应服务的启动记录和防护配置。",
        )
    if partial:
        title = FAULTS["partial"][0] if fault else "、".join(missing) + "状态未知"
        return "部分看不见", "unknown", title, "下一轮检查后再刷新，暂时无法确认所有项目是否正常。"
    if lost:
        return (
            "旧记录待确认",
            "unknown",
            "有旧记录无法确认是否恢复",
            "重新同步后没有收到这些问题的结果，请核对下方的记录。",
        )
    if today_events:
        return (
            "当前检查通过",
            "good",
            "当前检查通过",
            f"今天记录到 {today_events} 次请求异常，请核对后续请求。",
        )
    return "运行正常", "good", "运行正常", "当前没有待处理的问题。"


def incident(row, now, blind, shared):
    info = guidance(row)
    lost = row["lost"]
    if lost:
        status = "失去跟踪"
        timing = fmt(lost)
    elif blind:
        status = "上次确认"
        timing = fmt(row["confirmed"])
    else:
        status = IMPACT[row["impact"]]
        timing = elapsed(now - row["started"])
    tone = "unknown" if lost or blind else row["impact"]
    ident = escape(f"{row['code']} · {row['subject']} · {row['id']}")
    note = "" if lost or blind else f"<p>{info.effect}{info.action}</p>"
    label = "" if shared else f'<span class="severity {tone}">{status}</span>'
    return f"""<li><details class="incident"><summary>{label}
    <strong>{info.title}</strong><span class="when">{timing}</span>
    </summary><div class="detail">{note}
    <p>开始于 {fmt(row["started"])} · 最后确认 {fmt(row["confirmed"])}</p>
    <code>{ident}</code></div></details></li>"""


def incidents(title, rows, now, blind):
    if not rows:
        return ""
    impacts = {r["impact"] for r in rows}
    shared = len(impacts) == 1 and not blind and not rows[0]["lost"]
    if shared:
        title = IMPACT[rows[0]["impact"]]
    items = "".join(incident(r, now, blind, shared) for r in rows)
    return f"""<section><h2>{title} <span>{len(rows)} 项</span></h2>
    <ul role="list" class="ledger{" shared" if shared else ""}">{items}</ul></section>"""


def history(title, rows, *, gap=False):
    if not rows:
        return ""
    groups = defaultdict(list)
    for row in rows:
        key = (row["fault"],) if gap else (row["code"], row["subject"])
        groups[key].append(row)
    entries = []
    for key, occurrences in groups.items():
        recent = occurrences[0]
        name = FAULTS[key[0]][0] if gap else guidance(recent).title
        context = "OVH → Mac mini" if gap else escape(" · ".join(key))
        records = []
        for row in occurrences:
            meta = (
                ""
                if gap
                else f"<code>最后确认 {fmt(row['confirmed'])} · {escape(row['id'])}</code>"
            )
            timing = fmt(row["started"])
            if gap or is_recovered(row):
                timing += f" 至 {fmt(row['ended'])} · {elapsed(row['ended'] - row['started'])}"
            records.append(f"<li>{timing}{meta}</li>")
        label = f"{title}-{len(entries)}"
        entries.append(f"""<li><details><summary><strong id="{label}">{name}</strong>
        <span class="when">{len(occurrences)} 次 · 最近 {fmt(recent["ended"])}</span></summary>
        <div class="detail"><code>{context}</code><ol role="list" tabindex="0" aria-labelledby="{label}">{"".join(records)}</ol></div></details></li>""")
    return f"""<details class="archive"><summary><strong>{title}</strong>
    <span class="when">{len(rows)} 次</span></summary><ul role="list">{"".join(entries)}</ul></details>"""


def settings_section(changes):
    body = '<p class="muted">未知</p>' if changes is None else '<p class="muted">暂无变更</p>'
    if changes:
        rows = "".join(
            f"<li><strong>{CHANGE_LABELS[code]}</strong><span>{fmt(at)}</span></li>"
            for at, code in changes
        )
        body = f'<ol role="list" class="checks">{rows}</ol>'
    return f"<section><h2>敏感设置变更 <span>近 30 天</span></h2>{body}</section>"


def safety_section(checks):
    rows = "".join(
        f'<li><span class="tag {tone}">{label}</span><strong>{title}</strong></li>'
        for title, state in checks
        for label, tone in (SAFETY_LABELS[state],)
    )
    return f"""<section><h2>运行防护</h2><ul role="list" class="checks">{rows}</ul></section>"""


def plot(data, *, daily):
    peak = max(r.opened for r in data)
    total = sum(r.opened for r in data)
    missing = sum(r.gap for r in data)
    bars, rows, peaks = [], [], []
    for r in data:
        label = (
            fmt(r.start, "%m/%d")
            if daily
            else f"{fmt(r.start, '%H:%M')}–{fmt(r.start + 3600, '%H:%M')}"
        )
        added, resolved = r.count(r.opened), r.count(r.recovered)
        gap = elapsed(r.gap) if r.gap else "无"
        if r.opened == peak:
            peaks.append(label)
        height = r.opened / (peak or 1)
        marker = "" if not peak or (not daily and peak >= 100) else f"<b>{added}</b>"
        bars.append(f"""<div class="slot{" gap" if r.gap else ""}"
            title="{label} · 新增 {added} · 恢复 {resolved} · 监控缺口 {gap}">
            <i class="{"peak" if height == 1 else ""}" style="height:{height:.3%}">{marker}</i></div>""")
        rows.append(f"""<tr><th scope="row">{label}</th><td>{added}</td>
            <td>{resolved}</td><td>{gap}</td></tr>""")
    if daily:
        ticks = [fmt(r.start, "%m/%d") for r in data[:-1]] + ["今天"]
        step = "每日"
    else:
        ticks = [fmt(r.start, "%H:%M") for r in data[::6]] + ["现在"]
        step = "每小时"
    if total:
        summary = f"记录到 {total} 次" if missing else f"共 {total} 次"
        if len(peaks) == 1:
            summary += f" · {peaks[0]} 最多，{peak} 次"
        elif len(peaks) < len(data):
            summary += f" · {step}最多 {peak} 次（{len(peaks)} 个时段并列）"
    else:
        summary = "监控不完整，暂无新增记录" if missing else "未发现新增异常"
    legend = (
        f'<span class="incomplete">监控缺口 {elapsed(missing)}</span>'
        if missing
        else '<span class="complete">监控记录完整</span>'
    )
    note = "<p>斜纹表示检查不完整。* 为已知次数，— 表示次数未知。</p>" if missing else ""
    return f"""<div class="series {"days" if daily else "hours"}">
    <p>{summary}</p>
    <div class="plot{" flat" if not peak else ""}" aria-hidden="true">{"".join(bars)}</div>
    <div class="ticks" aria-hidden="true">{"".join(f"<span>{t}</span>" for t in ticks)}</div>
    <details><summary>{legend}<span>{step}明细</span></summary>{note}
    <table aria-label="{step}异常与监控记录"><thead><tr>
    <th scope="col">{"日期" if daily else "时段"}</th><th scope="col">新增</th>
    <th scope="col">恢复</th><th scope="col">监控缺口</th></tr></thead>
    <tbody>{"".join(rows)}</tbody></table></details></div>"""


def trends(issues, coverage, current, week_start):
    hours = [current - i * 3600 for i in range(24, 0, -1)] + [current + 1]
    days = calendar_edges(week_start, current + 1, ZONE)
    return f"""<section class="trend" aria-labelledby="trend-title">
    <h2 id="trend-title">新增异常</h2>
    <input id="hourly" type="radio" name="range" checked><label for="hourly">24 小时</label>
    <input id="daily" type="radio" name="range"><label for="daily">7 天</label>
    {plot(intervals(issues, coverage, hours), daily=False)}
    {plot(intervals(issues, coverage, days), daily=True)}
    </section>"""


def recurring(issues, start, now):
    counts = Counter(guidance(r).title for r in issues if start <= r["started"] <= now)
    top = [(name, n) for name, n in counts.most_common(3) if n > 1]
    if not top:
        return ""
    rows = "".join(
        f"""<li><span>{name}</span><b>{count} 次</b>
        <i aria-hidden="true" style="--size:{count / top[0][1]:.2%}"></i></li>"""
        for name, count in top
    )
    return f"""<section><h2>反复出现 <span>近 7 天</span></h2><ol role="list" class="frequency">{rows}</ol></section>"""


def daily_space(samples):
    rows = []
    for date, group in groupby(samples, key=lambda point: fmt(point.observed, "%m/%d")):
        low = min(group, key=lambda point: point.available)
        rows.append(f"""<tr><th scope="row">{date}</th><td>{size(low.available)}</td>
        <td>{fmt(low.observed, "%H:%M")}</td></tr>""")
    return f"""<details class="readings"><summary>每日最低余量</summary>
    <table aria-label="有记录的日期与最低可用空间"><thead><tr>
    <th scope="col">日期</th><th scope="col">最低余量</th><th scope="col">时间</th></tr></thead>
    <tbody>{"".join(rows)}</tbody></table></details>"""


def space_chart(samples):
    first, last = samples[0], samples[-1]
    span = last.observed - first.observed
    delta = f"自 {fmt(first.observed)} 起{change(last.available - first.available)}"
    if len(samples) == 1:
        return f"""<div class="capacity" aria-hidden="true"><i style="width:{last.available / last.capacity:.2%}"></i></div>
        <p>{fmt(first.observed)} 首次记录</p>"""
    low = min(samples, key=lambda s: s.available)
    high = max(s.available for s in samples)
    height = min(last.capacity, max(GB, high - low.available))
    floor = min(last.capacity - height, max(0, (low.available + high - height) / 2))
    line = []
    gaps = {b.observed for a, b in pairwise(samples) if b.observed - a.observed > FRESH}
    for _, group in groupby(samples, lambda s: (s.observed - first.observed) * 100 // span):
        points = list(group)
        visible = {
            points[0],
            points[-1],
            min(points, key=lambda s: s.available),
            max(points, key=lambda s: s.available),
        }
        for a, b in pairwise(points):
            if b.observed in gaps:
                visible.update((a, b))
        for point in sorted(visible):
            split = not line or point.observed in gaps
            x = (point.observed - first.observed) * 300 / span
            y = 74 - (point.available - floor) * 72 / height
            line.append(f"M{x:.1f},{y:.1f}h0" if split else f"L{x:.1f},{y:.1f}")
    if DAY <= span < 3 * DAY or span < 180:
        ticks = (fmt(first.observed), fmt(last.observed))
    else:
        pattern = "%m/%d" if span >= 3 * DAY else "%H:%M"
        ticks = (fmt(first.observed + span * i / 3, pattern) for i in range(4))
    return f"""<div class="disk-plot" aria-hidden="true">
    <div><span>{(floor + height) / GB:.1f}</span><span>{floor / GB:.1f}</span></div>
    <svg viewBox="0 0 300 76" preserveAspectRatio="none">
    <path d="{" ".join(line)}" fill="none" stroke="currentColor" stroke-width="2"
      stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/></svg>
    <div>{"".join(f"<span>{label}</span>" for label in ticks)}</div></div>
    <p>{delta}<br>最低 {size(low.available)} · {fmt(low.observed)}{" · 有缺测" if gaps else ""}</p>
    {daily_space(samples) if fmt(first.observed, "%d") != fmt(last.observed, "%d") else ""}"""


def disk_section(storage, current, blind, recovery_at=None):
    parts = []
    if storage.volumes:
        last = storage.volumes[-1]
        stale = blind or current - last.observed > FRESH
        label = "上次可用" if stale else "可用"
        parts.append(f"""<div class="space"><strong>{label} {size(last.available)}</strong>
        <span>共 {size(last.capacity)}</span></div>""")
        if stale:
            parts.append(f'<p class="old">读数已过期 · {fmt(last.observed)}</p>')
        parts.append(space_chart(storage.volumes))
    else:
        parts.append("<p>近 7 天没有可用空间读数。</p>")
    recovery = "未知"
    if not blind and recovery_at is not None and recovery_at <= current:
        age = current - recovery_at
        recovery = f'<time datetime="PT{age}S">{elapsed(age)}前</time>'
    parts.append(f'<p class="usage">已验证恢复点 · {recovery}</p>')
    if storage.inventories:
        latest = storage.inventories[-1]
        old = blind or current - latest.measured > INVENTORY_FRESH
        began = storage.inventories[0]
        parts.append(f"""<div class="space usage"><strong>Trading Max 占用</strong>
        <b>{size(latest.total)}</b></div>""")
        if old:
            parts.append('<p class="old">上次目录统计，当前未确认</p>')
        if latest == began:
            parts.append(f"<p>{fmt(latest.measured)} 首次统计</p>")
        else:
            parts.append(f"""<p>{fmt(began.measured)} 至 {fmt(latest.measured)}<br>
            合计{change(latest.total - began.total)}{"<br>" + growth if (growth := storage.growth()) else ""}</p>""")
        rows = []
        for name, amount, delta in storage.breakdown():
            diff = change(delta) if delta is not None else ""
            rows.append(f"""<li><span>{name}</span><b>{size(amount)}</b><span>{diff}</span>
            <i aria-hidden="true" style="--size:{amount / (latest.total or 1):.2%}"></i></li>""")
        parts.append(f'<ul role="list" class="frequency allocation">{"".join(rows)}</ul>')
    else:
        parts.append('<p class="usage">暂未收到 Trading Max 目录统计。</p>')
    return f"""<section class="disk"><h2>Hub 数据盘 <span>近 7 天</span></h2>{"".join(parts)}</section>"""


def performance_table(headers, rows):
    label = headers[0]
    if not rows:
        return f"<p>{label} · 未知</p>"
    columns = "".join(f'<th scope="col">{name}</th>' for name in headers)
    body = []
    for name, *data in rows:
        cells = "".join(f"<td>{escape(value)}</td>" for value in data)
        body.append(f'<tr><th scope="row">{escape(name)}</th>{cells}</tr>')
    return f"""<div class="readings metrics">
    <table aria-label="{label}"><thead><tr>{columns}</tr></thead><tbody>{"".join(body)}</tbody></table></div>"""


def latency(hours, current, count):
    end = current // 3600 * 3600
    start = end - (count - 1) * 3600
    values = [percentile(hours.get(h, [])) for h in range(start, end + 1, 3600)]
    known = [v for v in values if v is not None]
    if not known:
        return "<p>未知</p>"
    low, high = max(0, min(known) - 1), min(9, max(known) + 1)
    points, rows = [], []
    for i, value in enumerate(values):
        hour = start + i * 3600
        rows.append((fmt(hour), bound(value)))
        if value is None:
            continue
        x = i * 300 / (count - 1)
        y = 74 - (value - low) * 72 / (high - low)
        gap = not i or values[i - 1] is None
        points.append(f"M{x:.1f},{y:.1f}h0" if gap else f"L{x:.1f},{y:.1f}")
    return f"""<div class="disk-plot" aria-hidden="true">
    <div><span>{escape(bound(high))}</span><span>{bound(low)}</span></div>
    <svg viewBox="0 0 300 76" preserveAspectRatio="none">
    <path d="{" ".join(points)}" fill="none" stroke="currentColor" stroke-width="2"
    stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/></svg>
    <div><span>{fmt(start)}</span><span>{fmt(end)}</span></div></div>
    <details class="readings"><summary>每小时 p95 · 按耗时分桶</summary>
    {performance_table(("台北时间", "API p95"), rows)}</details>"""


def performance_section(report, current):
    alerts = "".join(f'<p class="increase">{escape(line)}</p>' for line in report.alerts)
    models = performance_table(("模型", "已知花费", "前 7 天基准"), report.models)
    if report.days or report.previous_days:
        totals = f"近 7 天{spending(report.days)} · 前 7 天{spending(report.previous_days)}"
        models = f"<p>模型花费 · {escape(totals)}</p>" + (models if report.models else "")
    return f"""<section class="performance"><h2>性能和花费 <span>近 7 天</span></h2>
    {alerts}
    <div class="trend"><h2>API p95</h2>
    <input id="short" type="radio" name="latency" checked><label for="short">24 小时</label>
    <input id="long" type="radio" name="latency"><label for="long">7 天</label>
    <div class="hours">{latency(report.hours, current, 24)}</div>
    <div class="days">{latency(report.hours, current, 168)}</div></div>
    {performance_table(("API", "p50", "p95", "p99", "前 7 天 p95", "5xx"), report.api)}
    {performance_table(("Worker", "运行 p95", "排队 p95", "前 7 天运行 p95", "失败"), report.jobs)}
    {models}
    <h2>每日花费 <span>UTC</span></h2>{bars(report, current + 1)}</section>"""


def render(path, now):
    boundary = int(
        now.astimezone(ZONE).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    )
    week_start = boundary - 6 * DAY
    last, issues, gaps, coverage, storage, perf, changes = snapshot(path, now, week_start)
    current = int(now.timestamp())
    evaluated = last and last["evaluated"]
    fault = last and last["fault"]
    if not last or current - last["observed"] > FRESH:
        fault = "silent"
    elif not last["visible"]:
        fault = "readback"
    elif fault in (None, "partial") and (not evaluated or not -60 <= current - evaluated <= FRESH):
        fault = "stale"
    blind = fault not in (None, "partial")
    active = sorted((r for r in issues if r["ended"] is None and not r["lost"]), key=priority)
    pending = []
    if fault == "partial":
        pending = [r for r in active if r["confirmed"] < evaluated]
        active = [r for r in active if r["confirmed"] >= evaluated]
        if pending:
            active.sort(
                key=lambda r: (r["impact"] != "outage", r["code"] != "diagnostics_rule_failed")
            )
    lost = [row for row in issues if row["lost"]]
    checks = [
        (title, "unknown" if blind or last[column] not in SAFETY_LABELS else last[column])
        for column, title in SAFETY_CHECKS
    ]
    single = [r for r in issues if r["ended"] is not None and r["code"] in SINGLE_EVENTS]
    status, tone, title, action = headline(
        fault, checks, active, lost, evaluated, sum(r["started"] >= boundary for r in single)
    )
    notice = ""
    if not blind and not pending and (active or any(state == "degraded" for _, state in checks)):
        if fault == "partial":
            notice = "<p class='unknown'>本轮有检查未完成，以下只列出已确认的问题。</p>"
        elif any(state == "unknown" for _, state in checks):
            notice = "<p class='unknown'>部分运行防护状态未知。</p>"
    closed = sorted((r for r in issues if is_recovered(r)), key=lambda r: r["ended"], reverse=True)
    today = [r for r in closed if r["ended"] >= boundary]
    older = closed[len(today) :]
    past = history("单次事件", single)
    past += history("今天已恢复", today) + history("此前已恢复", older)
    past += history("监控恢复", gaps[::-1], gap=True)
    return f"""<!doctype html><html lang="zh-Hans"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{status + " · " if status != title else ""}{title} · Trading Max 运维</title><style>{STYLE}</style></head>
    <body><header><div class="brand">{BRAND}Trading Max <span>运维</span></div>
    <div class="sync"><span>台北时间 · {fmt(current if blind else evaluated)}{" 查看" if blind else " 更新"}</span>
    <a href="/">{REFRESH}刷新</a></div></header>
    <main><div class="lead {tone}"><h1>{title}</h1><p>{action}</p>{notice}</div>
    <div class="columns"><div>
    {trends(issues, coverage, current, week_start) if last else ""}
    {incidents("上次检查时未恢复" if blind else "当前问题", active, current, blind)}
    {incidents("本轮待确认", pending, current, True)}
    {incidents("无法确认是否恢复", lost, current, blind)}
    {performance_section(perf, current)}
    </div>
    <aside>{disk_section(storage, current, blind, dict(last).get("recovery_at")) if last else ""}
    {recurring(issues, week_start, current)}{safety_section(checks)}
    {settings_section(changes)}</aside>
    <section><h2>事件记录 <span>近 30 天</span></h2>
    {past or '<p class="muted">暂无事件记录</p>'}</section>
    </div></main></body></html>""".encode()


def authenticated(headers, login: str, password: str) -> bool:
    if (
        not login
        or not password
        or headers.get("X-Forwarded-Proto") != "https"
        or "Tailscale-Funnel-Request" in headers
        or unquote(headers.get("Tailscale-User-Login", "")) != login
    ):
        return False
    try:
        scheme, encoded = headers.get("Authorization", "").split(" ", 1)
        return scheme.lower() == "basic" and hmac.compare_digest(
            base64.b64decode(encoded, validate=True), b"admin:" + password.encode()
        )
    except (ValueError, binascii.Error):
        return False


class Handler(BaseHTTPRequestHandler):
    timeout = 6

    def log_message(self, *args):
        pass

    def do_GET(self):
        path = Path(os.environ["ADMIN_DB"])
        try:
            if self.path == "/round" and "X-Forwarded-For" not in self.headers:
                render(path, datetime.now(ZONE))
                with closing(reader(path)) as db:
                    row = latest(db)
                    payload = f'{{"id":{row["id"] if row else 0}}}'.encode()
                mime = "application/json"
            elif self.path != "/":
                self.send_error(404)
                return
            elif not authenticated(
                self.headers, os.environ["OWNER_LOGIN"], credential("dashboard")
            ):
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="Trading Max"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            else:
                payload = render(path, datetime.now(ZONE))
                mime = "text/html; charset=utf-8"
        except (sqlite3.Error, OSError, ValueError):
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 18422), Handler).serve_forever()
