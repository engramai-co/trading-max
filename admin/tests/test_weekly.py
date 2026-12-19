import json
import sqlite3
from contextlib import closing
from datetime import datetime
from unittest.mock import Mock
from urllib.request import OpenerDirector

import pytest

from trading_max_admin import weekly
from trading_max_admin.store import DAY, FRESH, writer

NOW = datetime(2026, 12, 14, 9, tzinfo=weekly.LONDON)
WEEK, START, END = weekly.previous_week(NOW)
URL = "https://ops.example.test:8443/"
AMOUNT = "GBP 98765.43"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected urllib network access")

    monkeypatch.setattr(OpenerDirector, "open", forbidden)
    fake = Mock(return_value=(200, b'{"id":"synthetic"}'))
    monkeypatch.setattr(weekly, "post", fake)
    return fake


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "ops.db"
    monkeypatch.setenv("ADMIN_DB", str(path))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("DASHBOARD_URL", URL)
    monkeypatch.setenv("REPORT_TO", "owner@example.org")
    (tmp_path / "resend").write_text("synthetic-secret")
    with closing(writer(path)) as conn:
        yield conn


def observe(db, times):
    with db:
        db.executemany(
            "INSERT INTO rounds(observed,visible,cursor,host_guard,api_sqlite,worker_sqlite) VALUES (?,1,?,'ok','ok','ok')",
            ((t, AMOUNT) for t in times),
        )


def test_complete_week_and_rerun(db, offline):
    observe(db, range(START, END, 120))
    weekly.deliver(NOW)
    weekly.deliver(NOW)
    offline.assert_called_once()
    request = offline.call_args.args[0]
    assert request.full_url == "https://api.resend.com/emails"
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer synthetic-secret"
    assert request.get_header("Idempotency-key") == "2026-W50"
    payload = json.loads(request.data)
    assert payload["from"] == "no-reply@notify.engramai.co"
    assert payload["to"] == ["owner@example.org"]
    for field in ("text", "html"):
        assert "上周未发现异常" in payload[field]
        assert "无需处理" in payload[field]
        assert URL in payload[field]
        assert AMOUNT not in payload[field]
    assert db.execute("SELECT sent FROM weekly_reports").fetchone()[0] == int(NOW.timestamp())


def test_incidents_at_week_boundaries(db, offline):
    observe(db, range(START, END, FRESH))
    cases = [
        ("backup_overdue", START - DAY, END, None),
        ("worker_stalled", START, END - 1, None),
        ("disk_space_low", END - 1, None, None),
        ("service_restart_loop", START - DAY, START, None),
        ("data_source_stale", START - DAY, None, START + 1),
        ("model_spend_limit", END, None, None),
        ("account_refresh_failed", START - DAY, START - 1, None),
        (AMOUNT, START + DAY, None, None),
    ]
    with db:
        for index, (code, began, ended, lost) in enumerate(cases):
            db.execute(
                "INSERT INTO issues (id,code,subject,impact,started,confirmed,ended,lost) VALUES (?,?,?,?,?,?,?,?)",
                (f"{AMOUNT}-{index}", code, AMOUNT, AMOUNT, began, began, ended, lost),
            )
    weekly.deliver(NOW)
    payload = json.loads(offline.call_args.args[0].data)
    for body in (payload["text"], payload["html"]):
        assert "3 项未恢复" in body and "新增 3 次" in body
        assert "已恢复 2 次" in body and "待核实 1 项" in body
        assert "备份逾期" in body and "已持续 8 天" in body
        assert "不到 1 分钟" in body and "未知问题" in body
        assert body.count("采集程序停止响应") == 1
        assert "worker_stalled" not in body and "模型花费" not in body
        assert "账户同步失败" not in body and "失去跟踪" in body
        assert AMOUNT not in body and "上周未发现异常" not in body
    assert AMOUNT not in payload["subject"]


@pytest.mark.parametrize(
    ("times", "minutes"),
    [
        ([], 10080),
        ([END - 180, END - 60], 10077),
        ([START - 60, END + 60], 10075),
        ([START, START + 120], 10072),
        (range(START + FRESH + 60, END, 120), 7),
    ],
)
def test_blind_time(db, times, minutes):
    observe(db, times)
    report = weekly.summary(db, START, END)
    assert "上周未发现异常" not in report.headline
    assert f"合计 {weekly.elapsed(minutes * 60)}" in report.sections[-1][1][0][0]


@pytest.mark.parametrize("fault", ["network", "partial", "readback"])
def test_gaps_spanning_week_edges(db, fault):
    observe(db, range(START - 120, END, 120))
    with db:
        db.execute(
            "UPDATE rounds SET fault=?,visible=? WHERE observed<=? OR observed>=?",
            (None if fault == "readback" else fault, fault != "readback", START, END - 120),
        )
    report = weekly.summary(db, START, END)
    title, detail = report.sections[-1][1][0]
    assert "2 段检查不完整，合计 4 分钟" in title
    assert "持续 2 分钟" in detail


