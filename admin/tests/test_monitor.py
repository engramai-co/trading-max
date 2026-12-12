import base64
import gzip
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from trading_max_admin import dashboard, probe, store, transport

NOW = 1800000000
AT = datetime.fromtimestamp(NOW, UTC).isoformat()
BASE = "v1." + "a" * 32 + "."
KEY = "evt_" + "0" * 24
ISSUE = {
    "eventId": KEY,
    "issueCode": "disk_space_low",
    "subject": "storage:filings",
    "impact": "degraded",
    "status": "active",
    "firstSeenAt": AT,
    "lastConfirmedAt": AT,
}
STATE = {
    "schemaVersion": 1,
    "evaluatedAt": AT,
    "evaluationStatus": "ok",
    "activeIssues": [ISSUE],
    "cursor": BASE + "1",
}
PAGE = {
    "schemaVersion": 1,
    "evaluatedAt": AT,
    "issues": [ISSUE],
    "nextCursor": BASE + "1",
    "hasMore": False,
}


@pytest.fixture
def connection(tmp_path):
    with closing(store.writer(tmp_path / "ops.db")) as db:
        yield db


def feed(path):
    return STATE if path == transport.STATE else PAGE


def test_atomic_cursor_expiry_catchup_and_recovery(connection):
    db = connection
    assert probe.observe(db, NOW, feed) == (1, True)
    state = dict(STATE, cursor=BASE + "3", activeIssues=[])
    closed = dict(ISSUE, status="resolved", resolvedAt=AT)
    older = dict(closed, eventId="evt_" + "a" * 24)
    start = dict(PAGE, issues=[older], hasMore=True, nextCursor=BASE + "c.2")
    end = dict(PAGE, issues=[closed], nextCursor=BASE + "3")
    read = Mock(side_effect=[state, transport.Expired, state, start, TimeoutError()])
    assert probe.observe(db, NOW + 1, read) == (2, False)
    assert store.latest(db)["cursor"] == BASE + "1"
    assert db.execute("SELECT count(*) FROM issues WHERE ended IS NULL").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM issues").fetchone()[0] == 1
    read = Mock(side_effect=[state, transport.Expired, state, start, end])
    assert probe.observe(db, NOW + 2, read) == (3, True)
    assert read.call_args_list[1].args[0].endswith("&cursor=" + BASE + "1")
    assert read.call_args_list[3].args[0] == transport.ISSUES
    assert read.call_args_list[4].args[0].endswith("&cursor=" + BASE + "c.2")
    assert store.latest(db)["cursor"] == BASE + "3"
    assert db.execute("SELECT count(*) FROM issues WHERE ended IS NOT NULL").fetchone()[0] == 2
    with db:
        db.execute("UPDATE rounds SET visible=1")
    assert store.recovered_gaps(db)[0]["ended"] == NOW + 2


@pytest.mark.parametrize(
    "changed",
    [
        {"schemaVersion": 2},
        {"evaluatedAt": None},
        {"nextCursor": BASE + "2"},
        {"issues": [dict(ISSUE, subject="private details")]},
        {"hasMore": "false"},
        {"issues": [dict(ISSUE, status="resolved", resolvedAt=AT)]},
    ],
)
def test_bad_page_cannot_erase_last_observation(connection, changed):
    probe.observe(connection, NOW, feed)

    def read(path):
        return STATE if path == transport.STATE else dict(PAGE, **changed)

    assert probe.observe(connection, NOW + 60, read) == (2, False)
    assert store.latest(connection)["evaluated"] == NOW
    assert connection.execute("SELECT count(*) FROM issues WHERE ended IS NULL").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (ConnectionRefusedError(), "network"),
        (TimeoutError(), "network"),
        (transport.Unavailable("service"), "service"),
        (transport.Unavailable("auth"), "auth"),
    ],
)
def test_one_gap_until_first_recovery(connection, failure, reason):
    for i in (0, 120):
        assert not probe.observe(connection, NOW + i, Mock(side_effect=failure))[1]
        assert store.latest(connection)["fault"] == reason
    assert probe.observe(connection, NOW + 240, feed)[1]
    with connection:
        connection.execute("UPDATE rounds SET visible=1")
    assert store.recovered_gaps(connection) == [
        {"started": NOW, "fault": reason, "ended": NOW + 240}
    ]


def test_dashboard_fails_closed_read_only_and_stale(connection, tmp_path):
    path = tmp_path / "ops.db"

    def html(offset):
        return dashboard.render(path, datetime.fromtimestamp(NOW + offset, dashboard.ZONE)).decode()

    assert "看不见" in html(0)
    probe.observe(connection, NOW, feed)
    assert "看不见" in html(0)
    with connection:
        connection.execute("UPDATE rounds SET visible=1")
    assert "仍有影响" in html(0)
    assert "看不见" in html(361) and "披露文件缓存" in html(361)
    assert not probe.observe(connection, NOW + 400, feed)[1]
    assert "看不见" in html(400)
    with closing(store.reader(path)) as r, pytest.raises(sqlite3.OperationalError):
        r.execute("DELETE FROM issues")


@pytest.mark.parametrize(
    ("hub", "visible"), [(True, True), (False, True), (True, False), (False, False)]
)
def test_independent_heartbeats(monkeypatch, tmp_path, hub, visible):
    sent = []
    observe = probe.observe

    def sample(db, now):
        return observe(db, NOW, feed if hub else Mock(side_effect=TimeoutError()))

    monkeypatch.setattr(probe, "observe", sample)

    def check(seq):
        with closing(store.reader(tmp_path / "ops.db")) as db:
            assert store.latest(db)["id"] == seq
        return visible

    assert (
        probe.run(tmp_path / "ops.db", check, lambda name, ok: sent.append((name, ok))) == visible
    )
    assert sent == [("hc-hub", hub), ("hc-page", visible)]


