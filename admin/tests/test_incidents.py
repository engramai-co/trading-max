from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from trading_max_admin import dashboard, probe, store, transport, weekly

START = int(datetime(2026, 12, 8, 12, tzinfo=UTC).timestamp())
BASE = "v1." + "a" * 32 + "."


@pytest.fixture
def db(tmp_path):
    with closing(store.writer(tmp_path / "ops.db")) as conn:
        yield conn


def at(seconds):
    return datetime.fromtimestamp(START + seconds, UTC).isoformat()


def event(key, code, subject, start, confirmed, end=None, impact="degraded"):
    return {
        "eventId": "evt_" + str(key) * 24,
        "issueCode": code,
        "subject": subject,
        "impact": impact,
        "status": "active" if end is None else "resolved",
        "firstSeenAt": at(start),
        "lastConfirmedAt": at(confirmed),
        "resolvedAt": None if end is None else at(end),
    }


def observe(db, seconds, cursor, rows, *, active=None, partial=False, pages=()):
    common = {"schemaVersion": 1, "evaluatedAt": at(seconds)}
    state = dict(
        common,
        evaluationStatus="degraded" if partial else "ok",
        activeIssues=active if active is not None else [r for r in rows if r["status"] == "active"],
        cursor=BASE + cursor,
        runtimeSafety={"hostGuard": "ok", "apiSqlite": "ok", "workerSqlite": "ok"},
    )
    page = dict(common, hasMore=False, issues=rows, nextCursor=state["cursor"])
    read = Mock(side_effect=[state, *pages, page])
    seq, success = probe.observe(db, START + seconds, read)
    assert success
    with db:
        db.execute("UPDATE rounds SET visible=1 WHERE id=?", (seq,))
    return read


def render(tmp_path, seconds):
    return dashboard.render(
        tmp_path / "ops.db", datetime.fromtimestamp(START + seconds, UTC)
    ).decode()


def test_spend_refusal_is_an_occurrence_without_recovery(db, tmp_path):
    refusal = event(1, "model_spend_limit", "model:monthly", 0, 0, 0)
    observe(db, 0, "1", [refusal])
    report = weekly.summary(db, START, START + 1)
    assert report.days[0].opened == 1 and report.days[0].recovered == 0
    for body in weekly.bodies("week", report, "https://example.test/"):
        assert "每月" in body and "新增 1 次" in body
        assert "恢复" not in body and "最长" not in body and "无需处理" not in body
    html = render(tmp_path, 0)
    assert "单次事件" in html and "今天已恢复" not in html
    assert "每月" in html and "不到 1 分钟" not in html


@pytest.mark.parametrize("code", ["assistant_turn_failed", "assistant_tool_partial_failure"])
def test_only_successful_retry_counts_as_recovered(db, tmp_path, code):
    rows = [
        event(1, "model_spend_limit", "model:monthly", 0, 0, 0),
        event(2, code, "assistant:chat", 0, 0, 0),
        event(3, "assistant_turn_recovered", "assistant:chat", 0, 0, 0, "minor"),
    ]
    with db:
        db.executemany(
            "INSERT INTO rounds(observed,visible) VALUES (?,1)",
            ((t,) for t in range(START - store.DAY, START, 120)),
        )
    observe(db, 0, "3", rows)
    report = weekly.summary(db, START, START + 1)
    for body in weekly.bodies("week", report, "https://example.test/"):
        assert "新增 3 次" in body and "已恢复 1 次" in body
        assert "单次事件" in body and "MaxAI 重试后恢复" in body and body.count("最长") == 1
    html = render(tmp_path, 0)
    assert "新增 3 · 恢复 1" in html
    single, recovered = html.split("今天已恢复", 1)
    assert "单次事件" in single and code in single and "model_spend_limit" in single
    assert "assistant_turn_recovered" in recovered and code not in recovered


