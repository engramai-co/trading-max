import base64
import gzip
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from trading_max_admin import dashboard, probe, store, transport, weekly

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


def test_taipei_trend_separates_recoveries_and_incomplete_hours(connection, tmp_path):
    now = datetime(2026, 12, 14, 1, tzinfo=dashboard.ZONE)
    midnight = int(now.timestamp()) - 3600
    with connection:
        connection.executemany(
            "INSERT INTO rounds(observed,evaluated,visible,fault) VALUES (?,?,1,?)",
            (
                (t, t, "partial" if midnight - 120 <= t < midnight + 240 else None)
                for t in range(midnight - 7 * store.DAY, midnight + 3601, 120)
            ),
        )
        connection.executemany(
            "INSERT INTO issues VALUES (?,'worker_stalled','worker:main','outage',?,?,?,NULL)",
            [
                ("old", midnight - store.DAY, midnight - 1, midnight),
                ("today", midnight, midnight + 1, None),
                ("now", midnight + 3600, midnight + 3600, None),
            ],
        )
    html = dashboard.render(tmp_path / "ops.db", now).decode()
    assert "00:00–01:00 最多，2 次" in html and "12/14 最多，2 次" in html
    assert "监控缺口 6 分钟" in html and "监控记录完整" not in html
    assert "23:00–00:00 · 新增 — · 恢复 — · 监控缺口 2 分钟" in html
    assert "12/14 · 新增 2* · 恢复 1* · 监控缺口 4 分钟" in html
    assert html.count('<th scope="row">') == 24 + 7
    assert "<script" not in html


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


@pytest.mark.parametrize(
    ("field", "label"),
    [
        ("hostGuard", "Host 防护"),
        ("apiSqlite", "SQLite · API"),
        ("workerSqlite", "SQLite · Worker"),
    ],
)
def test_runtime_safety_three_injections_and_recovery_clear(connection, tmp_path, field, label):
    all_ok = {"hostGuard": "ok", "apiSqlite": "ok", "workerSqlite": "ok"}
    degraded = {**all_ok, field: "degraded"}
    clean_state = dict(STATE, activeIssues=[], cursor=BASE + "0", runtimeSafety=degraded)
    clean_page = dict(PAGE, issues=[], nextCursor=BASE + "0")
    assert probe.observe(connection, NOW, Mock(side_effect=[clean_state, clean_page])) == (1, True)
    with connection:
        connection.execute("UPDATE rounds SET visible=1")
    html = dashboard.render(
        tmp_path / "ops.db", datetime.fromtimestamp(NOW, dashboard.ZONE)
    ).decode()
    assert "仍有影响" in html and "运行正常" not in html
    assert f'<li><span class="tag bad">降级</span><strong>{label}</strong></li>' in html
    assert html.count('<span class="tag bad">降级</span>') == 1
    assert html.count('<span class="tag good">正常</span>') == 2

    recovered_state = dict(clean_state, runtimeSafety=all_ok)
    assert probe.observe(connection, NOW + 60, Mock(side_effect=[recovered_state, clean_page])) == (
        2,
        True,
    )
    with connection:
        connection.execute("UPDATE rounds SET visible=1")
    cleared = dashboard.render(
        tmp_path / "ops.db", datetime.fromtimestamp(NOW + 60, dashboard.ZONE)
    ).decode()
    assert "运行正常" in cleared and "仍有影响" not in cleared
    assert "降级" not in cleared
    assert cleared.count('<span class="tag good">正常</span>') == 3