def test_gzip_and_body_limits():
    response = Mock()
    response.getheader.return_value = "gzip"
    response.read.return_value = gzip.compress(b"synthetic data")
    assert transport.body(response) == b"synthetic data"
    response.read.return_value = gzip.compress(b"a" * (transport.MAX_BODY + 1))
    with pytest.raises(ValueError):
        transport.body(response)


def test_only_exact_operations():
    assert transport.allowed_path(transport.ISSUES + "&cursor=" + BASE + "2")
    for path in (
        "/",
        "/v1/settings",
        "/admin/v1/../settings",
        "//evil",
        transport.STATE + "?key=x",
        transport.ISSUES + "&cursor=" + BASE + "2&x=1",
    ):
        assert not transport.allowed_path(path)


def test_auth_requires_serve_identity_and_credential():
    headers = {
        "Tailscale-User-Login": "owner",
        "X-Forwarded-Proto": "https",
        "Authorization": "Basic " + base64.b64encode(b"admin:synthetic-secret").decode(),
    }

    def accepted(h):
        return dashboard.authenticated(h, "owner", "synthetic-secret")

    assert accepted(headers)
    for key in headers:
        assert not accepted(headers | {key: "other"})
    assert not accepted(headers | {"Tailscale-Funnel-Request": "?1"})


def test_heartbeat_has_no_payload_and_does_not_follow_redirects(monkeypatch):
    path = "/00000000-0000-0000-0000-000000000000"
    monkeypatch.setattr(transport, "credential", lambda _: "https://hc-ping.com" + path)
    http = Mock()
    monkeypatch.setattr(transport.http.client, "HTTPSConnection", http)
    http.return_value.getresponse.return_value.status = 302
    with pytest.raises(transport.Unavailable):
        transport.heartbeat("hc-page", False)
    http.return_value.request.assert_called_once_with("POST", path + "/fail", body=b"")


def test_new_epoch_retains_unresolved_evidence_without_blocking_recovery(connection, tmp_path):
    probe.observe(connection, NOW, feed)
    cursor = "v1." + "b" * 32 + ".0"
    state = dict(STATE, cursor=cursor, activeIssues=[])
    page = dict(PAGE, nextCursor=cursor, issues=[])
    reset = Mock(side_effect=[state, transport.Expired, state, page])
    assert probe.observe(connection, NOW + 60, reset) == (2, True)
    assert probe.observe(connection, NOW + 120, Mock(side_effect=[state, page])) == (3, True)
    assert store.latest(connection)["cursor"] == cursor
    row = connection.execute("SELECT * FROM issues").fetchone()
    assert row["lost"] == NOW + 60 and row["ended"] is None
    html = dashboard.render(
        tmp_path / "ops.db", datetime.fromtimestamp(NOW + 120, dashboard.ZONE)
    ).decode()
    assert "无法确认是否恢复" in html and "披露文件缓存" in html


def test_partial_evaluation_reports_confirmed_issues_and_no_all_clear(connection, tmp_path):
    failure = dict(
        ISSUE,
        eventId="evt_" + "1" * 24,
        issueCode="diagnostics_rule_failed",
        subject="rule:data_freshness",
    )
    state = dict(STATE, evaluationStatus="degraded", activeIssues=[failure, ISSUE])
    page = dict(PAGE, issues=[failure, ISSUE])
    assert probe.observe(connection, NOW, Mock(side_effect=[state, page])) == (1, True)
    with connection:
        connection.execute("UPDATE rounds SET visible=1")
    html = dashboard.render(
        tmp_path / "ops.db", datetime.fromtimestamp(NOW, dashboard.ZONE)
    ).decode()
    assert "数据新鲜度检查未完成" in html and "披露文件缓存超过 64 MB" in html
    assert "部分看不见" in html and "运行正常" not in html
    assert store.latest(connection)["cursor"] == BASE + "1"
    with connection:
        connection.execute("UPDATE rounds SET evaluated=?", (NOW - 350,))
    expired = dashboard.render(
        tmp_path / "ops.db", datetime.fromtimestamp(NOW + 20, dashboard.ZONE)
    ).decode()
    assert "Hub 诊断数据过期" in expired and "部分看不见" not in expired


def test_hub_recovers_while_freshness_remains_degraded(connection, tmp_path):
    for offset, fault in ((0, "partial"), (120, "service"), (240, "partial")):
        store.record(connection, NOW + offset, fault=fault)
    with connection:
        connection.execute("UPDATE rounds SET visible=1, evaluated=?", (NOW,))
    html = dashboard.render(
        tmp_path / "ops.db", datetime.fromtimestamp(NOW + 240, dashboard.ZONE)
    ).decode()
    assert "部分看不见" in html and "运行正常" not in html
    assert html.count("Mac mini 可达，Hub 无响应") == 1
    assert store.recovered_gaps(connection) == [
        {"started": NOW + 120, "fault": "service", "ended": NOW + 240}
    ]


def test_partial_observations_do_not_hide_silent_or_unread_rounds(connection):
    for offset in (0, 480, 600, 720):
        store.record(connection, NOW + offset, fault="partial")
    with connection:
        connection.execute("UPDATE rounds SET visible=1 WHERE observed!=?", (NOW + 600,))
    assert store.recovered_gaps(connection) == [
        {"started": NOW + 360, "fault": "silent", "ended": NOW + 480},
        {"started": NOW + 600, "fault": "readback", "ended": NOW + 720},
    ]
