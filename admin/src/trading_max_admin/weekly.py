"""Previous London calendar week, delivered from the standalone admin host."""

import json
import os
import re
import sys
from contextlib import closing
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

from .dashboard import FAULTS, NAMES, issue_title
from .store import reader, recovered_gaps, writer
from .transport import credential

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


def summary(db, start, end):
    groups = {"仍未恢复": [], "本周新增": [], "本周已恢复": [], "失去跟踪": [], "观测中断": []}
    for code, subject, began, ended, lost in db.execute(
        """SELECT code, subject, started, ended, lost FROM issues
           WHERE started < ? AND coalesce(ended, lost, ?) >= ? ORDER BY started, code""",
        (end, end, start),
    ):
        name = f"{issue_title(code, subject)} ({code})" if code in NAMES else "未知问题"
        line = f"{name} · {stamp(began)} 起"
        if began >= start:
            groups["本周新增"].append(line)
        if ended is not None and ended < end:
            groups["本周已恢复"].append(f"{line} · {stamp(ended)} 恢复")
        elif lost is not None and lost < end:
            groups["失去跟踪"].append(f"{line} · {stamp(lost)} 失去跟踪")
        else:
            days = (london(end) - london(began)).days
            duration = f"已持续 {days} 天" if days else "不足 1 天"
            groups["仍未恢复"].append(f"{line} · {duration}")

    for gap in recovered_gaps(db, window=(start, end)):
        left, right = max(start, gap["started"]), gap["ended"]
        if right > left:
            reason = FAULTS.get(gap["fault"], "观测异常")
            minutes = (right - left + 59) // 60
            groups["观测中断"].append(
                f"{reason} · {stamp(left)} 至 {stamp(right)} · {minutes} 分钟"
            )
    lines = []
    for title, entries in groups.items():
        if entries:
            lines.extend(["", f"{title}（{len(entries)}）", *entries])
    return "\n".join(lines).strip() or "本周无问题"


def message(week, report):
    url = os.environ["DASHBOARD_URL"]
    recipient = os.environ["REPORT_TO"]
    if not re.fullmatch(r"https://[A-Za-z0-9-]+\.[A-Za-z0-9-]+\.ts\.net:8443/?", url):
        raise ValueError
    if not re.fullmatch(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]+", recipient):
        raise ValueError
    subject = f"Trading Max 运维周报 · {week}"
    body = f"{subject}（伦敦时间）\n\n{report}"
    html = escape(body).replace("\n", "<br>")
    return {
        "from": "no-reply@notify.engramai.co",
        "to": [recipient],
        "subject": subject,
        "text": f"{body}\n\n私有管理页 {url}",
        "html": f'<div lang="zh-Hans">{html}<br><br><a href="{escape(url)}">私有管理页</a></div>',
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