def test_runtime_safety_unknown_and_fail_closed_when_stale(connection, tmp_path):
    mixed = {"hostGuard": "unknown", "apiSqlite": "ok", "workerSqlite": "ok"}
    clean_state = dict(STATE, activeIssues=[], cursor=BASE + "0", runtimeSafety=mixed)
    clean_page = dict(PAGE, issues=[], nextCursor=BASE + "0")
    assert probe.observe(connection, NOW, Mock(side_effect=[clean_state, clean_page])) == (1, True)
    with connection:
        connection.execute("UPDATE rounds SET visible=1")
    html = dashboard.render(
        tmp_path / "ops.db", datetime.fromtimestamp(NOW, dashboard.ZONE)
    ).decode()
    assert "部分看不见" in html and "运行正常" not in html
    assert '<li><span class="tag unknown">未知</span><strong>Host 防护</strong></li>' in html
    assert '<li><span class="tag good">正常</span><strong>SQLite · API</strong></li>' in html
    assert '<li><span class="tag good">正常</span><strong>SQLite · Worker</strong></li>' in html

    ok_state = dict(
        clean_state,
        runtimeSafety={"hostGuard": "ok", "apiSqlite": "ok", "workerSqlite": "ok"},
    )
    assert probe.observe(connection, NOW + 60, Mock(side_effect=[ok_state, clean_page])) == (
        2,
        True,
    )
    with connection:
        connection.execute("UPDATE rounds SET visible=1")
    stale = dashboard.render(
        tmp_path / "ops.db", datetime.fromtimestamp(NOW + 460, dashboard.ZONE)
    ).decode()
    assert "看不见" in stale
    assert stale.count('<span class="tag unknown">未知</span>') == 3
    assert '<span class="tag good">正常</span>' not in stale


@pytest.mark.parametrize(
    "bad_safety",
    [
        None,
        {},
        {"hostGuard": "broken", "apiSqlite": "ok", "workerSqlite": "ok"},
        {"hostGuard": "ok", "apiSqlite": "ok"},
    ],
)
def test_bad_runtime_safety_cannot_overwrite_last_observation(connection, bad_safety):
    ok_state = dict(
        STATE,
        runtimeSafety={"hostGuard": "ok", "apiSqlite": "ok", "workerSqlite": "ok"},
    )
    assert probe.observe(connection, NOW, Mock(side_effect=[ok_state, PAGE])) == (1, True)
    bad_state = dict(STATE, runtimeSafety=bad_safety)
    assert probe.observe(connection, NOW + 60, Mock(side_effect=[bad_state, PAGE])) == (2, False)
    latest = store.latest(connection)
    assert latest["fault"] == "inconsistent"
    assert (latest["host_guard"], latest["api_sqlite"], latest["worker_sqlite"]) == (
        "ok",
        "ok",
        "ok",
    )


def test_dashboard_reads_issues_before_probe_creates_stale_prices(connection, tmp_path):
    probe.observe(connection, NOW, feed)
    with connection:
        connection.execute("UPDATE rounds SET visible=1")
        connection.execute("DROP TABLE stale_prices")
    html = dashboard.render(tmp_path / "ops.db", datetime.fromtimestamp(NOW, dashboard.ZONE))
    assert "披露文件缓存" in html.decode()
    assert not connection.execute("PRAGMA table_info(stale_prices)").fetchall()


def test_legacy_admin_db_upgrades_rounds_with_unknown_safety(tmp_path):
    db_path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(db_path)) as legacy:
        legacy.executescript("""
            CREATE TABLE rounds (
                id INTEGER PRIMARY KEY, observed INTEGER NOT NULL, evaluated INTEGER,
                cursor TEXT, fault TEXT, visible INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE issues (
                id TEXT PRIMARY KEY, code TEXT NOT NULL, subject TEXT NOT NULL,
                impact TEXT NOT NULL, started INTEGER NOT NULL, confirmed INTEGER NOT NULL,
                ended INTEGER, lost INTEGER
            );
            INSERT INTO rounds(observed, evaluated, cursor, fault, visible)
            VALUES (1800000000, 1800000000, 'v1.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.0', NULL, 1);
        """)
    with closing(store.writer(db_path)) as upgraded:
        row = store.latest(upgraded)
        assert (row["host_guard"], row["api_sqlite"], row["worker_sqlite"]) == (
            "unknown",
            "unknown",
            "unknown",
        )
    html = dashboard.render(db_path, datetime.fromtimestamp(NOW, dashboard.ZONE)).decode()
    assert html.count('<span class="tag unknown">未知</span>') == 3