@pytest.mark.parametrize(
    ("date", "key", "hours"),
    [
        ((2026, 3, 30), "2026-W13", 167),
        ((2026, 10, 26), "2026-W43", 169),
        ((2027, 1, 4), "2026-W53", 168),
    ],
)
def test_london_midnights(db, date, key, hours):
    week, start, end = weekly.previous_week(datetime(*date, 9, tzinfo=weekly.LONDON))
    assert week == key and end - start == hours * 3600
    for t in (start, end):
        assert weekly.london(t).weekday() == weekly.london(t).hour == 0
    days = weekly.summary(db, start, end).days
    assert len(days) == 7 and all(weekly.london(d.start).hour == 0 for d in days)
    assert days[-1].end - days[-1].start == (hours - 144) * 3600
    assert sum(d.gap for d in days) == hours * 3600


def test_daily_counts_preserve_backfilled_events_and_distinguish_unknown_from_zero(db):
    observe(db, range(START + 2 * DAY, END, 120))
    with db:
        db.executemany(
            "INSERT INTO issues (id,code,subject,impact,started,confirmed,ended,lost) VALUES (?,'worker_stalled','worker:main','outage',?,?,?,NULL)",
            [
                ("earlier", START - 1, START, START + 30),
                ("backfilled", START, START, START + DAY),
                ("sunday", END - 1, END - 1, END),
                ("next-week", END, END, None),
            ],
        )
    report = weekly.summary(db, START, END)
    assert [d.opened for d in report.days] == [1, 0, 0, 0, 0, 0, 1]
    assert [d.recovered for d in report.days] == [1, 1, 0, 0, 0, 0, 0]
    assert "新增 2 次" in report.counts and "已恢复 2 次" in report.counts
    text, html = weekly.bodies(WEEK, report, URL)
    assert "周一 1*　周二 —　周三 0" in text and "周日 1" in text
    assert html.count('<th scope="col"') == 7 and ">—</td>" in html and ">0</td>" in html
    assert "<img" not in html and "<svg" not in html and html.count("<a ") == 1
    for body in (text, html):
        assert "只计已知次数" in body and "次数未知" in body


def test_no_credentials(db, tmp_path, monkeypatch, offline):
    (tmp_path / "resend").unlink()
    monkeypatch.delenv("REPORT_TO")
    assert weekly.main() == 0
    monkeypatch.delenv("CREDENTIALS_DIRECTORY")
    assert weekly.main() == 0
    offline.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "http://ops.example.test:8443",
        URL + "?secret",
        URL + "#fragment",
        "https://ops.example.test:443/",
    ],
)
def test_private_link_only(db, monkeypatch, url, offline):
    monkeypatch.setenv("DASHBOARD_URL", url)
    assert weekly.main() == 1
    offline.assert_not_called()


@pytest.mark.parametrize(
    "result",
    [
        (403, b"synthetic-secret"),
        (200, b"{}"),
        (200, b"bad"),
        (200, b"x" * 4097),
        OSError("synthetic-secret"),
    ],
)
def test_failed_delivery(db, offline, capsys, result):
    offline.side_effect = [result]
    assert weekly.main() == 1
    offline.assert_called_once()
    assert db.execute("SELECT count(sent) FROM weekly_reports").fetchone()[0] == 0
    assert capsys.readouterr() == ("", "Weekly report failed.\n")


def test_receipt_write_failure_limits_resends(db, offline):
    db.execute("""CREATE TRIGGER reject_receipt BEFORE UPDATE OF sent ON weekly_reports
                  BEGIN SELECT RAISE(ABORT,'offline'); END""")
    for _ in range(2):
        with pytest.raises(sqlite3.IntegrityError):
            weekly.deliver(NOW)
    weekly.deliver(NOW)
    assert offline.call_count == 2
    assert all(c.args[0].get_header("Idempotency-key") == WEEK for c in offline.call_args_list)