@pytest.mark.parametrize("mode", ["incremental", "fresh", "upgrade"])
def test_late_restart_merge_survives_paged_replay(db, tmp_path, mode):
    code, subject = "service_restart_loop", "service:worker"
    first = event(1, code, subject, 240, 600, 600)
    second = event(2, code, subject, 660, 690)
    survivor = event(1, code, subject, 240, 705)
    merged = dict(second, status="merged", resolvedAt=at(705), mergedIntoEventId=first["eventId"])
    if mode != "fresh":
        observe(db, 690, "2", [first, second])
    if mode == "upgrade":
        with db:
            db.execute("PRAGMA user_version=0")
            db.execute("UPDATE issues SET ended=? WHERE id=?", (START + 705, second["eventId"]))
            db.execute("UPDATE rounds SET cursor=?", (BASE + "4",))
    page = {
        "schemaVersion": 1,
        "evaluatedAt": at(705),
        "issues": [merged],
        "hasMore": True,
        "nextCursor": BASE + ("3" if mode == "incremental" else "c.3"),
    }
    if mode == "upgrade":
        state = {
            "schemaVersion": 1,
            "evaluatedAt": at(705),
            "evaluationStatus": "ok",
            "activeIssues": [survivor],
            "cursor": BASE + "4",
        }
        failed = Mock(side_effect=[state, page, TimeoutError()])
        assert not probe.observe(db, START + 705, failed)[1]
        assert db.execute("SELECT count(*) FROM issues").fetchone()[0] == 2
        assert store.latest(db)["cursor"] == BASE + "4"
    read = observe(db, 705, "4", [survivor], pages=[page])
    expected = transport.ISSUES + ("&cursor=" + BASE + "2" if mode == "incremental" else "")
    assert read.call_args_list[1].args == (expected,)
    assert read.call_args_list[2].args[0].endswith(page["nextCursor"])
    assert [r["id"] for r in db.execute("SELECT id FROM issues")] == [first["eventId"]]
    html = render(tmp_path, 705)
    assert "反复出现" not in html and "今天已恢复" not in html
    day = weekly.summary(db, START, START + 706).days[0]
    assert (day.opened, day.recovered) == (1, 0)
    resolved = event(1, code, subject, 240, 840, 840)
    read = observe(db, 900, "5", [resolved])
    assert read.call_args_list[1].args[0].endswith("&cursor=" + BASE + "4")
    observe(db, 900, "5", [merged, resolved])
    day = weekly.summary(db, START, START + 901).days[0]
    assert (day.opened, day.recovered) == (1, 1)


def test_partial_check_separates_last_confirmation_from_current_faults(db, tmp_path):
    worker = event(1, "worker_stalled", "worker:main", 0, 0, impact="outage")
    observe(db, 0, "1", [worker])
    failure = event(2, "diagnostics_rule_failed", "rule:worker", 120, 120)
    disk = event(3, "disk_space_low", "storage:filings", 120, 120)
    observe(db, 120, "3", [failure, disk], active=[worker, failure, disk], partial=True)
    html = render(tmp_path, 120)
    assert "<h1>采集程序检查未完成</h1>" in html
    current, pending = html.split("本轮待确认")
    assert "披露文件缓存超过 64 MB" in current and "采集程序停止响应" not in current
    assert "采集程序停止响应" in pending and "上次确认" in pending and "12/08 20:00" in pending
    assert (
        db.execute("SELECT confirmed FROM issues WHERE code='worker_stalled'").fetchone()[0]
        == START
    )
    closed = [dict(row, status="resolved", resolvedAt=at(240)) for row in (worker, failure, disk)]
    observe(db, 240, "6", closed)
    html = render(tmp_path, 240)
    assert "本轮待确认" not in html and html.count(worker["eventId"]) == 1
    report = weekly.summary(db, START, START + 241)
    assert dict(dict(report.sections)["已恢复的问题"])["采集程序停止响应"].startswith("1 次")


def test_partial_check_keeps_confirmed_outage_above_failed_rule(db, tmp_path):
    worker = event(1, "worker_stalled", "worker:main", 0, 0, impact="outage")
    failure = event(2, "diagnostics_rule_failed", "rule:worker", 120, 120)
    disk = event(3, "disk_space_low", "storage:installation", 120, 120, impact="outage")
    observe(db, 120, "3", [worker, failure, disk], partial=True)
    html = render(tmp_path, 120)
    assert '<div class="lead bad"><h1>磁盘可用空间不足</h1>' in html
    assert html.index(disk["eventId"]) < html.index(failure["eventId"]) < html.index("本轮待确认")


def test_single_events_show_most_recent_occurrence_after_backfill(db, tmp_path):
    latest = event(1, "assistant_turn_failed", "assistant:chat", 120, 120, 120)
    earlier = event(2, "assistant_turn_failed", "assistant:chat", 0, 0, 0)
    observe(db, 120, "1", [latest])
    observe(db, 240, "2", [earlier])
    html = render(tmp_path, 240)
    assert "2 次 · 最近 12/08 20:02" in html
    assert html.index(latest["eventId"]) < html.index(earlier["eventId"])