def test_round_timeout_renders_label_in_history_without_store_outage(connection, tmp_path):
    timeout_issue = {
        "eventId": "evt_" + "2" * 24,
        "issueCode": "diagnostics_round_timeout",
        "subject": "round:readback",
        "impact": "degraded",
        "status": "resolved",
        "firstSeenAt": AT,
        "lastConfirmedAt": AT,
        "resolvedAt": AT,
    }
    ok_safety = {"hostGuard": "ok", "apiSqlite": "ok", "workerSqlite": "ok"}
    state = dict(STATE, activeIssues=[], cursor=BASE + "1", runtimeSafety=ok_safety)
    page = dict(PAGE, issues=[timeout_issue], nextCursor=BASE + "1")
    assert probe.observe(connection, NOW, Mock(side_effect=[state, page])) == (1, True)
    with connection:
        connection.execute("UPDATE rounds SET visible=1")
    html = dashboard.render(
        tmp_path / "ops.db", datetime.fromtimestamp(NOW, dashboard.ZONE)
    ).decode()
    assert "运行正常" in html
    assert "诊断轮次超时" in html
    assert "round:readback" in html
    assert "诊断记录无法读取" not in html


def test_priority_is_owner_impact_not_recency_and_history_is_grouped(connection, tmp_path):
    path = tmp_path / "ops.db"
    with connection:
        connection.execute(
            "INSERT INTO rounds(id,observed,evaluated,visible,host_guard,api_sqlite,worker_sqlite) "
            "VALUES (1,?,?,1,'ok','ok','ok')",
            (NOW, NOW),
        )
        for subject in ("research_market", "research_technical", "alert_quotes_watchlist"):
            connection.execute(
                "INSERT INTO issues VALUES (?,'data_source_partial',?,'degraded',?,?,NULL,NULL)",
                (subject, f"source:{subject}", NOW - 3600, NOW),
            )
        connection.executemany(
            "INSERT INTO issues VALUES (?,'worker_stalled','worker:main','outage',?,?,?,NULL)",
            (
                (f"done-{i}", NOW - 1800 - i * 180, NOW - 1750 - i * 180, NOW - 1700 - i * 180)
                for i in range(5)
            ),
        )
    html = dashboard.render(path, datetime.fromtimestamp(NOW, dashboard.ZONE)).decode()
    assert "<h1>自选股提醒可能延迟或漏发</h1>" in html
    assert html.index("在券商端核对现价") < html.index("自选股报价") < html.index("研究页行情")
    assert "技术指标" in html and "数据缺了一部分" not in html
    assert html.count("部分受影响") == 1 and "5 次 · 最近" in html
    assert all(html.count(f"done-{i}") == 1 for i in range(5))
    assert "反复出现" in html
    stale = dashboard.render(path, datetime.fromtimestamp(NOW + 361, dashboard.ZONE)).decode()
    assert "上次检查时未恢复" in stale and "上次有效检查" in stale
    assert "在券商端核对现价" not in stale and "可能延迟或漏发" not in stale
    assert "运行正常" not in stale


def test_unfamiliar_event_stays_in_escaped_details(connection, tmp_path):
    with connection:
        connection.execute(
            "INSERT INTO rounds(id,observed,evaluated,visible,host_guard,api_sqlite,worker_sqlite) "
            "VALUES (1,?,?,1,'ok','ok','ok')",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO issues VALUES ('event','new','<img src=x>','minor',?,?,NULL,NULL)",
            (NOW - 50, NOW),
        )
    html = dashboard.render(
        tmp_path / "ops.db", datetime.fromtimestamp(NOW, dashboard.ZONE)
    ).decode()
    assert "未知问题" in html and "&lt;img src=x&gt;" in html and "<img" not in html