def test_prioritises_effect_and_bounds_a_noisy_week(db, offline):
    observe(db, range(START, END, 120))
    rows = [
        ("disk_space_low", "storage:filings", "minor"),
        ("data_source_partial", "source:research_technical", "degraded"),
        ("data_source_partial", "source:research_market", "degraded"),
        ("data_source_stale", "source:alert_quotes_watchlist", "degraded"),
        ("data_source_stale", "source:broker_live", "outage"),
    ]
    with db:
        db.executemany(
            "INSERT INTO issues (id,code,subject,impact,started,confirmed,ended,lost) VALUES (?,?,?,?,?,?,NULL,NULL)",
            (
                (str(i), code, subject, impact, START + i, END - 1)
                for i, (code, subject, impact) in enumerate(rows)
            ),
        )
        db.executemany(
            "INSERT INTO issues (id,code,subject,impact,started,confirmed,ended,lost) VALUES (?,'worker_stalled','worker:main','outage',?,?,?,NULL)",
            (
                (f"worker-{i}", START + i * 600, START + i * 600 + 10, START + i * 600 + 300)
                for i in range(70)
            ),
        )
    weekly.deliver(NOW)
    payload = json.loads(offline.call_args.args[0].data)
    assert "截至周末，5 项未恢复" in payload["subject"]
    for body in (payload["html"], payload["text"]):
        assert "新增 75 次" in body and "已恢复 70 次" in body
        assert "另有 1 项未恢复" in body
        assert body.index("核对余额和持仓") < body.index(URL) < body.index("周末仍在影响")
        assert (
            body.index("账户余额和持仓更新滞后")
            < body.index("自选股报价更新滞后")
            < body.index("技术指标")
        )
        assert "研究页行情" in body and "披露文件" not in body
        assert body.count("采集程序停止响应") == 1 and "70 次 · 最长 5 分钟" in body
        assert "source:" not in body and "worker-" not in body
        assert len(body.encode()) < 10000
    assert payload["html"].count("<a ") == 1
    assert "https://" not in payload["html"].replace(URL, "")


def test_ended_issue_can_cross_summer_time_without_inventing_an_hour(db):
    start = int(datetime(2026, 3, 29, 0, 30, tzinfo=weekly.LONDON).timestamp())
    end = start + 3600
    observe(db, range(start, end, 120))
    with db:
        db.execute(
            "INSERT INTO issues (id,code,subject,impact,started,confirmed,ended,lost) VALUES ('x','worker_stalled','worker:main','outage',?,?,?,NULL)",
            (start - 600, start, end - 60),
        )
    report = weekly.summary(db, start, end)
    assert report.headline == "1 次异常已恢复"
    assert "新增 0 次" in report.counts and "已恢复 1 次" in report.counts
    assert "最长 59 分钟" in report.sections[0][1][0][1]


@pytest.mark.parametrize("state", ["unknown", "degraded"])
def test_week_end_guard_status_prevents_false_all_clear(db, state):
    observe(db, range(START, END + 120, 120))
    with db:
        db.execute("UPDATE rounds SET api_sqlite=? WHERE observed=?", (state, END - 120))
    report = weekly.summary(db, START, END)
    assert "SQLite · API" in report.lead and "防护" in report.headline
    assert "无需处理" not in report.lead


def test_guard_recovery_is_distinct_from_a_quiet_week(db):
    observe(db, range(START, END, 120))
    with db:
        db.execute(
            "UPDATE rounds SET host_guard='degraded',worker_sqlite='unknown' WHERE observed=?",
            (START + DAY,),
        )
    report = weekly.summary(db, START, END)
    assert report.headline == "运行防护曾有异常"
    for body in weekly.bodies(WEEK, report, URL):
        assert "曾降级，周末检查已通过" in body and "曾缺少检查结果，周末检查已通过" in body
        assert "上周未发现异常" not in body
    with db:
        db.execute("UPDATE rounds SET fault='network' WHERE observed=?", (END - 120,))
    report = weekly.summary(db, START, END)
    assert report.headline == "周末状态待确认"
    assert "周末检查已通过" not in weekly.bodies(WEEK, report, URL)[0]


def test_first_week_distinguishes_missing_observations_from_service_failure(db):
    observe(db, range(END - DAY, END, 120))
    with db:
        db.execute(
            "UPDATE rounds SET host_guard='unknown',api_sqlite='unknown',worker_sqlite='unknown'"
        )
    report = weekly.summary(db, START, END)
    for body in weekly.bodies(WEEK, report, URL):
        assert "全部 3 项检查" in body and body.count("周末状态未知") == 1
        assert "合计 6 天" in body and "当时的服务状态无法确认" in body
        assert "超过六分钟" not in body


def test_unobserved_weekend_does_not_claim_old_problems_are_current(db):
    observe(db, range(START, END - 7200, 120))
    with db:
        db.execute(
            "INSERT INTO issues (id,code,subject,impact,started,confirmed,ended,lost) VALUES ('x','worker_stalled','worker:main','outage',?,?,NULL,NULL)",
            (START, START),
        )
    report = weekly.summary(db, START, END)
    assert report.headline == "周末状态待确认"
    for body in weekly.bodies(WEEK, report, URL):
        assert "尚未收到恢复记录" in body and "采集程序停止响应" in body
        assert "已持续" not in body and "周末仍在影响" not in body
