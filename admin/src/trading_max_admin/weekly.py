"""Previous London calendar week, delivered from the standalone admin host."""

import json
import os
import re
import sys
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

from .briefing import FAULTS, SAFETY_CHECKS, elapsed, guidance, priority
from .performance import read_performance, spending
from .storage import Storage, change, read_storage, size
from .store import CHANGE_LABELS, reader, recovered_gaps, writer
from .transport import credential
from .trends import Interval, calendar_edges, intervals, is_recovered

LONDON = ZoneInfo("Europe/London")


def previous_week(now):
    local = now.astimezone(LONDON)
    end = local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=local.weekday())
    start = end - timedelta(days=7)
    return start.strftime("%G-W%V"), int(start.timestamp()), int(end.timestamp())


def london(timestamp):
    return datetime.fromtimestamp(timestamp, LONDON)


def stamp(timestamp):
    return london(timestamp).strftime("%m/%d %H:%M %Z")


def guard_history(db, start, end, incomplete):
    rows = db.execute(
        """SELECT host_guard, api_sqlite, worker_sqlite FROM rounds
           WHERE observed >= ? AND observed < ? AND visible = 1
           AND (fault IS NULL OR fault = 'partial') ORDER BY id""",
        (start, end),
    ).fetchall()
    grouped = defaultdict(list)
    degraded, unknown = [], []
    for key, name in SAFETY_CHECKS:
        seen = {r[key] for r in rows}
        if not seen - {"ok"}:
            continue
        if not incomplete and rows[-1][key] == "degraded":
            degraded.append(name)
            state = "周末仍处于降级状态"
        elif not incomplete and rows[-1][key] == "unknown":
            unknown.append(name)
            state = "周末状态未知"
        else:
            state = "曾降级" if "degraded" in seen else "曾缺少检查结果"
            if not incomplete:
                state += "，周末检查已通过"
        grouped[state].append(name)
    lines = [
        (
            f"全部 {len(names)} 项检查" if len(names) == len(SAFETY_CHECKS) else "、".join(names),
            state,
        )
        for state, names in grouped.items()
    ]
    return lines, degraded, unknown


def settings_summary(db, start, end):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='settings_changes'").fetchone():
        return [("未知", "")]
    changes = [
        (CHANGE_LABELS[code], f"{count} 次")
        for code, count in db.execute(
            "SELECT code, count(*) FROM settings_changes WHERE at >= ? AND at < ? GROUP BY code",
            (start, end),
        )
    ]
    if not changes:
        known = db.execute(
            "SELECT 1 FROM rounds WHERE observed >= ? AND observed < ? AND settings_known LIMIT 1",
            (start, end),
        ).fetchone()
        changes = [("暂无变更" if known else "未知", "")]
    return changes