def test_settings_changes_paginate_replay_and_stay_out_of_incidents(connection, tmp_path):
    now = datetime.fromtimestamp(NOW, UTC)
    path = tmp_path / "ops.db"
    state = dict(STATE, activeIssues=[], cursor=BASE + "4")
    event = {"code": "model_route_changed", "at": AT}
    first = dict(PAGE, issues=[], settingsChanges=[event], hasMore=True, nextCursor=BASE + "c.1")
    second = dict(
        PAGE,
        issues=[],
        nextCursor=state["cursor"],
        settingsChanges=[
            dict(event, at=now.replace(microsecond=1).isoformat()),
            dict(event, code="device_enrolled"),
            dict(event, code="synthetic-secret"),
        ],
    )
    for _ in range(2):
        assert probe.observe(connection, NOW, Mock(side_effect=[state, first, second]))[1]
    with connection:
        connection.execute("UPDATE rounds SET visible=1")
    page = dashboard.render(path, now).decode()
    assert page.count("模型路由已变更") == 2 and page.count("设备会话已登记") == 1
    assert "synthetic-secret" not in page
    assert connection.execute("SELECT count(*) FROM settings_changes").fetchone()[0] == 3
    assert connection.execute("SELECT count(*) FROM issues").fetchone()[0] == 0
    report = weekly.summary(connection, NOW, NOW + 1)
    assert report.counts == ""
    for body in weekly.bodies("week", report, "https://example.org/"):
        assert "模型路由已变更" in body and "2 次" in body and "设备会话已登记" in body
        assert "synthetic-secret" not in body
    assert weekly.settings_summary(connection, NOW - 1, NOW) == [("未知", "")]
    store.record(connection, NOW + 1, fault="network")
    assert dashboard.render(path, now).decode().count("模型路由已变更") == 2
    store.record(connection, NOW + 31 * store.DAY)
    assert not connection.execute("SELECT 1 FROM settings_changes").fetchone()


def test_missing_settings_changes_is_unknown(connection, tmp_path):
    now = datetime.fromtimestamp(NOW, UTC)
    assert probe.observe(connection, NOW, feed)[1]
    html = dashboard.render(tmp_path / "ops.db", now).decode()
    assert "未知" in html.split("敏感设置变更")[1].split("</section>")[0]
    assert weekly.settings_summary(connection, NOW, NOW + 1) == [("未知", "")]
    assert probe.observe(
        connection, NOW, Mock(side_effect=[STATE, dict(PAGE, settingsChanges=[])])
    )[1]
    assert "暂无变更" in dashboard.render(tmp_path / "ops.db", now).decode()


@pytest.mark.parametrize(
    "extra",
    [
        {"stalePriceCount": 2},
        {"stalePriceCount": None},
        {},
        {"issueCode": "data_source_stale", "impact": "outage", "stalePriceCount": 2},
    ],
)
def test_performance_price_guidance(connection, tmp_path, extra):
    issue = dict(ISSUE, issueCode="data_source_partial", subject="source:performance") | extra
    fetch = Mock(side_effect=[dict(STATE, activeIssues=[issue]), dict(PAGE, issues=[issue])])
    assert probe.observe(connection, NOW, fetch) == (1, True)
    with connection:
        connection.execute("UPDATE rounds SET visible=1")
    html = dashboard.render(
        tmp_path / "ops.db", datetime.fromtimestamp(NOW, dashboard.ZONE)
    ).decode()
    report = weekly.summary(connection, NOW, NOW + 1)
    for body in (html, *weekly.bodies("week", report, "https://example.org/")):
        if issue["issueCode"] == "data_source_stale":
            assert "收益数据更新滞后" in body and "持仓价格超过" not in body
        elif extra.get("stalePriceCount"):
            assert "持仓价格超过 7 天没更新（2 只）" in body
            assert "等重算结束" not in body
        else:
            assert "收益数据未完全核实" in body
            assert "持仓价格超过" not in body
