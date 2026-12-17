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
            "INSERT INTO rounds(observed,visible,cursor) VALUES (?,1,?)",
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
        assert "本周无问题" in payload[field]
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
                "INSERT INTO issues VALUES (?,?,?,?,?,?,?,?)",
                (f"{AMOUNT}-{index}", code, AMOUNT, AMOUNT, began, began, ended, lost),
            )
    weekly.deliver(NOW)
    payload = json.loads(offline.call_args.args[0].data)
    for body in (payload["text"], payload["html"]):
        assert "仍未恢复（3）" in body and "本周新增（3）" in body
        assert "本周已恢复（2）" in body and "失去跟踪（1）" in body
        assert "备份逾期 (backup_overdue)" in body and "已持续 8 天" in body
        assert "不足 1 天" in body and "未知问题" in body
        assert body.count("worker_stalled") == 2
        assert "model_spend_limit" not in body and "account_refresh_failed" not in body
        assert AMOUNT not in body and "本周无问题" not in body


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
    assert "本周无问题" not in report
    assert f"· {minutes} 分钟" in report


@pytest.mark.parametrize("fault", ["network", "partial", "readback"])
def test_gaps_spanning_week_edges(db, fault):
    observe(db, range(START - 120, END, 120))
    with db:
        db.execute(
            "UPDATE rounds SET fault=?,visible=? WHERE observed<=? OR observed>=?",
            (None if fault == "readback" else fault, fault != "readback", START, END - 120),
        )
    report = weekly.summary(db, START, END)
    assert "观测中断（2）" in report
    assert report.count("· 2 分钟") == 2


@pytest.mark.parametrize(
    ("date", "key", "hours"),
    [
        ((2026, 3, 30), "2026-W13", 167),
        ((2026, 10, 26), "2026-W43", 169),
        ((2027, 1, 4), "2026-W53", 168),
    ],
)
def test_london_midnights(date, key, hours):
    week, start, end = weekly.previous_week(datetime(*date, 9, tzinfo=weekly.LONDON))
    assert week == key and end - start == hours * 3600
    for t in (start, end):
        assert weekly.london(t).weekday() == weekly.london(t).hour == 0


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