def summary(db, start, end):
    active, lost, recovered, single = [], [], [], []
    for row in db.execute(
        """SELECT i.*, CASE WHEN i.confirmed < :end THEN stale_prices.stale_price_count
                  ELSE (SELECT stale_price_count FROM stale_price_history
                        WHERE id=i.id AND confirmed < :end ORDER BY confirmed DESC LIMIT 1)
                  END AS stale_price_count
           FROM issues i LEFT JOIN stale_prices USING (id)
           WHERE started < :end AND coalesce(ended, lost, :end) >= :start ORDER BY started, code""",
        {"start": start, "end": end},
    ):
        if row["ended"] is not None and row["ended"] < end:
            (recovered if is_recovered(row) else single).append(row)
        elif row["lost"] is not None and row["lost"] < end:
            lost.append(row)
        else:
            active.append(row)
    active.sort(key=priority)
    lost.sort(key=priority)
    gaps = [
        g for g in recovered_gaps(db, window=(start, end)) if g["ended"] > max(start, g["started"])
    ]
    missing = sum(g["ended"] - max(start, g["started"]) for g in gaps)
    incomplete = bool(gaps and gaps[-1]["ended"] == end)
    guards, degraded, unknown = guard_history(db, start, end, incomplete)
    report = read_performance(db, start, end)
    if incomplete:
        headline = "周末状态待确认"
        lead = "周末最后一段时间缺少完整的检查结果，请打开看板核对最新状态。"
    elif degraded and not (active and active[0]["impact"] == "outage"):
        headline = "周末运行防护已降级"
        lead = "、".join(degraded) + " 未恢复。请核对看板上的运行防护状态。"
    elif active:
        first = guidance(active[0])
        headline = f"截至周末，{len(active)} 项未恢复"
        lead = f"{first.headline}。{first.advice}"
    elif lost:
        headline = f"{len(lost)} 项无法确认是否恢复"
        lead = "监控失去了这些记录的后续状态，请在看板核对。"
    elif unknown:
        headline = "部分防护状态待核实"
        lead = "、".join(unknown) + " 缺少检查结果，请在看板核对。"
    elif gaps:
        headline = "上周监控有缺口"
        lead = "周末没有未恢复的记录。缺少观测时，无法判断服务是否正常。"
    elif report.api_errors:
        headline = "上周有请求返回 5xx"
        lead = "周末运行防护检查已通过。请核对发生错误的接口。"
    elif single:
        headline = f"上周记录到 {len(single)} 次请求异常"
        lead = "单次事件只记录当时的结果，请核对后续请求。"
    elif recovered:
        headline = f"{len(recovered)} 次异常已恢复"
        lead = "截至周末没有待处理的问题。"
    elif guards:
        headline = "运行防护曾有异常"
        lead = "周末各项防护检查均已通过，无需处理。"
    else:
        headline = "上周未发现异常"
        lead = "检查记录完整，无需处理。"

    sections = []
    if active:
        lines = [
            (
                guidance(r).title,
                f"始于 {stamp(r['started'])}"
                if incomplete
                else f"已持续 {elapsed(end - r['started'])}",
            )
            for r in active[:4]
        ]
        if len(active) > 4:
            lines.append((f"另有 {len(active) - 4} 项未恢复", "完整记录见运维看板"))
        sections.append(("尚未收到恢复记录" if incomplete else "周末仍在影响", lines))
    if lost:
        lines = [(guidance(r).title, f"{stamp(r['lost'])} 后失去跟踪") for r in lost[:2]]
        if len(lost) > 2:
            lines.append((f"还有 {len(lost) - 2} 项待核实", "详见看板"))
        sections.append(("无法确认是否恢复", lines))
    if guards:
        sections.append(("运行防护", guards))
    if report.api_errors:
        errors = [
            (f"{label} · {total} 次请求中有 {failed} 次返回 5xx", "")
            for label, failed, total in report.api_errors
        ]
        sections.append(("请求错误", errors))
    if single:
        events = Counter(guidance(r).title for r in single)
        sections.append(("单次事件", [(name, f"{n} 次") for name, n in events.items()]))
    if recovered:
        groups = defaultdict(list)
        for row in recovered:
            groups[guidance(row).title].append(row)
        frequent = sorted(groups.items(), key=lambda pair: (-len(pair[1]), pair[0]))
        lines = []
        for name, rows in frequent[:3]:
            longest = max(r["ended"] - max(start, r["started"]) for r in rows)
            prefix = "周内最长" if any(r["started"] < start for r in rows) else "最长"
            lines.append((name, f"{len(rows)} 次 · {prefix} {elapsed(longest)}"))
        sections.append(("已恢复的问题" if len(frequent) <= 3 else "恢复次数最多的 3 项", lines))
    sections.append(("敏感设置变更", settings_summary(db, start, end)))
    if gaps:
        longest_gap = max(gaps, key=lambda gap: gap["ended"] - max(start, gap["started"]))
        reason = FAULTS.get(longest_gap["fault"], ("观测异常",))[0]
        if longest_gap["fault"] == "silent":
            reason = "缺少连续的探针记录，当时的服务状态无法确认"
        gap_start = max(start, longest_gap["started"])
        detail = f"始于 {stamp(gap_start)}，{reason}。"
        if len(gaps) > 1:
            detail = f"最长一段持续 {elapsed(longest_gap['ended'] - gap_start)}，{detail}"
        sections.append(
            ("监控覆盖", [(f"{len(gaps)} 段检查不完整，合计 {elapsed(missing)}", detail)])
        )
    days = intervals(active + lost + recovered + single, gaps, calendar_edges(start, end, LONDON))
    new = sum(d.opened for d in days)
    counts = [f"新增 {new} 次"]
    if recovered or not single:
        counts.append(f"已恢复 {len(recovered)} 次")
    if lost:
        counts.append(f"待核实 {len(lost)} 项")
    lines = report.alerts or ["可比项目未触发提醒" if report.compared else "耗时样本不足，无法比较"]
    leader = "，最多为 " + " ".join(report.models[0][:2]) if report.models else ""
    lines = [
        *lines,
        f"本周模型花费{spending(report.days)}{leader}" if report.days else "本周花费未知",
    ]
    if report.days or report.previous_days:
        lines.append(f"前 7 天{spending(report.previous_days)}")
    return Digest(
        f"{london(start):%m/%d} – {london(end - 1):%m/%d} · 伦敦时间",
        headline,
        lead,
        "　".join(counts) if new or active or lost or recovered else "",
        sections,
        days,
        read_storage(db, start, end),
        [(line, "") for line in lines],
    )


