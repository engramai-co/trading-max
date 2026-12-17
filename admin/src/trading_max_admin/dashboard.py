"""Read-only, server-rendered operations dashboard."""

import base64
import binascii
import hmac
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from .store import FRESH, latest, reader, snapshot
from .transport import credential

ZONE = ZoneInfo("Asia/Taipei")
STYLE = Path(__file__).with_name("styles.css").read_text()
NAMES = {
    "data_source_stale": "数据更新滞后",
    "data_source_partial": "数据缺了一部分",
    "worker_stalled": "采集程序停止响应",
    "account_refresh_failed": "账户同步失败",
    "disk_space_low": "磁盘可用空间不足",
    "backup_overdue": "备份逾期",
    "model_spend_limit": "模型花费达到上限",
    "assistant_turn_failed": "MaxAI 对话失败",
    "assistant_tool_partial_failure": "MaxAI 部分工具失败",
    "assistant_turn_recovered": "MaxAI 重试后恢复",
    "service_restart_loop": "服务反复重启",
    "diagnostics_rule_failed": "诊断检查未完成",
    "diagnostics_store_unavailable": "诊断记录无法读取",
    "diagnostics_round_timeout": "诊断轮次超时",
    "diagnostics_monitoring_gap": "监控中断",
}
FAULTS = {
    "network": "无法连接 Mac mini",
    "service": "Mac mini 可达，Hub 无响应",
    "auth": "Hub 拒绝了探针凭据",
    "partial": "有检查未完成，已列出能够确认的问题",
    "stale": "Hub 诊断数据过期",
    "evaluation": "Hub 尚未完成诊断",
    "inconsistent": "两路诊断数据无法核对",
    "silent": "超过六分钟没有新观测",
    "readback": "管理页未确认最新一轮数据",
}
IMPACT = {"minor": "轻微", "degraded": "部分受影响", "outage": "不可用"}
SAFETY_CHECKS = (
    ("host_guard", "Host 防护"),
    ("api_sqlite", "SQLite · API"),
    ("worker_sqlite", "SQLite · Worker"),
)
SAFETY_LABELS = {
    "ok": ("正常", "good"),
    "degraded": ("降级", "bad"),
    "unknown": ("未知", "unknown"),
}


def fmt(value):
    return datetime.fromtimestamp(value, ZONE).strftime("%m/%d %H:%M") if value else "尚无记录"


def issue_title(code, subject):
    title = NAMES.get(code, code)
    if subject == "storage:filings" and code == "disk_space_low":
        title = "披露文件缓存超过 64 MB"
    if subject == "rule:data_freshness" and code == "diagnostics_rule_failed":
        title = "数据新鲜度检查未完成"
    return title


def entry(item):
    start, end = item["started"], item["ended"]
    if "fault" in dict(item):
        title, label, detail = FAULTS[item["fault"]], "观测中断", "OVH → Mac mini"
    else:
        title = issue_title(item["code"], item["subject"])
        label = IMPACT[item["impact"]]
        detail = f"{item['subject']} · 最后确认 {fmt(item['confirmed'])} · {item['id']}"
    badge = "失去跟踪" if dict(item).get("lost") else "已恢复" if end else label
    duration = f" 至 {fmt(end)}" if end else " 起"
    return f"""<details><summary>
    <span class="tag {"past" if end else ""}">{badge}</span>
    <strong>{escape(title)}</strong><time>{fmt(start)}{duration}</time>
    </summary><p>{escape(detail)}</p></details>"""


def section(title, items, last, empty):
    content = "".join(map(entry, items)) or f'<p class="empty">{empty}</p>'
    return f"""<section><div class="caption"><h2>{title} <span>{len(items)}</span></h2>
    <small>最后有效观测 {fmt(last)}</small></div>{content}</section>"""


def safety_section(checks, last):
    rows = "".join(
        f'<li><span class="tag {tone}">{label}</span><strong>{title}</strong></li>'
        for title, (label, tone) in checks
    )
    return f"""<section><div class="caption"><h2>运行防护</h2>
    <small>最后有效观测 {fmt(last)}</small></div><ul class="checks">{rows}</ul></section>"""


def render(path, now):
    last, issues, gaps = snapshot(path, now)
    evaluated = last and last["evaluated"]
    fault = last and last["fault"]
    if not last or now.timestamp() - last["observed"] > FRESH:
        fault = "silent"
    elif not last["visible"]:
        fault = "readback"
    elif fault in (None, "partial") and (
        not evaluated or not -60 <= now.timestamp() - evaluated <= FRESH
    ):
        fault = "stale"
    active = [row for row in issues if row["ended"] is None and not row["lost"]]
    unknown = [row for row in issues if row["lost"]]
    severity = {"outage": 0, "degraded": 1, "minor": 2}
    active.sort(key=lambda r: severity[r["impact"]])
    blind = bool(fault and fault != "partial")
    last_map = dict(last) if last else {}
    raw_checks = [
        (
            title,
            "unknown"
            if blind
            else last_map.get(column)
            if last_map.get(column) in SAFETY_LABELS
            else "unknown",
        )
        for column, title in SAFETY_CHECKS
    ]
    rendered_checks = [(title, SAFETY_LABELS[state]) for title, state in raw_checks]
    degraded_safety = any(state == "degraded" for _, state in raw_checks)
    unknown_safety = any(state == "unknown" for _, state in raw_checks)
    status, tone = ("仍有影响", "bad") if active or degraded_safety else ("运行正常", "good")
    note = ""
    if unknown and not active and not degraded_safety:
        status, tone = "旧记录待确认", "unknown"
    elif unknown_safety and not active and not degraded_safety:
        status, tone = "部分看不见", "unknown"
    if fault == "partial":
        status, tone = "部分看不见", "unknown"
        note = f"<p>{FAULTS[fault]}。</p>"
    elif fault:
        status, tone = "看不见", "unknown"
        note = f"<p>{FAULTS[fault]}。以下保留上次确认的记录。</p>"
    boundary = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    history = sorted(
        [r for r in [*issues, *gaps] if r["ended"]], key=lambda r: r["ended"], reverse=True
    )
    today = [r for r in history if r["ended"] >= boundary]
    older = [r for r in history if r["ended"] < boundary]
    return f"""<!doctype html><html lang="zh-Hans"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{status} · Trading Max 运维</title><style>{STYLE}</style></head>
    <body><main><header><b>Trading Max <span>/ 运维</span></b><a href="/">刷新</a></header>
    <div class="state {tone}"><h1>{status}</h1><small>台北时间 · {fmt(int(now.timestamp()))}</small></div>{note}
    {safety_section(rendered_checks, evaluated)}
    {section("上次仍在影响" if fault and fault != "partial" else "仍在影响", active, evaluated, "当前无法确认" if fault else "没有未解决的问题")}
    {section("历史缺口 · 无法确认是否恢复", unknown, evaluated, "") if unknown else ""}
    {section("今天已恢复", today, evaluated, "今天没有恢复记录")}
    {section("近 30 天 · 今天以前", older, evaluated, "没有更早的恢复记录")}
    </main></body></html>""".encode()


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