@dataclass(frozen=True)
class Digest:
    dates: str
    headline: str
    lead: str
    counts: str
    sections: list[tuple[str, list[tuple[str, str]]]]
    days: list[Interval]
    storage: Storage
    performance: list[tuple[str, str]]


def daily_chart(days):
    heading = "每日新增异常"
    peak = max(day.opened for day in days)
    values, labels, cells = [], [], []
    for day in days:
        name = "周" + "一二三四五六日"[london(day.start).weekday()]
        value = day.count(day.opened)
        values.append(f"{name} {value}")
        labels.append(f'<th scope="col" style="font-weight:normal">{name}</th>')
        color = "#165ccc" if day.opened == peak else "#517ebf"
        height = max(2, round(74 * day.opened / peak)) if day.opened else 0
        bar = (
            f'<div style="margin:4px auto 0;width:58%;height:{height}px;background:{color};border-radius:3px 3px 0 0"></div>'
            if height
            else ""
        )
        cells.append(
            f'<td valign="bottom" style="padding:0;color:#172030;word-wrap:break-word">{value}{bar}</td>'
        )
    note = "　".join(
        filter(
            None,
            (
                "* 当天检查不完整，只计已知次数。" if any(d.gap and d.opened for d in days) else "",
                "— 缺少记录，次数未知。" if any(d.gap and not d.opened for d in days) else "",
            ),
        )
    )
    text = "\n".join(filter(None, (heading, "　".join(values), note)))
    html = f"""<h2 style="margin:26px 0 8px;font-size:16px;color:#44546a">{heading}</h2>
    <table width="100%" cellspacing="0" cellpadding="0" style="table-layout:fixed;text-align:center;font-size:14px;color:#526176;border-bottom:1px solid #c3ccda">
    <thead><tr>{"".join(labels)}</tr></thead>
    <tbody><tr height="{106 if peak else 32}">{"".join(cells)}</tr></tbody></table>"""
    if note:
        html += f'<p style="margin:8px 0;font-size:13px;color:#526176">{note}</p>'
    return text, html


def storage_chart(storage):
    def when(moment):
        return f"{london(moment):%m/%d %H:%M}"

    heading = "磁盘空间"
    volume = ["本周没有磁盘余量记录。"]
    if storage.volumes:
        first, last = storage.volumes[0], storage.volumes[-1]
        volume = [f"数据盘可用 {size(last.available)}，共 {size(last.capacity)}"]
        if first != last:
            low = min(storage.volumes, key=lambda s: s.available)
            volume.extend(
                (
                    f"{when(first.observed)} 至 {when(last.observed)}",
                    f"余量{change(last.available - first.available)}",
                    f"最低 {size(low.available)} · {when(low.observed)}",
                )
            )
        else:
            volume.append(f"{when(last.observed)} 仅一次记录")
    rows = []
    app = ["本周没有 Trading Max 目录统计。"]
    if storage.inventories:
        start, end = storage.inventories[0], storage.inventories[-1]
        if start == end:
            app = [f"Trading Max 占用 {size(end.total)}", f"{when(end.measured)} 仅一次统计"]
        else:
            app = [f"Trading Max 占用{change(end.total - start.total)}"]
            if growth := storage.growth():
                app.append(growth)
            for record in (start, end):
                width = record.total / max(start.total, end.total, 1)
                rows.append((when(record.measured), size(record.total), width))
    text = "\n".join(
        [heading, *volume, "", *app, *(f"{date}　{amount}" for date, amount, _ in rows)]
    )
    html = f'<h2 style="margin:26px 0 8px;font-size:16px;color:#44546a">{heading}</h2>'
    for title, *details in (volume, app):
        html += f"""<div style="padding:9px 0;border-top:1px solid #e1e6ed">
        <strong>{title}</strong><div style="font-size:14px;color:#526176">{"<br>".join(details)}</div></div>"""
    if rows:
        html += '<table aria-label="Trading Max 占用变化" style="width:100%;font-size:14px;border-spacing:0 6px">'
        for date, amount, width in rows:
            html += f"""<tr><th scope="row" style="text-align:left;font-weight:400">{date}</th>
            <td style="width:36%"><div style="height:8px;width:{width:.2%};background:#316bbb"></div></td>
            <td style="text-align:right">{amount}</td></tr>"""
        html += "</table>"
    return text, html


def bodies(week, report, url):
    label = f"Trading Max 运维周报 · {week}"
    daily_text, chart = daily_chart(report.days)
    space_text, space = storage_chart(report.storage)
    text = [
        label,
        report.dates,
        "",
        report.headline,
        report.lead,
        report.counts,
        "",
        f"查看当前状态（需连接 Tailscale） {url}",
        "",
        daily_text,
    ]
    blocks = []
    for heading, lines in [*report.sections, ("什么变慢了、钱花在哪", report.performance)]:
        text.extend(("", heading))
        rows = []
        for name, description in lines:
            text.append(f"• {name}　{description}")
            rows.append(f"""<div style="padding:9px 0;border-top:1px solid #e1e6ed">
            <strong style="display:inline-block;margin-right:10px">{escape(name)}</strong>
            <span style="display:inline-block;font-size:14px;color:#526176">{escape(description)}</span></div>""")
        blocks.append(f"""<h2 style="margin:26px 0 8px;font-size:16px;color:#44546a">{escape(heading)}</h2>
        {"".join(rows)}""")
    text.extend(("", space_text))
    html = f"""<!doctype html><html lang="zh-Hans"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{escape(label)}</title></head><body style="margin:0;background:#ffffff">
    <div style="display:none;max-height:0;overflow:hidden">{escape(report.lead)}</div>
    <div style="max-width:540px;margin:0 auto;padding:24px 5%;font:16px/1.6 -apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;color:#172030">
    <div style="font-size:14px;color:#526176"><b style="color:#172030">{label}</b><br>{report.dates}</div>
    <h1 style="margin:24px 0 8px;font-size:26px;line-height:1.3">{escape(report.headline)}</h1>
    <p style="margin:0 0 16px">{escape(report.lead)}</p>
    <div style="font-size:14px;color:#526176">{report.counts}</div>
    <p style="margin:16px 0;font-size:13px;color:#526176"><a href="{escape(url)}" style="display:inline-block;padding:10px 16px;margin-right:12px;background:#165ccc;color:#ffffff;border-radius:8px;font-size:15px;font-weight:bold;text-decoration:none">查看当前状态</a>需连接 Tailscale</p>
    {chart}{"".join(blocks)}{space}
    </div></body></html>"""
    return "\n".join(text), html


def message(week, report):
    url = os.environ["DASHBOARD_URL"]
    recipient = os.environ["REPORT_TO"]
    if not re.fullmatch(r"https://[A-Za-z0-9.-]+:8443(?:/[^?#\s]*)?", url):
        raise ValueError
    if not re.fullmatch(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]+", recipient):
        raise ValueError
    text, html = bodies(week, report, url)
    return {
        "from": "no-reply@notify.engramai.co",
        "to": [recipient],
        "subject": f"Trading Max 周报 · {report.headline} · {week}",
        "text": text,
        "html": html,
    }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def post(request):
    with build_opener(NoRedirect()).open(request, timeout=10) as response:
        return response.status, response.read(4097)


def deliver(now):
    try:
        key = credential("resend")
    except (FileNotFoundError, KeyError):
        return
    path = Path(os.environ["ADMIN_DB"])
    week, start, end = previous_week(now)
    with closing(reader(path)) as db:
        report = summary(db, start, end)
    request = Request(
        "https://api.resend.com/emails",
        data=json.dumps(message(week, report), ensure_ascii=False).encode(),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Idempotency-Key": week,
            "User-Agent": "Trading-Max-Admin",
        },
    )
    with closing(writer(path)) as db:
        with db:
            reserved = db.execute(
                """INSERT INTO weekly_reports(week, attempts) VALUES (?, 1)
                   ON CONFLICT(week) DO UPDATE SET attempts = attempts + 1
                   WHERE sent IS NULL AND attempts < 2""",
                (week,),
            )
        if not reserved.rowcount:
            return
        status, data = post(request)
        if status != 200 or len(data) > 4096:
            raise ValueError
        receipt = json.loads(data).get("id")
        if not isinstance(receipt, str) or not receipt.strip():
            raise ValueError
        with db:
            db.execute(
                "UPDATE weekly_reports SET sent=? WHERE week=?", (int(now.timestamp()), week)
            )


def main():
    try:
        deliver(datetime.now(LONDON))
    except Exception:
        sys.stderr.write("Weekly report failed.\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
