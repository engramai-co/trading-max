"""Contract fixture tests for MON-1 Hub diagnostics and read-only admin API."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from trading_max.diagnostics import (
    RESOLVED_ISSUE_RETENTION_DAYS,
    BackupPolicy,
    DiagnosticsStore,
    decode_cursor,
    diagnostics_db_path,
    encode_cursor,
)
from trading_max.diagnostics.contracts import InstallationSize, RuleEvaluationResult
from trading_max.domain.freshness import (
    DataFreshnessReport,
    ExchangeSessionWindow,
    SourceFreshnessSpec,
    SourceLineObservation,
    StaticSessionCalendarProvider,
    build_freshness_report,
    classify_market_clock,
    evaluate_source_freshness,
)
from trading_max_api.app import create_app
from trading_max_api.config import Settings
from trading_max_api.credentials import InMemoryCredentialStore

_SYNTHETIC_PRODUCT_BEARER = "synthetic-product-token"


def _make_app(
    data_root: Path,
    *,
    api_token: str | None = _SYNTHETIC_PRODUCT_BEARER,
    diagnostics_enabled: bool = False,
) -> Any:
    return create_app(
        Settings(
            data_root=data_root,
            api_token=api_token,
            diagnostics_enabled=diagnostics_enabled,
        ),
        credential_store=InMemoryCredentialStore(),
    )


def _issue_admin_headers(app: Any, *, label: str = "ovh-probe") -> tuple[str, dict[str, str]]:
    issued = app.state.diagnostics_store.issue_credential(label=label)
    return issued.credential_id, {"Authorization": f"Bearer {issued.token}"}


def _freshness_report_with(
    sources: list[Any],
    *,
    now: datetime,
) -> DataFreshnessReport:
    return build_freshness_report(sources, now=now)


def _insert_conversation(
    trading_db_path: Path,
    *,
    conversation_id: str,
    entries: list[dict[str, Any]],
    updated_at: datetime,
) -> None:
    head_id = entries[-1]["id"]
    record = {
        "conversation_id": conversation_id,
        "head_id": head_id,
        "usage": {},
        "deferred_tool_requests": None,
        "scope": "workspace",
        "forked_from": None,
        "forked_at": None,
        "branches": [],
        "revision": f"rev-{head_id}",
        "updated_at": updated_at.isoformat(),
        "format_version": 1,
    }
    with sqlite3.connect(trading_db_path) as conn:
        for index, entry in enumerate(entries):
            parent_id = entries[index - 1]["id"] if index > 0 else None
            payload = {**entry, "parent_id": parent_id, "kind": "message"}
            conn.execute(
                "INSERT OR REPLACE INTO assistant_conversation_entries "
                "(entry_id, parent_id, entry_json, created_at) VALUES (?, ?, ?, ?)",
                (entry["id"], parent_id, json.dumps(payload), updated_at.isoformat()),
            )
        conn.execute(
            "INSERT OR REPLACE INTO assistant_conversations "
            "(conversation_id, scope, head_id, branches_json, revision, title, "
            "updated_at, record_json) VALUES (?, 'workspace', ?, '[]', ?, 'Private title', ?, ?)",
            (
                conversation_id,
                head_id,
                record["revision"],
                updated_at.isoformat(),
                json.dumps(record),
            ),
        )


def test_empty_db_contract_and_health_untouched(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    now = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    app.state.diagnostics.evaluate_once(now=now)

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        state_resp = client.get("/admin/v1/state", headers=headers)
        assert state_resp.status_code == 200
        assert state_resp.headers["cache-control"] == "private, no-store"
        state = state_resp.json()
        assert state["schemaVersion"] == 1
        assert state["evaluationStatus"] == "ok"
        assert state["backupConfigured"] is False
        assert state["recoveryPointAgeSeconds"] is None
        assert state["retentionDays"] == RESOLVED_ISSUE_RETENTION_DAYS
        assert state["activeIssues"] == []
        assert state["evaluatedAt"] is not None
        assert set(state["dataVolume"]) == {"availableBytes", "capacityBytes"}
        assert state["installationSize"] is None
        app.state.diagnostics.installation.latest = InstallationSize(
            measured_at=now,
            data_bytes=101,
            research_bytes=12,
            deployment_bytes=3,
            backup_bytes=0,
            log_bytes=4,
        )
        storage = client.get("/admin/v1/state", headers=headers).json()["installationSize"]
        assert storage == {
            "measuredAt": "2026-12-08T09:00:00Z",
            "dataBytes": 101,
            "researchBytes": 12,
            "deploymentBytes": 3,
            "backupBytes": 0,
            "logBytes": 4,
        }

        issues_resp = client.get("/admin/v1/issues", headers=headers)
        assert issues_resp.status_code == 200
        issues_payload = issues_resp.json()
        assert issues_payload["issues"] == []
        assert issues_payload["settingsChanges"] == []
        assert issues_payload["hasMore"] is False

        recorder = app.state.diagnostics._start_recorder_thread
        if recorder is not None:
            recorder.join(timeout=5.0)
            assert not recorder.is_alive()

        with sqlite3.connect(diagnostics_db_path(tmp_path)) as observer:
            before_version = observer.execute("PRAGMA data_version").fetchone()[0]
            assert client.get("/admin/v1/state", headers=headers).status_code == 200
            assert client.get("/admin/v1/issues", headers=headers).status_code == 200
            after_version = observer.execute("PRAGMA data_version").fetchone()[0]
            assert after_version == before_version

        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        assert "queue" in health_resp.json()
        assert "sqlite" in health_resp.json()

    assert diagnostics_db_path(tmp_path).is_file()


def test_partial_update_market_closed_and_paused_sources(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    now = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)

    calendar = StaticSessionCalendarProvider(
        {
            "XNYS": [
                ExchangeSessionWindow(
                    calendar="XNYS",
                    session_date="2026-12-07",
                    open_at=datetime(2026, 12, 7, 14, 30, tzinfo=UTC),
                    close_at=datetime(2026, 12, 7, 21, 0, tzinfo=UTC),
                )
            ]
        },
        timezones={"XNYS": "America/New_York"},
    )
    closed_clock = classify_market_clock("XNYS", now, calendar)
    assert closed_clock.is_open is False

    partial_source = evaluate_source_freshness(
        SourceFreshnessSpec(
            source_id="broker_live",
            channel="broker",
            tier="core",
            enabled=True,
            expected_interval_seconds=600,
        ),
        [
            SourceLineObservation(
                key="invest",
                last_success_at=now - timedelta(minutes=2),
                ever_succeeded=True,
                availability="available",
            ),
            SourceLineObservation(
                key="isa",
                last_success_at=now - timedelta(minutes=30),
                ever_succeeded=True,
                availability="error",
                error_reason="fetch_error",
            ),
        ],
        now,
    )
    closed_source = evaluate_source_freshness(
        SourceFreshnessSpec(
            source_id="sector_boards",
            channel="sectors",
            tier="optional",
            enabled=True,
            schedule_kind="exchange_session",
            expected_interval_seconds=600,
            calendar="XNYS",
            market_hours_only=True,
        ),
        [
            SourceLineObservation(
                key="US",
                public=True,
                last_success_at=now - timedelta(days=1),
                ever_succeeded=True,
                market_clock=closed_clock,
            )
        ],
        now,
    )
    paused_source = evaluate_source_freshness(
        SourceFreshnessSpec(
            source_id="research_market",
            channel="research",
            tier="core",
            enabled=False,
            expected_interval_seconds=3600,
        ),
        [],
        now,
    )
    assert partial_source.status == "partial"
    assert closed_source.status == "closed"
    assert paused_source.status == "disabled"

    app.state.diagnostics.freshness_evaluator = lambda instant: _freshness_report_with(
        [partial_source, closed_source, paused_source],
        now=instant,
    )
    app.state.diagnostics.evaluate_once(now=now)

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        state = client.get("/admin/v1/state", headers=headers).json()
        assert len(state["activeIssues"]) == 1
        issue = state["activeIssues"][0]
        assert issue["issueCode"] == "data_source_partial"
        assert issue["subject"] == "source:broker_live"
        assert issue["impact"] == "degraded"
        assert issue["status"] == "active"
        raw = json.dumps(state)
        assert "invest" not in raw
        assert "isa" not in raw

        paused_broker = evaluate_source_freshness(
            SourceFreshnessSpec(
                source_id="broker_live",
                channel="broker",
                tier="core",
                enabled=False,
                expected_interval_seconds=600,
            ),
            [],
            now + timedelta(minutes=1),
        )
        app.state.diagnostics.freshness_evaluator = lambda instant: _freshness_report_with(
            [paused_broker, closed_source, paused_source],
            now=instant,
        )
        app.state.diagnostics.evaluate_once(now=now + timedelta(minutes=1))
        after_pause = client.get("/admin/v1/state", headers=headers).json()
        assert after_pause["activeIssues"] == []


def test_recovery_age_uses_only_verified_capture_times(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    start = datetime(2026, 12, 1, 23, 55, tzinfo=UTC)
    monitor = app.state.diagnostics
    with TestClient(app, base_url="http://127.0.0.1:8421") as client:

        def age(minutes, **policy):
            monitor.backup_policy_provider = lambda: BackupPolicy(**policy)
            monitor.evaluate_once(now=start + timedelta(minutes=minutes))
            return client.get("/admin/v1/state", headers=headers).json()["recoveryPointAgeSeconds"]

        success = start + timedelta(minutes=5)
        assert age(5, configured=True, last_success_at=success) is None
        assert age(6, configured=True, last_success_at=success, verified_capture_at=start) == 360
        assert age(7, configured=True, last_success_at=success) == 420
        assert age(8, configured=True, last_success_at=start, verified_capture_at=success) == 480
        future = start + timedelta(minutes=10)
        assert age(9, configured=True, last_success_at=future, verified_capture_at=success) == 540
        assert age(10, configured=True, last_success_at=future, verified_capture_at=success) == 300
        assert age(11, configured=False) is None
        assert age(12, configured=True) is None


def test_midnight_crossing_restart_dedup_and_19_day_overdue_backup(tmp_path: Path) -> None:
    day0 = datetime(2026, 12, 1, 23, 55, tzinfo=UTC)
    policy_state: dict[str, BackupPolicy] = {
        "policy": BackupPolicy(
            configured=True,
            expected_interval_seconds=86400,
            grace_seconds=0,
            last_success_at=day0 - timedelta(days=1, minutes=1),
        )
    }

    app1 = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app1)
    app1.state.diagnostics.backup_policy_provider = lambda: policy_state["policy"]
    app1.state.diagnostics.evaluate_once(now=day0)

    with TestClient(app1, base_url="http://127.0.0.1:8421") as client1:
        initial = client1.get("/admin/v1/state", headers=headers).json()
        assert initial["backupConfigured"] is True
        assert len(initial["activeIssues"]) == 1
        backup_issue = initial["activeIssues"][0]
        assert backup_issue["issueCode"] == "backup_overdue"
        assert backup_issue["subject"] == "backup:state"
        assert backup_issue["impact"] == "outage"
        original_event_id = backup_issue["eventId"]
        original_first_seen = backup_issue["firstSeenAt"]

        after_midnight = datetime(2026, 12, 2, 0, 5, tzinfo=UTC)
        app1.state.diagnostics.evaluate_once(now=after_midnight)
        crossed = client1.get("/admin/v1/state", headers=headers).json()
        assert len(crossed["activeIssues"]) == 1
        assert crossed["activeIssues"][0]["eventId"] == original_event_id
        assert crossed["activeIssues"][0]["firstSeenAt"] == original_first_seen

    app2 = _make_app(tmp_path)
    app2.state.diagnostics.backup_policy_provider = lambda: policy_state["policy"]
    stale_source = evaluate_source_freshness(
        SourceFreshnessSpec(
            source_id="research_market",
            channel="research",
            tier="core",
            enabled=True,
            expected_interval_seconds=3600,
        ),
        [
            SourceLineObservation(
                key="AAPL",
                last_success_at=day0 - timedelta(hours=5),
                ever_succeeded=True,
            )
        ],
        day0 + timedelta(days=19),
    )
    day19 = day0 + timedelta(days=19)
    app2.state.diagnostics.freshness_evaluator = lambda instant: _freshness_report_with(
        [stale_source],
        now=instant,
    )
    app2.state.diagnostics.evaluate_once(now=day19)

    with TestClient(app2, base_url="http://127.0.0.1:8421") as client2:
        state19 = client2.get("/admin/v1/state", headers=headers).json()
        assert [item["issueCode"] for item in state19["activeIssues"]] == [
            "backup_overdue",
            "data_source_stale",
        ]
        pinned = state19["activeIssues"][0]
        assert pinned["eventId"] == original_event_id
        assert pinned["firstSeenAt"] == original_first_seen
        assert pinned["resolvedAt"] is None
        assert "AAPL" not in json.dumps(state19)

        all_issues = client2.get("/admin/v1/issues", headers=headers).json()["issues"]
        backup_records = [item for item in all_issues if item["issueCode"] == "backup_overdue"]
        assert len(backup_records) == 1

        day20 = day0 + timedelta(days=20)
        policy_state["policy"] = BackupPolicy(
            configured=True,
            expected_interval_seconds=86400,
            grace_seconds=0,
            last_success_at=day20,
        )
        app2.state.diagnostics.evaluate_once(now=day20)
        resolved_state = client2.get("/admin/v1/state", headers=headers).json()
        assert all(item["issueCode"] != "backup_overdue" for item in resolved_state["activeIssues"])

        day22 = day0 + timedelta(days=22)
        app2.state.diagnostics.evaluate_once(now=day22)
        recurred_state = client2.get("/admin/v1/state", headers=headers).json()
        new_backup = recurred_state["activeIssues"][0]
        assert new_backup["issueCode"] == "backup_overdue"
        assert new_backup["eventId"] != original_event_id

        history = client2.get("/admin/v1/issues", headers=headers).json()["issues"]
        backup_history = [item for item in history if item["issueCode"] == "backup_overdue"]
        assert len(backup_history) == 2
        assert backup_history[0]["eventId"] == original_event_id
        assert backup_history[0]["status"] == "resolved"
        assert backup_history[1]["eventId"] == new_backup["eventId"]
        assert backup_history[1]["status"] == "active"


def test_cursor_pagination_incremental_catchup_and_invalidation(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)

    from types import SimpleNamespace

    free_state: dict[str, int] = {"bytes": 800_000_000}
    app.state.diagnostics.statvfs = lambda _path: SimpleNamespace(
        f_frsize=1000,
        f_blocks=100_000_000,
        f_bavail=free_state["bytes"] // 1000,
    )
    app.state.diagnostics.backup_policy_provider = lambda: BackupPolicy(
        configured=True,
        expected_interval_seconds=86400,
        last_success_at=t0 - timedelta(days=2),
    )
    app.state.diagnostics.evaluate_once(now=t0)

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        page1 = client.get("/admin/v1/issues?limit=1", headers=headers)
        assert page1.status_code == 200
        body1 = page1.json()
        assert len(body1["issues"]) == 1
        assert body1["hasMore"] is True

        page2 = client.get(
            f"/admin/v1/issues?cursor={body1['nextCursor']}&limit=1", headers=headers
        )
        assert page2.status_code == 200
        body2 = page2.json()
        assert len(body2["issues"]) == 1
        assert body2["hasMore"] is False
        assert body2["issues"][0]["eventId"] != body1["issues"][0]["eventId"]

        steady = client.get(
            f"/admin/v1/issues?cursor={body2['nextCursor']}", headers=headers
        ).json()
        assert steady["issues"] == []
        assert steady["nextCursor"] == body2["nextCursor"]

        cursor_before_resolve = body2["nextCursor"]
        free_state["bytes"] = 400_000_000
        app.state.diagnostics.evaluate_once(now=t0 + timedelta(minutes=1))
        escalated = client.get(
            f"/admin/v1/issues?cursor={cursor_before_resolve}",
            headers=headers,
        ).json()
        assert len(escalated["issues"]) == 1
        assert escalated["issues"][0]["issueCode"] == "disk_space_low"
        assert escalated["issues"][0]["impact"] == "outage"

        t_resolve = t0 + timedelta(minutes=2)
        free_state["bytes"] = 10_000_000_000
        app.state.diagnostics.evaluate_once(now=t_resolve)
        resolved = client.get(
            f"/admin/v1/issues?cursor={escalated['nextCursor']}",
            headers=headers,
        ).json()
        assert len(resolved["issues"]) == 1
        assert resolved["issues"][0]["status"] == "resolved"

        bad_cursor = client.get("/admin/v1/issues?cursor=not-a-valid-cursor", headers=headers)
        assert bad_cursor.status_code == 400
        assert bad_cursor.json() == {"detail": {"code": "invalid_cursor", "resyncRequired": True}}

        epoch, seq = decode_cursor(resolved["nextCursor"])
        wrong_epoch = client.get(
            f"/admin/v1/issues?cursor={encode_cursor('f' * 32, seq)}",
            headers=headers,
        )
        assert wrong_epoch.status_code == 410
        assert wrong_epoch.json() == {"detail": {"code": "cursor_expired", "resyncRequired": True}}

        future_seq = client.get(
            f"/admin/v1/issues?cursor={encode_cursor(epoch, seq + 50)}",
            headers=headers,
        )
        assert future_seq.status_code == 410
        assert future_seq.json() == {"detail": {"code": "cursor_expired", "resyncRequired": True}}

        t_after_90d = t_resolve + timedelta(days=RESOLVED_ISSUE_RETENTION_DAYS + 1)
        app.state.diagnostics.evaluate_once(now=t_after_90d)
        pruned_cursor = client.get(
            f"/admin/v1/issues?cursor={cursor_before_resolve}",
            headers=headers,
        )
        assert pruned_cursor.status_code == 410
        assert pruned_cursor.json() == {
            "detail": {"code": "cursor_expired", "resyncRequired": True}
        }

        resync_state = client.get("/admin/v1/state", headers=headers)
        assert resync_state.status_code == 200
        resync_cursor = resync_state.json()["cursor"]
        resync_poll = client.get(f"/admin/v1/issues?cursor={resync_cursor}", headers=headers)
        assert resync_poll.status_code == 200
        assert resync_poll.json()["issues"] == []


def test_admin_auth_rejects_missing_product_wrong_revoked_browser_and_writes(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path, api_token="synthetic-product-token")
    credential_id, valid_headers = _issue_admin_headers(app)
    valid_token = valid_headers["Authorization"].removeprefix("Bearer ")
    app.state.diagnostics.evaluate_once(now=datetime(2026, 12, 8, 12, 0, tzinfo=UTC))

    app_no_api_token = _make_app(tmp_path / "dev", api_token=None)
    with TestClient(app_no_api_token, base_url="http://127.0.0.1:8421") as dev_client:
        missing_dev = dev_client.get("/admin/v1/state")
        assert missing_dev.status_code == 401
        assert missing_dev.json()["detail"]["code"] == "admin_auth_required"

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        for endpoint in ("/admin/v1/state", "/admin/v1/issues"):
            assert client.get(endpoint).status_code == 401
            assert client.get(endpoint).json()["detail"]["code"] == "admin_auth_required"

            product_resp = client.get(
                endpoint,
                headers={"Authorization": "Bearer synthetic-product-token"},
            )
            assert product_resp.status_code == 401
            assert product_resp.json()["detail"]["code"] == "admin_credential_invalid"

            wrong_resp = client.get(
                endpoint,
                headers={"Authorization": "Bearer synthetic-wrong-token"},
            )
            assert wrong_resp.status_code == 401
            assert wrong_resp.json()["detail"]["code"] == "admin_credential_invalid"

            for browser_headers in (
                {**valid_headers, "Cookie": "session=synthetic-cookie"},
                {**valid_headers, "Origin": "http://127.0.0.1:3413"},
                {**valid_headers, "Sec-Fetch-Site": "same-origin"},
                {**valid_headers, "Sec-Fetch-Mode": "cors"},
            ):
                blocked = client.get(endpoint, headers=browser_headers)
                assert blocked.status_code == 403
                assert blocked.json()["detail"]["code"] == "admin_browser_access_forbidden"
                assert "access-control-allow-origin" not in blocked.headers

            for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
                mutating = client.request(method, endpoint, headers=valid_headers)
                assert mutating.status_code == 405
                assert mutating.json()["detail"]["code"] == "admin_method_not_allowed"

        assert client.get("/admin/v1/state", headers=valid_headers).status_code == 200

        other_store = DiagnosticsStore(tmp_path / "other-hub")
        other_cred = other_store.issue_credential()
        other_store.close()
        other_hub_resp = client.get(
            "/admin/v1/state",
            headers={"Authorization": f"Bearer {other_cred.token}"},
        )
        assert other_hub_resp.status_code == 401
        assert other_hub_resp.json()["detail"]["code"] == "admin_credential_invalid"

        assert app.state.diagnostics_store.revoke_credential(credential_id) == "revoked"
        revoked_resp = client.get("/admin/v1/state", headers=valid_headers)
        assert revoked_resp.status_code == 401
        assert revoked_resp.json()["detail"]["code"] == "admin_credential_revoked"

        wrong_secret_for_revoked_id = f"{valid_token.split('.', 1)[0]}.{'z' * 40}"
        oracle_resp = client.get(
            "/admin/v1/state",
            headers={"Authorization": f"Bearer {wrong_secret_for_revoked_id}"},
        )
        assert oracle_resp.status_code == 401
        assert oracle_resp.json()["detail"]["code"] == "admin_credential_invalid"


def test_account_refresh_worker_stall_assistant_restart_loop_and_rule_isolation(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    now = datetime(2026, 12, 8, 14, 0, tzinfo=UTC)

    queue = app.state.jobs.queue
    queue.register_worker(
        "synthetic-worker-main",
        worker_version="durable-worker-v1",
        lease_seconds=300,
        lane="main",
        pid=4321,
        host="private-host-name",
    )
    queue.heartbeat_worker("synthetic-worker-main", status="running", current_job_id="secret-job-1")
    queue.enqueue("accounts", job_id="secret-job-failed")
    assert queue.claim("synthetic-worker-main", lease_seconds=300) is not None
    queue.fail(
        "secret-job-failed",
        "synthetic-worker-main",
        error_code="broker.http_500",
        error_message="Secret account Invest £99,999.00 failed",
    )

    queue.enqueue(
        "research",
        job_id="secret-job-stalled",
        stages=[("broker.sync", "1", "Broker Sync")],
    )
    assert queue.claim("synthetic-worker-main", lease_seconds=300) is not None
    with queue.database.transaction(immediate=True) as conn:
        stale_start = (now - timedelta(minutes=8)).isoformat()
        fresh_lease = (now + timedelta(minutes=4)).isoformat()
        conn.execute(
            "UPDATE jobs SET started_at = ?, lease_expires_at = ? WHERE job_id = ?",
            (stale_start, fresh_lease, "secret-job-stalled"),
        )
        conn.execute(
            "UPDATE job_stages SET status = 'running', started_at = ? WHERE job_id = ?",
            (stale_start, "secret-job-stalled"),
        )
        conn.execute(
            "UPDATE worker_heartbeats SET last_seen_at = ? WHERE worker_id = ?",
            (now.isoformat(), "synthetic-worker-main"),
        )

    _insert_conversation(
        tmp_path / "trading_max.db",
        conversation_id="conv-private-999",
        entries=[
            {
                "id": "m1",
                "message": {
                    "kind": "request",
                    "run_id": "run-rec-1",
                    "timestamp": (now - timedelta(minutes=5)).isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "How much is in my ISA?"}],
                },
            },
            {
                "id": "m2",
                "message": {
                    "kind": "request",
                    "run_id": "run-rec-1",
                    "timestamp": (now - timedelta(minutes=4, seconds=58)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-return",
                            "tool_name": "portfolio_overview",
                            "outcome": "retried",
                            "timestamp": (now - timedelta(minutes=4, seconds=58)).isoformat(),
                        }
                    ],
                },
            },
            {
                "id": "m3",
                "message": {
                    "kind": "request",
                    "run_id": "run-rec-1",
                    "timestamp": (now - timedelta(minutes=4, seconds=55)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-return",
                            "tool_name": "portfolio_overview",
                            "outcome": "success",
                            "timestamp": (now - timedelta(minutes=4, seconds=55)).isoformat(),
                        }
                    ],
                },
            },
            {
                "id": "m4",
                "message": {
                    "kind": "response",
                    "run_id": "run-rec-1",
                    "timestamp": (now - timedelta(minutes=4, seconds=52)).isoformat(),
                    "state": "complete",
                    "finish_reason": "stop",
                    "parts": [{"part_kind": "text", "content": "Private balance answer"}],
                },
            },
            {
                "id": "m5",
                "message": {
                    "kind": "request",
                    "run_id": "run-fail-2",
                    "timestamp": (now - timedelta(minutes=1)).isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "Second question"}],
                },
            },
            {
                "id": "m6",
                "message": {
                    "kind": "response",
                    "run_id": "run-fail-2",
                    "timestamp": (now - timedelta(seconds=55)).isoformat(),
                    "state": "incomplete",
                    "finish_reason": "error",
                    "parts": [],
                },
            },
        ],
        updated_at=now - timedelta(seconds=55),
    )

    for offset_minutes, pid in ((7, 9001), (4, 9002), (1, 9003)):
        app.state.diagnostics_store.record_service_start(
            "api",
            started_at=now - timedelta(minutes=offset_minutes),
            pid=pid,
        )

    app.state.diagnostics.evaluate_once(now=now)

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        state_resp = client.get("/admin/v1/state", headers=headers)
        assert state_resp.status_code == 200
        state = state_resp.json()
        active_pairs = {(item["issueCode"], item["subject"]) for item in state["activeIssues"]}
        assert active_pairs == {
            ("account_refresh_failed", "refresh:accounts"),
            ("worker_stalled", "worker:main"),
            ("service_restart_loop", "service:api"),
        }

        issues_resp = client.get("/admin/v1/issues", headers=headers)
        assert issues_resp.status_code == 200
        issues = issues_resp.json()["issues"]
        recovered = [item for item in issues if item["issueCode"] == "assistant_turn_recovered"]
        assert len(recovered) == 1
        assert recovered[0]["status"] == "resolved"
        assert recovered[0]["impact"] == "minor"
        failed_turns = [item for item in issues if item["issueCode"] == "assistant_turn_failed"]
        assert len(failed_turns) == 1
        assert failed_turns[0]["status"] == "resolved"
        assert failed_turns[0]["impact"] == "outage"
        assert failed_turns[0]["firstSeenAt"] == failed_turns[0]["resolvedAt"]

        combined_wire = json.dumps({"state": state, "issues": issues})
        for forbidden in (
            "secret-job-failed",
            "secret-job-stalled",
            "synthetic-worker-main",
            "private-host-name",
            "Invest",
            "99,999",
            "conv-private-999",
            "How much is in my ISA",
            "Private balance answer",
            "broker.http_500",
        ):
            assert forbidden not in combined_wire

        for pid in (4321, 9001, 9002, 9003):
            assert re.search(rf"\b{pid}\b", combined_wire) is None

        def broken_rule(_instant: datetime) -> Any:
            raise RuntimeError("synthetic private stack trace secret")

        app.state.diagnostics.rule_overrides["account_refresh"] = broken_rule
        app.state.diagnostics.evaluate_once(now=now + timedelta(minutes=1))

        degraded_state = client.get("/admin/v1/state", headers=headers).json()
        assert degraded_state["evaluationStatus"] == "degraded"
        degraded_pairs = {
            (item["issueCode"], item["subject"]) for item in degraded_state["activeIssues"]
        }
        assert ("diagnostics_rule_failed", "rule:account_refresh") in degraded_pairs
        assert ("account_refresh_failed", "refresh:accounts") in degraded_pairs
        assert "synthetic private stack trace secret" not in json.dumps(degraded_state)
        assert client.get("/health").status_code == 200

        app.state.diagnostics.rule_overrides.pop("account_refresh")
        app.state.diagnostics.evaluate_once(now=now + timedelta(minutes=2))
        healed_state = client.get("/admin/v1/state", headers=headers).json()
        assert healed_state["evaluationStatus"] == "ok"
        assert all(
            item["issueCode"] != "diagnostics_rule_failed" for item in healed_state["activeIssues"]
        )


def test_background_monitor_runs_in_lifespan_and_assistant_partial_recovers(
    tmp_path: Path,
) -> None:
    import time

    app = _make_app(tmp_path, diagnostics_enabled=True)
    _, headers = _issue_admin_headers(app)
    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        deadline = time.monotonic() + 5.0
        state = client.get("/admin/v1/state", headers=headers).json()
        while state["evaluatedAt"] is None and time.monotonic() < deadline:
            time.sleep(0.05)
            state = client.get("/admin/v1/state", headers=headers).json()
        assert state["evaluatedAt"] is not None
        assert state["evaluationStatus"] == "ok"
        assert state["backupConfigured"] is False

        t0 = datetime.fromisoformat(state["evaluatedAt"]) + timedelta(seconds=1)
        _insert_conversation(
            tmp_path / "trading_max.db",
            conversation_id="conv-partial-1",
            entries=[
                {
                    "id": "pt1",
                    "message": {
                        "kind": "request",
                        "run_id": "run-partial-1",
                        "timestamp": t0.isoformat(),
                        "state": "complete",
                        "parts": [{"part_kind": "user-prompt", "content": "Check valuation"}],
                    },
                },
                {
                    "id": "pt2",
                    "message": {
                        "kind": "request",
                        "run_id": "run-partial-1",
                        "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                        "state": "complete",
                        "parts": [
                            {
                                "part_kind": "tool-return",
                                "tool_name": "valuation_evidence",
                                "outcome": "failed",
                                "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                            },
                            {
                                "part_kind": "tool-return",
                                "tool_name": "holdings",
                                "outcome": "success",
                                "timestamp": (t0 + timedelta(seconds=3)).isoformat(),
                            },
                        ],
                    },
                },
                {
                    "id": "pt3",
                    "message": {
                        "kind": "response",
                        "run_id": "run-partial-1",
                        "timestamp": (t0 + timedelta(seconds=5)).isoformat(),
                        "state": "complete",
                        "finish_reason": "stop",
                        "parts": [{"part_kind": "text", "content": "Partial answer"}],
                    },
                },
            ],
            updated_at=t0 + timedelta(seconds=5),
        )
        app.state.diagnostics.evaluate_once(now=t0 + timedelta(seconds=10))
        partial_state = client.get("/admin/v1/state", headers=headers).json()
        assert partial_state["activeIssues"] == []
        partial_issues = [
            item
            for item in client.get("/admin/v1/issues", headers=headers).json()["issues"]
            if item["issueCode"] == "assistant_tool_partial_failure"
        ]
        assert len(partial_issues) == 1
        assert partial_issues[0]["status"] == "resolved"
        assert partial_issues[0]["impact"] == "degraded"
        assert partial_issues[0]["firstSeenAt"] == partial_issues[0]["resolvedAt"]

        _insert_conversation(
            tmp_path / "trading_max.db",
            conversation_id="conv-clean-2",
            entries=[
                {
                    "id": "cl1",
                    "message": {
                        "kind": "request",
                        "run_id": "run-clean-2",
                        "timestamp": (t0 + timedelta(minutes=1)).isoformat(),
                        "state": "complete",
                        "parts": [{"part_kind": "user-prompt", "content": "Check again"}],
                    },
                },
                {
                    "id": "cl2",
                    "message": {
                        "kind": "response",
                        "run_id": "run-clean-2",
                        "timestamp": (t0 + timedelta(minutes=1, seconds=3)).isoformat(),
                        "state": "complete",
                        "finish_reason": "stop",
                        "parts": [{"part_kind": "text", "content": "Clean answer"}],
                    },
                },
            ],
            updated_at=t0 + timedelta(minutes=1, seconds=3),
        )
        app.state.diagnostics.evaluate_once(now=t0 + timedelta(minutes=1, seconds=10))
        clean_state = client.get("/admin/v1/state", headers=headers).json()
        assert clean_state["activeIssues"] == []
        after_issues = [
            item
            for item in client.get("/admin/v1/issues", headers=headers).json()["issues"]
            if item["issueCode"] == "assistant_tool_partial_failure"
        ]
        assert len(after_issues) == 1

    assert app.state.diagnostics._thread is None


def test_p1_1_corrupt_diagnostics_db_does_not_block_api_startup_and_recovers(
    tmp_path: Path,
) -> None:
    db_path = diagnostics_db_path(tmp_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"not-a-valid-sqlite-database-file")

    app = _make_app(tmp_path, diagnostics_enabled=False)
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    app.state.diagnostics.evaluate_once(now=t0)

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        health = client.get("/health")
        assert health.status_code == 200

        unauth = client.get("/admin/v1/state")
        assert unauth.status_code == 401
        assert unauth.json()["detail"]["code"] == "admin_auth_required"

        product_auth = client.get(
            "/admin/v1/state",
            headers={"Authorization": f"Bearer {_SYNTHETIC_PRODUCT_BEARER}"},
        )
        assert product_auth.status_code == 401
        assert product_auth.json()["detail"]["code"] == "admin_credential_invalid"

        unavailable = client.get(
            "/admin/v1/state",
            headers={"Authorization": f"Bearer tmadm_000000000000.{'a' * 36}"},
        )
        assert unavailable.status_code == 503
        assert unavailable.json() == {
            "detail": {"code": "diagnostics_unavailable", "resyncRequired": False}
        }

        db_path.unlink()
        t1 = t0 + timedelta(minutes=2)
        app.state.diagnostics.evaluate_once(now=t1)
        _, headers = _issue_admin_headers(app)

        recovered_state = client.get("/admin/v1/state", headers=headers)
        assert recovered_state.status_code == 200
        assert recovered_state.json()["evaluationStatus"] == "ok"
        assert recovered_state.json()["activeIssues"] == []

        issues = client.get("/admin/v1/issues", headers=headers).json()["issues"]
        store_events = [
            item for item in issues if item["issueCode"] == "diagnostics_store_unavailable"
        ]
        assert len(store_events) == 1
        assert store_events[0]["subject"] == "store:diagnostics"
        assert store_events[0]["status"] == "resolved"


def test_p1_1_corrupt_diagnostics_db_with_monitor_enabled_retries_and_recovers(
    tmp_path: Path,
) -> None:
    import time

    db_path = diagnostics_db_path(tmp_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.mkdir()

    app = create_app(
        Settings(
            data_root=tmp_path,
            api_token=_SYNTHETIC_PRODUCT_BEARER,
            diagnostics_enabled=True,
            diagnostics_interval_seconds=1.0,
        ),
        credential_store=InMemoryCredentialStore(),
    )
    app.state.diagnostics.interval_seconds = 0.05

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        assert client.get("/health").status_code == 200
        unavailable = client.get(
            "/admin/v1/issues",
            headers={"Authorization": f"Bearer tmadm_000000000000.{'a' * 36}"},
        )
        assert unavailable.status_code == 503
        assert unavailable.json()["detail"]["code"] == "diagnostics_unavailable"

        db_path.rmdir()
        deadline = time.monotonic() + 3.0
        while (app.state.diagnostics_store.degraded or not db_path.is_file()) and (
            time.monotonic() < deadline
        ):
            time.sleep(0.05)
        assert not app.state.diagnostics_store.degraded
        assert db_path.is_file()
        _, headers = _issue_admin_headers(app)
        deadline = time.monotonic() + 3.0
        store_events: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            resp = client.get("/admin/v1/issues", headers=headers)
            if resp.status_code == 200:
                store_events = [
                    item
                    for item in resp.json()["issues"]
                    if item["issueCode"] == "diagnostics_store_unavailable"
                ]
                if store_events:
                    break
            time.sleep(0.05)
        assert len(store_events) == 1
        assert store_events[0]["status"] == "resolved"


def test_p1_2_rules_read_product_db_without_acquiring_product_locks(tmp_path: Path) -> None:
    import threading
    import time

    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

    queue = app.state.jobs.queue
    queue.register_worker("w-lock-test", worker_version="durable-worker-v1", pid=1111, host="h")
    queue.enqueue("accounts", job_id="job-lock-1")
    assert queue.claim("w-lock-test", lease_seconds=300) is not None
    queue.fail("job-lock-1", "w-lock-test", error_code="broker.err", error_message="err")

    _insert_conversation(
        tmp_path / "trading_max.db",
        conversation_id="conv-lock-1",
        entries=[
            {
                "id": "lk1",
                "message": {
                    "kind": "request",
                    "run_id": "run-lk-1",
                    "timestamp": now.isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "hi"}],
                },
            },
            {
                "id": "lk2",
                "message": {
                    "kind": "response",
                    "run_id": "run-lk-1",
                    "timestamp": (now + timedelta(seconds=2)).isoformat(),
                    "state": "incomplete",
                    "finish_reason": "error",
                    "parts": [],
                },
            },
        ],
        updated_at=now + timedelta(seconds=2),
    )

    locks_held = threading.Event()
    release_locks = threading.Event()

    def hold_product_locks() -> None:
        with queue.database._lock, app.state.diagnostics.assistant_database._lock:
            locks_held.set()
            release_locks.wait(timeout=5.0)

    holder = threading.Thread(target=hold_product_locks, daemon=True)
    holder.start()
    assert locks_held.wait(timeout=2.0)

    eval_done = threading.Event()
    eval_error: list[BaseException] = []

    def run_eval() -> None:
        try:
            app.state.diagnostics.evaluate_once(now=now + timedelta(seconds=5))
        except BaseException as exc:
            eval_error.append(exc)
        finally:
            eval_done.set()

    evaluator = threading.Thread(target=run_eval, daemon=True)
    started = time.monotonic()
    evaluator.start()
    finished = eval_done.wait(timeout=1.5)
    elapsed = time.monotonic() - started
    release_locks.set()
    holder.join(timeout=2.0)
    evaluator.join(timeout=2.0)

    assert finished, f"diagnostic evaluation blocked on product locks ({elapsed:.2f}s)"
    assert eval_error == []
    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        active_codes = {
            item["issueCode"]
            for item in client.get("/admin/v1/state", headers=headers).json()["activeIssues"]
        }
        issue_codes = {
            item["issueCode"]
            for item in client.get("/admin/v1/issues", headers=headers).json()["issues"]
        }
        assert "account_refresh_failed" in active_codes
        assert "assistant_turn_failed" in issue_codes


def test_p1_4_transient_assistant_failure_and_recovery_preserved_in_history(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    t0 = datetime(2026, 12, 8, 11, 0, tzinfo=UTC)

    _insert_conversation(
        tmp_path / "trading_max.db",
        conversation_id="conv-transient-1",
        entries=[
            {
                "id": "tr1",
                "message": {
                    "kind": "request",
                    "run_id": "run-tr-fail",
                    "timestamp": t0.isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "q1"}],
                },
            },
            {
                "id": "tr2",
                "message": {
                    "kind": "response",
                    "run_id": "run-tr-fail",
                    "timestamp": (t0 + timedelta(seconds=3)).isoformat(),
                    "state": "incomplete",
                    "finish_reason": "error",
                    "parts": [],
                },
            },
            {
                "id": "tr3",
                "message": {
                    "kind": "request",
                    "run_id": "run-tr-ok",
                    "timestamp": (t0 + timedelta(seconds=10)).isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "q2"}],
                },
            },
            {
                "id": "tr4",
                "message": {
                    "kind": "response",
                    "run_id": "run-tr-ok",
                    "timestamp": (t0 + timedelta(seconds=14)).isoformat(),
                    "state": "complete",
                    "finish_reason": "stop",
                    "parts": [{"part_kind": "text", "content": "ok"}],
                },
            },
        ],
        updated_at=t0 + timedelta(seconds=14),
    )

    app.state.diagnostics.evaluate_once(now=t0 + timedelta(seconds=20))
    app.state.diagnostics.evaluate_once(now=t0 + timedelta(seconds=40))

    restarted = _make_app(tmp_path)
    restarted.state.diagnostics.evaluate_once(now=t0 + timedelta(seconds=60))

    with TestClient(restarted, base_url="http://127.0.0.1:8421") as client:
        state = client.get("/admin/v1/state", headers=headers).json()
        assert all(item["issueCode"] != "assistant_turn_failed" for item in state["activeIssues"])
        issues = client.get("/admin/v1/issues", headers=headers).json()["issues"]
        failed_history = [item for item in issues if item["issueCode"] == "assistant_turn_failed"]
        assert len(failed_history) == 1
        assert failed_history[0]["status"] == "resolved"
        first_failed_id = failed_history[0]["eventId"]

        _insert_conversation(
            tmp_path / "trading_max.db",
            conversation_id="conv-transient-2",
            entries=[
                {
                    "id": "tr5",
                    "message": {
                        "kind": "request",
                        "run_id": "run-tr-fail-2",
                        "timestamp": (t0 + timedelta(minutes=2)).isoformat(),
                        "state": "complete",
                        "parts": [{"part_kind": "user-prompt", "content": "q3"}],
                    },
                },
                {
                    "id": "tr6",
                    "message": {
                        "kind": "response",
                        "run_id": "run-tr-fail-2",
                        "timestamp": (t0 + timedelta(minutes=2, seconds=3)).isoformat(),
                        "state": "incomplete",
                        "finish_reason": "error",
                        "parts": [],
                    },
                },
            ],
            updated_at=t0 + timedelta(minutes=2, seconds=3),
        )
        restarted.state.diagnostics.evaluate_once(now=t0 + timedelta(minutes=2, seconds=10))
        failed_after = [
            item
            for item in client.get("/admin/v1/issues", headers=headers).json()["issues"]
            if item["issueCode"] == "assistant_turn_failed"
        ]
        assert len(failed_after) == 2
        assert {item["status"] for item in failed_after} == {"resolved"}
        assert failed_after[-1]["eventId"] != first_failed_id


def test_p1_5_account_refresh_replays_fail_complete_and_recurrence_with_new_event_id(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    queue = app.state.jobs.queue
    queue.register_worker("w-acct-replay", worker_version="durable-worker-v1", pid=2222, host="h")

    queue.enqueue("accounts", job_id="acct-j1")
    assert queue.claim("w-acct-replay", lease_seconds=300) is not None
    queue.fail("acct-j1", "w-acct-replay", error_code="broker.500", error_message="err1")

    queue.enqueue("accounts", job_id="acct-j2")
    assert queue.claim("w-acct-replay", lease_seconds=300) is not None
    queue.complete("acct-j2", "w-acct-replay", snapshot_run_id="snap-1")

    now = datetime.now(UTC) + timedelta(seconds=1)
    app.state.diagnostics.evaluate_once(now=now)

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        state1 = client.get("/admin/v1/state", headers=headers).json()
        assert all(item["issueCode"] != "account_refresh_failed" for item in state1["activeIssues"])
        issues1 = [
            item
            for item in client.get("/admin/v1/issues", headers=headers).json()["issues"]
            if item["issueCode"] == "account_refresh_failed"
        ]
        assert len(issues1) == 1
        assert issues1[0]["status"] == "resolved"

        queue.enqueue("accounts", job_id="acct-j3")
        assert queue.claim("w-acct-replay", lease_seconds=300) is not None
        queue.fail("acct-j3", "w-acct-replay", error_code="broker.500", error_message="err2")
        app.state.diagnostics.evaluate_once(now=datetime.now(UTC) + timedelta(seconds=2))

        state2 = client.get("/admin/v1/state", headers=headers).json()
        active2 = [
            item for item in state2["activeIssues"] if item["issueCode"] == "account_refresh_failed"
        ]
        assert len(active2) == 1
        first_active_id = active2[0]["eventId"]
        assert first_active_id != issues1[0]["eventId"]

        queue.enqueue("accounts", job_id="acct-j4")
        assert queue.claim("w-acct-replay", lease_seconds=300) is not None
        queue.complete("acct-j4", "w-acct-replay", snapshot_run_id="snap-2")

        queue.enqueue("accounts", job_id="acct-j5")
        assert queue.claim("w-acct-replay", lease_seconds=300) is not None
        queue.fail("acct-j5", "w-acct-replay", error_code="broker.500", error_message="err3")

        app.state.diagnostics.evaluate_once(now=datetime.now(UTC) + timedelta(seconds=3))
        state3 = client.get("/admin/v1/state", headers=headers).json()
        active3 = [
            item for item in state3["activeIssues"] if item["issueCode"] == "account_refresh_failed"
        ]
        assert len(active3) == 1
        assert active3[0]["eventId"] != first_active_id

        issues3 = [
            item
            for item in client.get("/admin/v1/issues", headers=headers).json()["issues"]
            if item["issueCode"] == "account_refresh_failed"
        ]
        assert len(issues3) == 3
        assert [item["status"] for item in issues3] == ["resolved", "resolved", "active"]


def test_p2_1_standalone_worker_start_recorded_once_not_twice(tmp_path: Path) -> None:
    from trading_max_api.worker_main import _record_worker_startup

    app = _make_app(tmp_path)
    queue = app.state.jobs.queue

    for idx, pid in enumerate((5101, 5102), start=1):
        wid = f"worker-standalone-{idx}"
        launch_ts = datetime.now(UTC)
        _record_worker_startup(tmp_path, worker_id=wid, pid=pid, started_at=launch_ts)
        queue.register_worker(
            wid,
            worker_version="durable-worker-v1",
            lease_seconds=300,
            lane="main",
            pid=pid,
            host="h",
            started_at=launch_ts,
        )
        app.state.diagnostics.evaluate_once(now=datetime.now(UTC) + timedelta(seconds=1))

    starts = app.state.diagnostics_store.recent_service_starts(
        "worker",
        now=datetime.now(UTC) + timedelta(seconds=5),
    )
    assert len(starts) == 2
    state = app.state.diagnostics_store.read_state()
    assert all(item.issue_code != "service_restart_loop" for item in state.active_issues)

    queue.register_worker(
        "embedded-api-worker",
        worker_version="durable-worker-v1",
        lease_seconds=300,
        lane="main",
        pid=5200,
        host="h",
    )
    app.state.diagnostics.evaluate_once(now=datetime.now(UTC) + timedelta(seconds=2))
    app.state.diagnostics.evaluate_once(now=datetime.now(UTC) + timedelta(seconds=3))
    all_starts = app.state.diagnostics_store.recent_service_starts(
        "worker",
        now=datetime.now(UTC) + timedelta(seconds=10),
    )
    assert len(all_starts) == 3


def test_p2_6_keychain_error_does_not_mark_stale_broker_account_as_recovered(
    tmp_path: Path,
) -> None:
    from trading_max_api.credentials import CredentialStoreError

    class FailingKeychain:
        def get(self, _ref: str) -> str | None:
            raise CredentialStoreError("synthetic keychain locked")

        def set(self, _ref: str, _secret: str) -> None:
            return None

        def delete(self, _ref: str) -> None:
            return None

    app = create_app(
        Settings(
            data_root=tmp_path,
            api_token=_SYNTHETIC_PRODUCT_BEARER,
            diagnostics_enabled=False,
            intraday_enabled=True,
        ),
        credential_store=FailingKeychain(),
    )
    app.state.settings_repository.save_integration(
        provider="trading212",
        profile="invest",
        enabled=True,
        model=None,
        base_url=None,
        credential_fingerprint="fp-synthetic-invest",
        test_status="succeeded",
    )
    app.state.intraday_scheduler.enabled = True
    now = datetime.now(UTC) + timedelta(hours=2)
    app.state.diagnostics.evaluate_once(now=now)

    state = app.state.diagnostics_store.read_state()
    stale_subjects = {
        (item.issue_code, item.subject)
        for item in state.active_issues
        if item.issue_code in {"data_source_stale", "data_source_partial"}
    }
    assert ("data_source_stale", "source:broker_live") in stale_subjects

    app.state.settings_repository.save_integration(
        provider="trading212",
        profile="invest",
        enabled=False,
        model=None,
        base_url=None,
        credential_fingerprint="fp-synthetic-invest",
        test_status="succeeded",
    )
    app.state.diagnostics.evaluate_once(now=now + timedelta(minutes=1))
    after_pause = app.state.diagnostics_store.read_state()
    assert all(item.subject != "source:broker_live" for item in after_pause.active_issues)


def test_p2_7_diagnostics_close_respects_shutdown_deadline_when_rule_blocks(tmp_path: Path) -> None:
    import threading
    import time

    app = _make_app(tmp_path, diagnostics_enabled=True)
    started_blocking = threading.Event()
    unblock = threading.Event()

    def stuck_rule(_now: datetime) -> Any:
        started_blocking.set()
        unblock.wait(timeout=5.0)
        raise RuntimeError("unblocked")

    app.state.diagnostics.rule_overrides["backup"] = stuck_rule
    app.state.diagnostics.start()
    try:
        assert started_blocking.wait(timeout=2.0)
        t0 = time.monotonic()
        closed = app.state.diagnostics.close(timeout=0.15)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.8, f"close() ignored shutdown deadline and took {elapsed:.2f}s"
        assert closed is False
    finally:
        unblock.set()


def test_p2_8_slow_rule_times_out_without_blocking_other_rules_and_uses_monotonic_schedule(
    tmp_path: Path,
) -> None:
    import threading
    import time

    app = _make_app(tmp_path, diagnostics_enabled=False)
    unblock = threading.Event()

    def slow_backup(_now: datetime) -> Any:
        unblock.wait(timeout=5.0)
        raise RuntimeError("late finish")

    from types import SimpleNamespace

    app.state.diagnostics.rule_timeout_seconds = 0.15
    app.state.diagnostics.rule_overrides["backup"] = slow_backup
    app.state.diagnostics.statvfs = lambda _path: SimpleNamespace(
        f_frsize=1000,
        f_blocks=100_000_000,
        f_bavail=400_000,
    )

    t0 = time.monotonic()
    try:
        state = app.state.diagnostics.evaluate_once(now=datetime(2026, 12, 8, 12, 0, tzinfo=UTC))
        elapsed = time.monotonic() - t0
    finally:
        unblock.set()

    assert elapsed < 1.0, f"slow rule stalled evaluation for {elapsed:.2f}s"
    assert state is not None
    assert state.evaluation_status == "degraded"
    pairs = {(item.issue_code, item.subject) for item in state.active_issues}
    assert ("diagnostics_rule_failed", "rule:backup") in pairs
    assert ("disk_space_low", "storage:installation") in pairs


def test_p2_8_monotonic_loop_subtracts_evaluation_duration_from_interval(tmp_path: Path) -> None:
    app = _make_app(tmp_path, diagnostics_enabled=False)
    monitor = app.state.diagnostics
    monitor.interval_seconds = 60.0

    clock_val = [100.0]
    waits: list[float] = []

    def fake_monotonic() -> float:
        return clock_val[0]

    def fake_evaluate_once(*, now: datetime | None = None, respect_stop: bool = False) -> Any:
        _ = now, respect_stop
        clock_val[0] += 5.0
        return None

    def fake_wait(delay: float) -> bool:
        waits.append(delay)
        clock_val[0] += delay
        if len(waits) >= 2:
            monitor._stop.set()
            return True
        return False

    monitor._monotonic = fake_monotonic
    monitor.evaluate_once = fake_evaluate_once
    monitor._wait_until_next_run = fake_wait
    monitor._stop.clear()
    monitor._loop()

    assert waits == [55.0, 55.0]


def test_p1_6_monitor_disk_statvfs_preserves_state_on_error_and_recovers(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    app = _make_app(tmp_path, diagnostics_enabled=False)
    monitor = app.state.diagnostics

    free_values: list[int | None] = [400_000_000, None, 10_000_000_000]
    stage = [0]

    def fake_statvfs(_path: Path) -> Any:
        val = free_values[stage[0]]
        if val is None:
            raise OSError("statvfs unavailable")
        return SimpleNamespace(f_frsize=1000, f_blocks=100_000_000, f_bavail=val // 1000)

    monitor.statvfs = fake_statvfs
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

    monitor.evaluate_once(now=t0)
    first_issue = next(
        item
        for item in app.state.diagnostics_store.read_state().active_issues
        if item.issue_code == "disk_space_low"
    )

    stage[0] = 1
    monitor.evaluate_once(now=t0 + timedelta(minutes=1))
    degraded = app.state.diagnostics_store.read_state()
    assert degraded.evaluation_status == "degraded"
    by_code = {item.issue_code: item for item in degraded.active_issues}
    assert by_code["disk_space_low"].event_id == first_issue.event_id
    assert by_code["diagnostics_rule_failed"].subject == "rule:disk_space"

    stage[0] = 2
    monitor.evaluate_once(now=t0 + timedelta(minutes=2))
    recovered = app.state.diagnostics_store.read_state()
    assert recovered.evaluation_status == "ok"
    assert recovered.active_issues == []


def test_hub_ignores_legacy_data_root(tmp_path: Path, monkeypatch: Any) -> None:
    import pytest
    from trading_max.infrastructure import AmbiguousStateRootError
    from trading_max_api.config import Settings

    monkeypatch.setenv("TRADING_MAX_ENV", "production")
    monkeypatch.setenv("TRADING_MAX_DATA_ROOT", str(tmp_path / "legacy"))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(tmp_path))
    assert Settings.from_env().data_root == tmp_path.resolve()

    monkeypatch.delenv("TRADING_MAX_STATE_ROOT")
    with pytest.raises(AmbiguousStateRootError, match="TRADING_MAX_STATE_ROOT"):
        Settings.from_env()


def test_p3_2_oversized_cursor_returns_400_invalid_cursor_not_422(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    app.state.diagnostics.evaluate_once(now=datetime(2026, 12, 8, 12, 0, tzinfo=UTC))

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        at_limit = client.get(f"/admin/v1/issues?cursor={'a' * 256}", headers=headers)
        assert at_limit.status_code == 400
        assert at_limit.json() == {"detail": {"code": "invalid_cursor", "resyncRequired": True}}

        over_limit = client.get(f"/admin/v1/issues?cursor={'a' * 257}", headers=headers)
        assert over_limit.status_code == 400
        assert over_limit.json() == {"detail": {"code": "invalid_cursor", "resyncRequired": True}}


def test_f1_long_conversation_early_failure_is_not_skipped(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    t0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)

    entries: list[dict[str, Any]] = [
        {
            "id": "long-e000",
            "message": {
                "kind": "request",
                "run_id": "run-fail-first",
                "timestamp": t0.isoformat(),
                "state": "complete",
                "parts": [{"part_kind": "user-prompt", "content": "first question"}],
            },
        },
        {
            "id": "long-e001",
            "message": {
                "kind": "response",
                "run_id": "run-fail-first",
                "timestamp": (t0 + timedelta(seconds=1)).isoformat(),
                "state": "incomplete",
                "finish_reason": "error",
                "parts": [],
            },
        },
    ]
    for idx in range(100):
        base = t0 + timedelta(seconds=10 + idx * 2)
        entries.append(
            {
                "id": f"long-u-{idx:03d}",
                "message": {
                    "kind": "request",
                    "run_id": f"run-ok-{idx:03d}",
                    "timestamp": base.isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": f"q {idx}"}],
                },
            }
        )
        entries.append(
            {
                "id": f"long-r-{idx:03d}",
                "message": {
                    "kind": "response",
                    "run_id": f"run-ok-{idx:03d}",
                    "timestamp": (base + timedelta(seconds=1)).isoformat(),
                    "state": "complete",
                    "finish_reason": "stop",
                    "parts": [{"part_kind": "text", "content": f"a {idx}"}],
                },
            }
        )
    assert len(entries) == 202
    _insert_conversation(
        tmp_path / "trading_max.db",
        conversation_id="conv-long-202",
        entries=entries,
        updated_at=t0 + timedelta(minutes=10),
    )

    app.state.diagnostics.evaluate_once(now=t0 + timedelta(minutes=11))
    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        issues = client.get("/admin/v1/issues", headers=headers).json()["issues"]
        failed = [item for item in issues if item["issueCode"] == "assistant_turn_failed"]
        assert len(failed) == 1
        assert failed[0]["status"] == "resolved"
        assert failed[0]["firstSeenAt"] == failed[0]["resolvedAt"]


def test_f2_cross_session_batch_preserves_every_assistant_failure_separately(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    t0 = datetime(2026, 12, 8, 11, 0, tzinfo=UTC)

    _insert_conversation(
        tmp_path / "trading_max.db",
        conversation_id="conv-a-recur",
        entries=[
            {
                "id": "ca1",
                "message": {
                    "kind": "request",
                    "run_id": "run-ca-1",
                    "timestamp": (t0 + timedelta(seconds=1)).isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "q1"}],
                },
            },
            {
                "id": "ca2",
                "message": {
                    "kind": "response",
                    "run_id": "run-ca-1",
                    "timestamp": (t0 + timedelta(seconds=1)).isoformat(),
                    "state": "incomplete",
                    "finish_reason": "error",
                    "parts": [],
                },
            },
            {
                "id": "ca3",
                "message": {
                    "kind": "request",
                    "run_id": "run-ca-2",
                    "timestamp": (t0 + timedelta(seconds=3)).isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "q2"}],
                },
            },
            {
                "id": "ca4",
                "message": {
                    "kind": "response",
                    "run_id": "run-ca-2",
                    "timestamp": (t0 + timedelta(seconds=3)).isoformat(),
                    "state": "incomplete",
                    "finish_reason": "error",
                    "parts": [],
                },
            },
        ],
        updated_at=t0 + timedelta(minutes=2),
    )

    _insert_conversation(
        tmp_path / "trading_max.db",
        conversation_id="conv-b-ok",
        entries=[
            {
                "id": "cb1",
                "message": {
                    "kind": "request",
                    "run_id": "run-cb-1",
                    "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "ok"}],
                },
            },
            {
                "id": "cb2",
                "message": {
                    "kind": "response",
                    "run_id": "run-cb-1",
                    "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                    "state": "complete",
                    "finish_reason": "stop",
                    "parts": [{"part_kind": "text", "content": "ok"}],
                },
            },
        ],
        updated_at=t0 + timedelta(seconds=2),
    )

    for idx in range(55):
        ts = t0 + timedelta(seconds=10 + idx)
        _insert_conversation(
            tmp_path / "trading_max.db",
            conversation_id=f"conv-filler-{idx:03d}",
            entries=[
                {
                    "id": f"cf-{idx:03d}-1",
                    "message": {
                        "kind": "request",
                        "run_id": f"run-cf-{idx:03d}",
                        "timestamp": ts.isoformat(),
                        "state": "complete",
                        "parts": [{"part_kind": "user-prompt", "content": "ok"}],
                    },
                },
                {
                    "id": f"cf-{idx:03d}-2",
                    "message": {
                        "kind": "response",
                        "run_id": f"run-cf-{idx:03d}",
                        "timestamp": ts.isoformat(),
                        "state": "complete",
                        "finish_reason": "stop",
                        "parts": [{"part_kind": "text", "content": "ok"}],
                    },
                },
            ],
            updated_at=ts,
        )

    app.state.diagnostics.evaluate_once(now=t0 + timedelta(minutes=3))
    app.state.diagnostics.evaluate_once(now=t0 + timedelta(minutes=4))
    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        issues = client.get("/admin/v1/issues", headers=headers).json()["issues"]
        failed = [item for item in issues if item["issueCode"] == "assistant_turn_failed"]
        assert len(failed) == 2
        assert {item["status"] for item in failed} == {"resolved"}
        assert len({item["eventId"] for item in failed}) == 2


def test_f3_disk_rule_uses_statvfs_for_service_and_state_volumes_and_ignores_stale_report(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    from types import SimpleNamespace

    state_root = tmp_path / "state"
    service_root = tmp_path / "service"
    state_root.mkdir()
    service_root.mkdir()
    runtime_dir = state_root / "runtime"
    runtime_dir.mkdir()
    (runtime_dir / "storage-budget.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "measuredAt": "2026-01-01T00:00:00+00:00",
                "budgetBytes": 5_000_000_000,
                "usedBytes": 100,
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(service_root))
    monkeypatch.setenv("TRADING_MAX_STORAGE_BUDGET_BYTES", "5000000000")
    app = _make_app(state_root)
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

    volume_free: dict[Path, int | None] = {
        state_root.resolve(): 20_000_000_000,
        service_root.resolve(): 400_000_000,
    }

    def fake_statvfs(path: Path | str) -> Any:
        resolved = Path(path).resolve()
        free = volume_free[resolved]
        if free is None:
            raise OSError("volume offline")
        return SimpleNamespace(f_frsize=1000, f_blocks=100_000_000, f_bavail=free // 1000)

    monkeypatch.setattr("os.statvfs", fake_statvfs)
    app.state.diagnostics.evaluate_once(now=t0)
    state1 = app.state.diagnostics_store.read_state()
    assert state1.evaluation_status == "ok"
    disk1 = [item for item in state1.active_issues if item.issue_code == "disk_space_low"]
    assert len(disk1) == 1
    assert disk1[0].impact == "outage"

    volume_free[service_root.resolve()] = None
    app.state.diagnostics.evaluate_once(now=t0 + timedelta(minutes=1))
    state2 = app.state.diagnostics_store.read_state()
    assert state2.evaluation_status == "degraded"
    by_code2 = {item.issue_code: item for item in state2.active_issues}
    assert by_code2["disk_space_low"].event_id == disk1[0].event_id
    assert by_code2["diagnostics_rule_failed"].subject == "rule:disk_space"

    volume_free[service_root.resolve()] = 10_000_000_000
    app.state.diagnostics.evaluate_once(now=t0 + timedelta(minutes=2))
    state3 = app.state.diagnostics_store.read_state()
    assert state3.evaluation_status == "ok"
    assert all(item.issue_code != "disk_space_low" for item in state3.active_issues)


def test_f4_freshness_rule_with_enabled_schedulers_does_not_block_on_product_queue_lock(
    tmp_path: Path,
) -> None:
    import threading
    import time

    app = create_app(
        Settings(
            data_root=tmp_path,
            api_token=_SYNTHETIC_PRODUCT_BEARER,
            diagnostics_enabled=False,
            intraday_enabled=True,
            performance_enabled=True,
            research_enabled=True,
            nightly_enabled=True,
        ),
        credential_store=InMemoryCredentialStore(),
    )
    queue = app.state.jobs.queue
    queue.register_worker("w-f4", worker_version="durable-worker-v1", pid=3333, host="h")
    queue.enqueue("intraday", trigger="intraday", job_id="f4-intraday-1")
    assert queue.claim("w-f4", lease_seconds=300) is not None
    queue.fail("f4-intraday-1", "w-f4", error_code="broker.500", error_message="err")

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_queue_lock() -> None:
        with queue.database._lock:
            lock_acquired.set()
            release_lock.wait(timeout=5.0)

    holder = threading.Thread(target=hold_queue_lock, daemon=True)
    holder.start()
    assert lock_acquired.wait(timeout=2.0)

    finished = threading.Event()
    errors: list[BaseException] = []

    def run_freshness() -> None:
        try:
            res = app.state.diagnostics._run_freshness_rule(datetime.now(UTC))
            assert res.succeeded is True
        except BaseException as exc:
            errors.append(exc)
        finally:
            finished.set()

    started = time.monotonic()
    runner = threading.Thread(target=run_freshness, daemon=True)
    runner.start()
    completed_without_lock = finished.wait(timeout=2.0)
    elapsed = time.monotonic() - started
    release_lock.set()
    holder.join(timeout=2.0)
    runner.join(timeout=2.0)

    assert completed_without_lock is True
    assert elapsed < 2.0
    assert errors == []


def test_f5_account_refresh_timeout_is_missing_not_success(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    queue = app.state.jobs.queue
    queue.register_worker("w-f5", worker_version="durable-worker-v1", pid=3334, host="h")
    queue.enqueue("accounts", job_id="f5-fail-1")
    assert queue.claim("w-f5", lease_seconds=300) is not None
    queue.fail("f5-fail-1", "w-f5", error_code="broker.500", error_message="err")

    now = datetime.now(UTC) + timedelta(seconds=1)
    app.state.diagnostics.evaluate_once(now=now)
    initial = app.state.diagnostics_store.read_state()
    initial_acct = [
        item for item in initial.active_issues if item.issue_code == "account_refresh_failed"
    ]
    assert len(initial_acct) == 1

    app.state.diagnostics.rule_timeout_seconds = 0.0
    res = app.state.diagnostics._run_account_refresh_rule(now + timedelta(seconds=5))
    assert res.succeeded is False


def test_f6_same_timestamp_bursts_do_not_stall_jobs_or_conversations(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    same_ts = t0.isoformat(timespec="microseconds")

    with app.state.jobs.queue.database.transaction(immediate=True) as conn:
        for idx in range(1005):
            conn.execute(
                "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
                "attempts, created_at, started_at, finished_at, cancel_requested) "
                "VALUES (?, 'accounts', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
                (f"burst-job-{idx:04d}", same_ts, same_ts, same_ts),
            )
        later_ts = (t0 + timedelta(seconds=1)).isoformat(timespec="microseconds")
        conn.execute(
            "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
            "attempts, created_at, started_at, finished_at, cancel_requested) "
            "VALUES ('burst-job-ok', 'accounts', 'on_demand', 0, '[]', 'succeeded', 1, ?, ?, ?, 0)",
            (later_ts, later_ts, later_ts),
        )

    with sqlite3.connect(tmp_path / "trading_max.db") as conn:
        for idx in range(205):
            is_last = idx == 204
            cid = f"burst-conv-{idx:04d}"
            eid = f"burst-entry-{idx:04d}"
            payload = {
                "id": eid,
                "parent_id": None,
                "kind": "message",
                "message": {
                    "kind": "response",
                    "run_id": f"run-burst-{idx:04d}",
                    "timestamp": same_ts,
                    "state": "incomplete" if is_last else "complete",
                    "finish_reason": "error" if is_last else "stop",
                    "parts": [] if is_last else [{"part_kind": "text", "content": "ok"}],
                },
            }
            conn.execute(
                "INSERT INTO assistant_conversation_entries "
                "(entry_id, parent_id, entry_json, created_at) VALUES (?, NULL, ?, ?)",
                (eid, json.dumps(payload), same_ts),
            )
            conn.execute(
                "INSERT INTO assistant_conversations "
                "(conversation_id, scope, head_id, branches_json, revision, title, updated_at, record_json) "
                "VALUES (?, 'workspace', ?, '[]', 'r1', 't', ?, ?)",
                (cid, eid, same_ts, json.dumps({"deferred_tool_requests": None})),
            )

    app.state.diagnostics.evaluate_once(now=t0 + timedelta(seconds=10))
    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        state = client.get("/admin/v1/state", headers=headers).json()
        assert all(item["issueCode"] != "account_refresh_failed" for item in state["activeIssues"])
        issues = client.get("/admin/v1/issues", headers=headers).json()["issues"]
        acct = [item for item in issues if item["issueCode"] == "account_refresh_failed"]
        assert len(acct) == 1
        assert acct[0]["status"] == "resolved"
        asst = [item for item in issues if item["issueCode"] == "assistant_turn_failed"]
        assert len(asst) == 1
        assert asst[0]["status"] == "resolved"


def test_f7_historical_replay_last_confirmed_at_never_exceeds_resolved_at(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    t_fail = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    t_ok = t_fail + timedelta(minutes=1)
    t_eval = t_fail + timedelta(hours=24)

    with app.state.jobs.queue.database.transaction(immediate=True) as conn:
        for idx in range(505):
            ts = (t_fail + timedelta(milliseconds=idx)).isoformat(timespec="microseconds")
            conn.execute(
                "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
                "attempts, created_at, started_at, finished_at, cancel_requested) "
                "VALUES (?, 'accounts', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
                (f"hist-fail-{idx:04d}", ts, ts, ts),
            )
        ok_ts = t_ok.isoformat(timespec="microseconds")
        conn.execute(
            "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
            "attempts, created_at, started_at, finished_at, cancel_requested) "
            "VALUES ('hist-ok', 'accounts', 'on_demand', 0, '[]', 'succeeded', 1, ?, ?, ?, 0)",
            (ok_ts, ok_ts, ok_ts),
        )

    app.state.diagnostics.evaluate_once(now=t_eval)
    app.state.diagnostics.evaluate_once(now=t_eval + timedelta(seconds=30))
    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        issues = client.get("/admin/v1/issues", headers=headers).json()["issues"]
        acct = [item for item in issues if item["issueCode"] == "account_refresh_failed"]
        assert len(acct) == 1
        assert acct[0]["status"] == "resolved"
        confirmed = datetime.fromisoformat(acct[0]["lastConfirmedAt"].replace("Z", "+00:00"))
        resolved = datetime.fromisoformat(acct[0]["resolvedAt"].replace("Z", "+00:00"))
        assert confirmed <= resolved
        assert resolved == t_ok


def test_f8_locked_diagnostics_db_does_not_delay_api_or_worker_startup(tmp_path: Path) -> None:
    import time

    from trading_max_api.worker_main import _schedule_worker_startup

    store = DiagnosticsStore(tmp_path)
    store.close()
    db_file = diagnostics_db_path(tmp_path)

    locker = sqlite3.connect(db_file, isolation_level=None)
    locker.execute("BEGIN EXCLUSIVE")
    try:
        app = _make_app(tmp_path, diagnostics_enabled=False)
        t_start = time.monotonic()
        with TestClient(app, base_url="http://127.0.0.1:8421") as client:
            health = client.get("/health")
            startup_elapsed = time.monotonic() - t_start
            assert health.status_code == 200
            assert startup_elapsed < 1.5

        w_start = time.monotonic()
        _schedule_worker_startup(
            tmp_path,
            worker_id="worker-f8",
            pid=7777,
            started_at=datetime.now(UTC),
        )
        assert time.monotonic() - w_start < 0.5
    finally:
        locker.execute("ROLLBACK")
        locker.close()


def test_f13_readonly_preferences_matches_product_assistant_enabled_and_index_news(
    tmp_path: Path,
) -> None:
    from trading_max_api.assistant_settings import ASSISTANT_CONSENT_REVISION
    from trading_max_api.diagnostics import _read_preferences_readonly
    from trading_max_api.freshness import evaluate_runtime_freshness

    app = create_app(
        Settings(
            data_root=tmp_path,
            api_token=_SYNTHETIC_PRODUCT_BEARER,
            diagnostics_enabled=False,
            research_enabled=True,
            nightly_enabled=True,
        ),
        credential_store=InMemoryCredentialStore(),
    )
    prefs = app.state.settings_repository
    with prefs.database.transaction(immediate=True) as conn:
        conn.execute(
            "UPDATE assistant_preferences "
            "SET enabled = 1, route = 'openai:gpt-5.4-mini', "
            "accepted_consent_revision = ?, accepted_at = '2026-12-08T00:00:00Z' "
            "WHERE preference_id = 'local'",
            (ASSISTANT_CONSENT_REVISION,),
        )

    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    ro_prefs = _read_preferences_readonly(prefs)
    assert prefs.get_profile().assistant_enabled is True
    assert ro_prefs.get_profile().assistant_enabled is True

    prod_report = evaluate_runtime_freshness(
        store=app.state.store,
        latest=None,
        settings=app.state.settings,
        scheduler=app.state.scheduler,
        preferences=prefs,
        broker_profiles=(),
        now=now,
        redact_private=True,
    )
    diag_report = evaluate_runtime_freshness(
        store=app.state.store,
        latest=None,
        settings=app.state.settings,
        scheduler=app.state.scheduler,
        preferences=ro_prefs,
        broker_profiles=(),
        now=now,
        redact_private=True,
    )
    assert diag_report.model_dump(mode="json") == prod_report.model_dump(mode="json")
    news_source = next(s for s in diag_report.sources if s.source_id == "research_news")
    assert news_source.enabled is True
    assert news_source.counts.expected > 0

    with prefs.database.transaction(immediate=True) as conn:
        conn.execute(
            "UPDATE assistant_preferences SET accepted_consent_revision = 'outdated-rev' "
            "WHERE preference_id = 'local'"
        )
    assert prefs.get_profile().assistant_enabled is False
    ro_outdated = _read_preferences_readonly(prefs)
    assert ro_outdated.get_profile().assistant_enabled is False
    outdated_report = evaluate_runtime_freshness(
        store=app.state.store,
        latest=None,
        settings=app.state.settings,
        scheduler=app.state.scheduler,
        preferences=ro_outdated,
        broker_profiles=(),
        now=now,
        redact_private=True,
    )
    outdated_prod = evaluate_runtime_freshness(
        store=app.state.store,
        latest=None,
        settings=app.state.settings,
        scheduler=app.state.scheduler,
        preferences=prefs,
        broker_profiles=(),
        now=now,
        redact_private=True,
    )
    assert outdated_report.model_dump(mode="json") == outdated_prod.model_dump(mode="json")
    outdated_news = next(s for s in outdated_report.sources if s.source_id == "research_news")
    assert news_source.counts.expected > outdated_news.counts.expected


def _healthy_rule(_now: datetime) -> RuleEvaluationResult:
    return RuleEvaluationResult()


def test_f14_round_budget_bounds_multiple_slow_rules_under_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from types import SimpleNamespace

    from trading_max.diagnostics import store as store_module
    from trading_max_api.diagnostics import DiagnosticsMonitor

    app_default = create_app(
        Settings(
            data_root=tmp_path / "default-60",
            api_token=_SYNTHETIC_PRODUCT_BEARER,
            diagnostics_enabled=False,
            diagnostics_interval_seconds=60.0,
        ),
        credential_store=InMemoryCredentialStore(),
    )
    assert app_default.state.diagnostics.round_timeout_seconds < 60.0
    assert app_default.state.diagnostics.rule_timeout_seconds * 7 < 60.0

    app = _make_app(tmp_path / "bounded")
    release = threading.Event()
    evaluator = threading.current_thread()
    fast_rules = {"filing_cache", "disk_space", "assistant"}
    fast_batch_size = len(fast_rules | {"backup"})
    finished: set[threading.Thread] = set()

    def elapsed() -> float:
        return 0.12 if len(finished) >= fast_batch_size else 0.0

    def monitor_clock() -> float:
        current = threading.current_thread()
        if current is not evaluator:
            finished.add(current)
        return elapsed()

    def slow_rule(_now: datetime) -> RuleEvaluationResult:
        release.wait()
        return RuleEvaluationResult()

    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    store = DiagnosticsStore(tmp_path / "bounded")
    monkeypatch.setattr(store_module, "time", SimpleNamespace(monotonic=elapsed))
    monitor = DiagnosticsMonitor(
        store,
        settings=app.state.settings,
        store=app.state.store,
        jobs=app.state.jobs,
        assistant_database=app.state.jobs.queue.database,
        preferences=app.state.settings_repository,
        enabled=False,
        interval_seconds=1.0,
        round_timeout_seconds=0.3,
        rule_timeout_seconds=0.12,
        monotonic=monitor_clock,
        backup_policy_provider=lambda: BackupPolicy(
            configured=True,
            expected_interval_seconds=86400,
            last_success_at=t0 - timedelta(days=5),
        ),
        rule_overrides={
            "data_freshness": slow_rule,
            "worker": slow_rule,
            "account_refresh": slow_rule,
            **dict.fromkeys(fast_rules, _healthy_rule),
            "service_restarts": _healthy_rule,
        },
    )
    try:
        state = monitor.evaluate_once(now=t0)
        duration = elapsed()
    finally:
        release.set()
        store.close()

    assert state is not None
    assert duration == monitor.rule_timeout_seconds
    assert duration < monitor.round_timeout_seconds < monitor.interval_seconds
    assert state.evaluation_status == "degraded"
    pairs = {(item.issue_code, item.subject) for item in state.active_issues}
    assert ("diagnostics_rule_failed", "rule:data_freshness") in pairs
    assert ("diagnostics_rule_failed", "rule:worker") in pairs
    assert ("diagnostics_rule_failed", "rule:account_refresh") in pairs
    assert ("backup_overdue", "backup:state") in pairs


def test_f15_store_recovery_event_preserved_until_reconcile_commits(tmp_path: Path) -> None:
    db_path = diagnostics_db_path(tmp_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"corrupt-bytes")

    app = _make_app(tmp_path, diagnostics_enabled=False)
    t0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    app.state.diagnostics.evaluate_once(now=t0)
    assert app.state.diagnostics_store.failure_since == t0

    db_path.unlink()
    original_reconcile = app.state.diagnostics_store.reconcile_rules
    failed_once = [False]

    def fail_once_reconcile(*args: Any, **kwargs: Any) -> Any:
        if not failed_once[0]:
            failed_once[0] = True
            raise sqlite3.OperationalError("database is locked")
        return original_reconcile(*args, **kwargs)

    app.state.diagnostics_store.reconcile_rules = fail_once_reconcile
    app.state.diagnostics.evaluate_once(now=t0 + timedelta(minutes=1))
    assert app.state.diagnostics_store.failure_since == t0

    app.state.diagnostics.evaluate_once(now=t0 + timedelta(minutes=2))
    assert app.state.diagnostics_store.failure_since is None
    issues = app.state.diagnostics_store.read_issues().issues
    store_events = [item for item in issues if item.issue_code == "diagnostics_store_unavailable"]
    assert len(store_events) == 1
    assert store_events[0].first_seen_at == t0
    assert store_events[0].status == "resolved"


def test_r1_assistant_branch_rewrite_preserves_failure_and_fork_deduplicates(
    tmp_path: Path,
) -> None:
    import asyncio

    from pydantic_ai.conversation import Conversation
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
    from trading_max_api.agent.store import SqliteConversationStore

    app = _make_app(tmp_path)
    conv_store = SqliteConversationStore(app.state.jobs.queue.database)
    now = datetime.now(UTC)

    failed_conv = Conversation(
        messages=[
            ModelRequest(parts=[UserPromptPart(content="first try")]),
            ModelResponse(parts=[], finish_reason="error"),
        ]
    )
    asyncio.run(conv_store.save(failed_conv, scope="workspace"))
    branched = asyncio.run(
        conv_store.branch(
            failed_conv.conversation_id,
            at=0,
            expected_revision=failed_conv.revision,
            scope="workspace",
        )
    )
    branched.messages.extend(
        [
            ModelRequest(parts=[UserPromptPart(content="second try")]),
            ModelResponse(parts=[TextPart(content="recovered answer")], finish_reason="stop"),
        ]
    )
    asyncio.run(conv_store.save(branched, scope="workspace"))

    app.state.diagnostics.evaluate_once(now=now + timedelta(seconds=5))
    failed_events = [
        item
        for item in app.state.diagnostics_store.read_issues().issues
        if item.issue_code == "assistant_turn_failed"
    ]
    assert len(failed_events) == 1

    branch_only_conv = Conversation(
        messages=[
            ModelRequest(parts=[UserPromptPart(content="branch to zero")]),
            ModelResponse(parts=[], finish_reason="error"),
        ]
    )
    asyncio.run(conv_store.save(branch_only_conv, scope="workspace"))
    asyncio.run(
        conv_store.branch(
            branch_only_conv.conversation_id,
            at=0,
            expected_revision=branch_only_conv.revision,
            scope="workspace",
        )
    )

    fork_src = Conversation(
        messages=[
            ModelRequest(parts=[UserPromptPart(content="shared failure")]),
            ModelResponse(parts=[], finish_reason="error"),
        ]
    )
    asyncio.run(conv_store.save(fork_src, scope="workspace"))
    forked = asyncio.run(conv_store.fork(fork_src.conversation_id, scope="workspace"))
    forked.messages.extend(
        [
            ModelRequest(parts=[UserPromptPart(content="follow-up on fork")]),
            ModelResponse(parts=[TextPart(content="ok")], finish_reason="stop"),
        ]
    )
    asyncio.run(conv_store.save(forked, scope="workspace"))

    app.state.diagnostics.evaluate_once(now=now + timedelta(seconds=10))
    failed_events_after = [
        item
        for item in app.state.diagnostics_store.read_issues().issues
        if item.issue_code == "assistant_turn_failed"
    ]
    assert len(failed_events_after) == 3

    app.state.diagnostics.evaluate_once(now=now + timedelta(seconds=15))
    failed_events_repeat = [
        item
        for item in app.state.diagnostics_store.read_issues().issues
        if item.issue_code == "assistant_turn_failed"
    ]
    assert [e.event_id for e in failed_events_repeat] == [e.event_id for e in failed_events_after]


def test_r2_q2_q10_cross_48h_monitoring_gap_preserves_active_issue_until_new_evidence(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path / "gap-and-recur")
    _, headers = _issue_admin_headers(app)
    queue = app.state.jobs.queue
    t0 = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(hours=1)
    t2 = t0 + timedelta(hours=2)
    t52 = t0 + timedelta(hours=52)
    t53 = t0 + timedelta(hours=53)
    t54 = t0 + timedelta(hours=54)
    t55 = t0 + timedelta(hours=55)

    with queue.database.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
            "attempts, created_at, started_at, finished_at, cancel_requested) "
            "VALUES ('q2-j0', 'accounts', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
            (t0.isoformat(), t0.isoformat(), t0.isoformat()),
        )
    app.state.diagnostics.evaluate_once(now=t0)
    active0 = [
        i
        for i in app.state.diagnostics_store.read_state().active_issues
        if i.subject == "refresh:accounts"
    ]
    assert len(active0) == 1
    first_event_id = active0[0].event_id
    assert active0[0].last_confirmed_at == t0

    with queue.database.transaction(immediate=True) as conn:
        for jid, status, ts in (
            ("q2-j1", "succeeded", t1),
            ("q2-j2", "failed", t2),
        ):
            conn.execute(
                "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
                "attempts, created_at, started_at, finished_at, cancel_requested) "
                "VALUES (?, 'accounts', 'on_demand', 0, '[]', ?, 1, ?, ?, ?, 0)",
                (jid, status, ts.isoformat(), ts.isoformat(), ts.isoformat()),
            )
    app.state.diagnostics.evaluate_once(now=t52)
    app.state.diagnostics.evaluate_once(now=t52 + timedelta(seconds=30))

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        state52 = client.get("/admin/v1/state", headers=headers).json()
        acct52 = [i for i in state52["activeIssues"] if i["subject"] == "refresh:accounts"]
        assert len(acct52) == 1
        assert acct52[0]["eventId"] == first_event_id
        assert datetime.fromisoformat(acct52[0]["lastConfirmedAt"]) == t0

        issues52 = client.get("/admin/v1/issues", headers=headers).json()["issues"]
        gaps = [i for i in issues52 if i["issueCode"] == "diagnostics_monitoring_gap"]
        assert len(gaps) == 1
        assert gaps[0]["subject"] == "monitor:diagnostics"
        assert gaps[0]["status"] == "resolved"
        assert datetime.fromisoformat(gaps[0]["firstSeenAt"]) == t0
        assert datetime.fromisoformat(gaps[0]["resolvedAt"]) == t52

        with queue.database.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
                "attempts, created_at, started_at, finished_at, cancel_requested) "
                "VALUES ('q2-j3', 'accounts', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
                (t53.isoformat(), t53.isoformat(), t53.isoformat()),
            )
        app.state.diagnostics.evaluate_once(now=t53)
        acct53 = [
            i
            for i in app.state.diagnostics_store.read_state().active_issues
            if i.subject == "refresh:accounts"
        ]
        assert len(acct53) == 1
        assert acct53[0].event_id == first_event_id
        assert acct53[0].last_confirmed_at == t53

        with queue.database.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
                "attempts, created_at, started_at, finished_at, cancel_requested) "
                "VALUES ('q2-j4', 'accounts', 'on_demand', 0, '[]', 'succeeded', 1, ?, ?, ?, 0)",
                (t54.isoformat(), t54.isoformat(), t54.isoformat()),
            )
        app.state.diagnostics.evaluate_once(now=t54)
        assert [
            i
            for i in app.state.diagnostics_store.read_state().active_issues
            if i.subject == "refresh:accounts"
        ] == []
        resolved54 = [
            i
            for i in app.state.diagnostics_store.read_issues().issues
            if i.event_id == first_event_id
        ]
        assert len(resolved54) == 1
        assert resolved54[0].status == "resolved"
        assert resolved54[0].resolved_at == t54

        with queue.database.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
                "attempts, created_at, started_at, finished_at, cancel_requested) "
                "VALUES ('q2-j5', 'accounts', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
                (t55.isoformat(), t55.isoformat(), t55.isoformat()),
            )
        app.state.diagnostics.evaluate_once(now=t55)
        acct55 = [
            i
            for i in app.state.diagnostics_store.read_state().active_issues
            if i.subject == "refresh:accounts"
        ]
        assert len(acct55) == 1
        assert acct55[0].event_id != first_event_id
        assert acct55[0].first_seen_at == t55


def test_r4_interleaved_lane_registration_counts_one_start_per_process_launch(
    tmp_path: Path,
) -> None:
    from trading_max.infrastructure.job_queue import LIVE_LANE_WORKER_VERSION

    app = _make_app(tmp_path)
    queue = app.state.jobs.queue
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

    queue.register_worker(
        "worker-interleaved-live",
        worker_version="durable-worker-v1",
        pid=4001,
        lane="live",
        started_at=t0,
    )
    app.state.diagnostics.evaluate_once(now=t0 + timedelta(seconds=1))
    queue.register_worker(
        "worker-interleaved",
        worker_version=LIVE_LANE_WORKER_VERSION,
        pid=4001,
        lane="main",
        started_at=t0,
    )
    queue.register_worker(
        "worker-interleaved-analysis",
        worker_version="durable-worker-v1",
        pid=4001,
        lane="analysis",
        started_at=t0,
    )
    app.state.diagnostics.evaluate_once(now=t0 + timedelta(seconds=2))

    t1 = t0 + timedelta(minutes=2)
    queue.register_worker(
        "worker-interleaved-live",
        worker_version="durable-worker-v1",
        pid=4001,
        lane="live",
        started_at=t1,
    )
    app.state.diagnostics.evaluate_once(now=t1 + timedelta(seconds=1))
    queue.register_worker(
        "worker-interleaved",
        worker_version=LIVE_LANE_WORKER_VERSION,
        pid=4001,
        lane="main",
        started_at=t1,
    )
    app.state.diagnostics.evaluate_once(now=t1 + timedelta(seconds=2))

    starts_after_two = app.state.diagnostics_store.recent_service_starts(
        "worker",
        now=t1 + timedelta(seconds=5),
    )
    assert len(starts_after_two) == 2
    assert all(
        item.issue_code != "service_restart_loop"
        for item in app.state.diagnostics_store.read_state().active_issues
    )

    t2 = t0 + timedelta(minutes=4)
    queue.register_worker(
        "worker-interleaved-live",
        worker_version="durable-worker-v1",
        pid=4001,
        lane="live",
        started_at=t2,
    )
    queue.register_worker(
        "worker-interleaved",
        worker_version=LIVE_LANE_WORKER_VERSION,
        pid=4001,
        lane="main",
        started_at=t2,
    )
    app.state.diagnostics.evaluate_once(now=t2 + timedelta(seconds=2))
    starts_after_three = app.state.diagnostics_store.recent_service_starts(
        "worker",
        now=t2 + timedelta(seconds=5),
    )
    assert len(starts_after_three) == 3
    assert any(
        item.issue_code == "service_restart_loop" and item.subject == "service:worker"
        for item in app.state.diagnostics_store.read_state().active_issues
    )


def test_r6_missing_trading_db_reports_missing_not_worker_recovery(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    queue = app.state.jobs.queue
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    stale_ts = (t0 - timedelta(minutes=10)).isoformat(timespec="microseconds")

    with queue.database.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO worker_heartbeats "
            "(worker_id, status, started_at, last_seen_at, current_job_id, worker_version, pid, host) "
            "VALUES ('w-gone', 'idle', ?, ?, NULL, 'durable-worker-v1', 5150, 'h')",
            (stale_ts, stale_ts),
        )
    app.state.diagnostics.evaluate_once(now=t0)
    active0 = [
        i
        for i in app.state.diagnostics_store.read_state().active_issues
        if i.issue_code == "worker_stalled"
    ]
    assert len(active0) == 1
    assert active0[0].last_confirmed_at == t0

    db_path = queue.database.path
    queue.database.close()
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.exists():
            candidate.unlink()

    app.state.diagnostics.evaluate_once(now=t0 + timedelta(minutes=5))
    state1 = app.state.diagnostics_store.read_state()
    stalled = [i for i in state1.active_issues if i.issue_code == "worker_stalled"]
    assert len(stalled) == 1
    assert stalled[0].last_confirmed_at == t0
    failed_rules = {
        i.subject for i in state1.active_issues if i.issue_code == "diagnostics_rule_failed"
    }
    assert "rule:worker" in failed_rules
    assert "rule:account_refresh" in failed_rules
    assert "rule:assistant" in failed_rules


def test_r7_round_budget_bounds_diagnostics_write_lock_and_preserves_pending_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time
    from contextlib import closing

    app = _make_app(tmp_path)
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    app.state.diagnostics_store.ensure_open(now=t0)
    monitor = app.state.diagnostics
    monitor._pending_api_start = (t0, 7000)
    monitor._enqueue_worker_starts([("worker-r7", 7001, t0)])
    monitor.rule_overrides = {
        "data_freshness": _healthy_rule,
        "worker": lambda _now: (RuleEvaluationResult(), []),
        "account_refresh": _healthy_rule,
        "filing_cache": _healthy_rule,
        "disk_space": _healthy_rule,
        "assistant": _healthy_rule,
    }

    with (
        closing(sqlite3.connect(diagnostics_db_path(tmp_path))) as locker,
        monkeypatch.context() as locked,
    ):
        locked.setattr(monitor, "round_timeout_seconds", 0.10)
        locked.setattr(monitor, "rule_timeout_seconds", 0.05)
        locker.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        state_locked = monitor.evaluate_once(now=t0)
        elapsed = time.monotonic() - started
        locker.rollback()

    assert state_locked is not None
    assert elapsed < 1.0
    assert state_locked.evaluation_status == "degraded"
    assert state_locked.active_issues[0].issue_code == "diagnostics_store_unavailable"
    assert monitor._pending_api_start is not None
    assert monitor._pending_worker_starts

    state_recovered = monitor.evaluate_once(now=t0 + timedelta(seconds=30))
    assert state_recovered is not None
    assert state_recovered.evaluation_status == "ok"
    api_starts = app.state.diagnostics_store.recent_service_starts(
        "api",
        now=t0 + timedelta(seconds=30),
    )
    worker_starts = app.state.diagnostics_store.recent_service_starts(
        "worker",
        now=t0 + timedelta(seconds=30),
    )
    assert len(api_starts) == 1
    assert len(worker_starts) == 1
    assert any(
        item.issue_code == "diagnostics_store_unavailable"
        for item in app.state.diagnostics_store.read_issues().issues
    )


def test_r8_cold_start_admin_reads_return_503_until_migration_completes(tmp_path: Path) -> None:
    from trading_max.diagnostics.store import (
        ADMIN_BEARER_PREFIX,
        _token_digest,
        default_diagnostics_migrations_dir,
    )

    mig_0001 = (default_diagnostics_migrations_dir() / "0001_initial.sql").read_text(
        encoding="utf-8"
    )
    db_file = diagnostics_db_path(tmp_path)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    salt_hex = "00112233445566778899aabbccddeeff"
    secret_old = "synthetic-admin-secret-older-0000000001"
    secret_new = "synthetic-admin-secret-newer-0000000002"
    token_old = f"{ADMIN_BEARER_PREFIX}000000000001.{secret_old}"
    token_new = f"{ADMIN_BEARER_PREFIX}000000000002.{secret_new}"
    with sqlite3.connect(db_file) as conn:
        conn.executescript(
            "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL);"
        )
        conn.executescript(mig_0001)
        conn.execute(
            "INSERT INTO schema_migrations(version, applied_at) "
            "VALUES ('0001_initial.sql', '2026-12-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO diagnostics_meta(id, epoch, last_evaluation_status, backup_configured, "
            "cursor_floor_seq, next_seq) VALUES (1, '00000000000000000000000000000001', 'never', 0, 0, 0)"
        )
        conn.execute(
            "INSERT INTO admin_credentials(credential_id, label, salt_hex, token_hash, created_at, revoked_at) "
            "VALUES ('adm_000000000001', 'old', ?, ?, '2026-12-01T10:00:00.000000+00:00', NULL)",
            (salt_hex, _token_digest(salt_hex, secret_old)),
        )
        conn.execute(
            "INSERT INTO admin_credentials(credential_id, label, salt_hex, token_hash, created_at, revoked_at) "
            "VALUES ('adm_000000000002', 'new', ?, ?, '2026-12-02T10:00:00.000000+00:00', NULL)",
            (salt_hex, _token_digest(salt_hex, secret_new)),
        )

    app = _make_app(tmp_path, diagnostics_enabled=False)
    client = TestClient(app, base_url="http://127.0.0.1:8421")
    for tok in (token_old, token_new):
        resp = client.get("/admin/v1/state", headers={"Authorization": f"Bearer {tok}"})
        assert resp.status_code == 503
        assert resp.json()["detail"]["code"] == "diagnostics_unavailable"

    app.state.diagnostics_store.ensure_open()

    ok_resp = client.get("/admin/v1/state", headers={"Authorization": f"Bearer {token_new}"})
    assert ok_resp.status_code == 200
    revoked_resp = client.get("/admin/v1/state", headers={"Authorization": f"Bearer {token_old}"})
    assert revoked_resp.status_code == 401
    assert revoked_resp.json()["detail"]["code"] == "admin_credential_revoked"


def test_r10_freshness_rule_does_not_acquire_product_watchlist_alert_or_store_locks(
    tmp_path: Path,
) -> None:
    import threading

    from trading_max_api.models import SecuritySearchResult

    app = create_app(
        Settings(
            data_root=tmp_path,
            api_token=_SYNTHETIC_PRODUCT_BEARER,
            diagnostics_enabled=False,
            research_enabled=True,
            alert_monitor_enabled=True,
            sector_monitor_enabled=True,
        ),
        credential_store=InMemoryCredentialStore(),
    )
    app.state.watchlist.add(
        SecuritySearchResult(
            ticker="AAPL",
            name="Apple",
            exchange="NASDAQ",
            bloomberg_ticker="AAPL US Equity",
            figi="BBG000B9XRY4",
            composite_figi="BBG000B9XRY4",
            share_class_figi="BBG001S5N8V8",
        )
    )
    now = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
    expected = app.state.diagnostics._run_freshness_rule(now)

    locks_held = threading.Event()
    release_locks = threading.Event()

    def hold_product_locks() -> None:
        with (
            app.state.watchlist._lock,
            app.state.alert_monitor.live_store._lock,
            app.state.store._manifest_lock,
            app.state.sector_monitor._lock,
        ):
            locks_held.set()
            release_locks.wait(timeout=5.0)

    holder = threading.Thread(target=hold_product_locks, daemon=True)
    holder.start()
    assert locks_held.wait(timeout=2.0)

    outcome: dict[str, Any] = {}

    def run_freshness() -> None:
        try:
            outcome["result"] = app.state.diagnostics._run_freshness_rule(now)
        except BaseException as exc:
            outcome["error"] = exc

    runner = threading.Thread(target=run_freshness, daemon=True)
    runner.start()
    runner.join(timeout=2.0)
    blocked = runner.is_alive()
    release_locks.set()
    holder.join(timeout=2.0)
    runner.join(timeout=2.0)

    assert not blocked
    assert "error" not in outcome
    assert outcome["result"] == expected


def test_r11_monitor_removes_unused_credential_store_and_sync_start() -> None:
    import inspect

    from trading_max_api.diagnostics import DiagnosticsMonitor

    assert not hasattr(DiagnosticsMonitor, "record_api_start")
    assert "credential_store" not in inspect.signature(DiagnosticsMonitor.__init__).parameters


def test_q1_assistant_branch_to_prompt_preserves_complete_run_and_avoids_false_failure(
    tmp_path: Path,
) -> None:
    import asyncio

    from pydantic_ai.conversation import Conversation
    from pydantic_ai.messages import (
        ModelRequest,
        ModelResponse,
        TextPart,
        ToolCallPart,
        ToolReturnPart,
        UserPromptPart,
    )
    from trading_max_api.agent.store import SqliteConversationStore

    app = _make_app(tmp_path)
    conv_store = SqliteConversationStore(app.state.jobs.queue.database)
    now = datetime.now(UTC)

    partial_conv = Conversation(
        messages=[
            ModelRequest(parts=[UserPromptPart(content="check AAA")], run_id="run-q1-partial"),
            ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="security_detail",
                        args={"ticker": "AAA"},
                        tool_call_id="call-q1-1",
                    )
                ],
                finish_reason="tool_call",
                run_id="run-q1-partial",
            ),
            ModelRequest(
                parts=[
                    ToolReturnPart(
                        tool_name="security_detail",
                        content="timeout",
                        tool_call_id="call-q1-1",
                        outcome="failed",
                    )
                ],
                run_id="run-q1-partial",
            ),
            ModelResponse(
                parts=[TextPart(content="partial answer")],
                finish_reason="stop",
                run_id="run-q1-partial",
            ),
        ]
    )
    asyncio.run(conv_store.save(partial_conv, scope="workspace"))
    asyncio.run(
        conv_store.branch(
            partial_conv.conversation_id,
            at=1,
            expected_revision=partial_conv.revision,
            scope="workspace",
        )
    )

    healthy_conv = Conversation(
        messages=[
            ModelRequest(parts=[UserPromptPart(content="hello")], run_id="run-q1-ok"),
            ModelResponse(
                parts=[TextPart(content="hi there")],
                finish_reason="stop",
                run_id="run-q1-ok",
            ),
        ]
    )
    asyncio.run(conv_store.save(healthy_conv, scope="workspace"))
    branched_ok = asyncio.run(
        conv_store.branch(
            healthy_conv.conversation_id,
            at=1,
            expected_revision=healthy_conv.revision,
            scope="workspace",
        )
    )
    branched_ok.messages.append(
        ModelResponse(
            parts=[TextPart(content="regenerated hi")],
            finish_reason="stop",
            run_id="run-q1-ok-regen",
        )
    )
    asyncio.run(conv_store.save(branched_ok, scope="workspace"))

    prompt_only_conv = Conversation(
        messages=[
            ModelRequest(parts=[UserPromptPart(content="draft prompt")], run_id="run-q1-draft")
        ]
    )
    asyncio.run(conv_store.save(prompt_only_conv, scope="workspace"))

    app.state.diagnostics.evaluate_once(now=now + timedelta(seconds=5))
    issues = app.state.diagnostics_store.read_issues().issues
    codes = [item.issue_code for item in issues]
    assert codes == ["assistant_tool_partial_failure"]

    interrupted_conv = Conversation(
        messages=[
            ModelRequest(parts=[UserPromptPart(content="will fail")], run_id="run-q1-interrupted"),
            ModelResponse(parts=[], finish_reason="error", run_id="run-q1-interrupted"),
        ]
    )
    asyncio.run(conv_store.save(interrupted_conv, scope="workspace"))
    app.state.diagnostics.evaluate_once(now=now + timedelta(seconds=10))
    codes_after = [item.issue_code for item in app.state.diagnostics_store.read_issues().issues]
    assert codes_after.count("assistant_tool_partial_failure") == 1
    assert codes_after.count("assistant_turn_failed") == 1


def test_q3_per_scope_missing_evidence_does_not_block_other_scopes(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    t50 = t0 + timedelta(hours=50)
    t51 = t0 + timedelta(hours=51)
    t52 = t0 + timedelta(hours=52)
    t53 = t0 + timedelta(hours=53)

    app_recover = _make_app(tmp_path / "recover")
    q_rec = app_recover.state.jobs.queue
    with q_rec.database.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
            "attempts, created_at, started_at, finished_at, cancel_requested) "
            "VALUES ('q3-a0', 'accounts', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
            (t0.isoformat(), t0.isoformat(), t0.isoformat()),
        )
    app_recover.state.diagnostics.evaluate_once(now=t0)
    with q_rec.database.transaction(immediate=True) as conn:
        conn.execute("DELETE FROM jobs WHERE job_id = 'q3-a0'")
        conn.execute(
            "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
            "attempts, created_at, started_at, finished_at, cancel_requested) "
            "VALUES ('q3-a1', 'accounts', 'on_demand', 0, '[]', 'succeeded', 1, ?, ?, ?, 0)",
            (t50.isoformat(), t50.isoformat(), t50.isoformat()),
        )
        conn.execute(
            "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
            "attempts, created_at, started_at, finished_at, cancel_requested) "
            "VALUES ('q3-c1', 'cfd', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
            (t51.isoformat(), t51.isoformat(), t51.isoformat()),
        )

    for eval_ts in (t52, t53):
        app_recover.state.diagnostics.evaluate_once(now=eval_ts)
        state = app_recover.state.diagnostics_store.read_state()
        active_pairs = {(i.issue_code, i.subject) for i in state.active_issues}
        assert ("account_refresh_failed", "refresh:accounts") not in active_pairs
        assert ("account_refresh_failed", "refresh:cfd") in active_pairs
        assert all(i.issue_code != "diagnostics_rule_failed" for i in state.active_issues)

    app_missing = _make_app(tmp_path / "missing-only-accounts")
    q_miss = app_missing.state.jobs.queue
    with q_miss.database.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
            "attempts, created_at, started_at, finished_at, cancel_requested) "
            "VALUES ('q3-m0', 'accounts', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
            (t0.isoformat(), t0.isoformat(), t0.isoformat()),
        )
    app_missing.state.diagnostics.evaluate_once(now=t0)
    with q_miss.database.transaction(immediate=True) as conn:
        conn.execute("DELETE FROM jobs WHERE job_id = 'q3-m0'")
        conn.execute(
            "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
            "attempts, created_at, started_at, finished_at, cancel_requested) "
            "VALUES ('q3-mc1', 'cfd', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
            (t51.isoformat(), t51.isoformat(), t51.isoformat()),
        )
    app_missing.state.diagnostics.evaluate_once(now=t52)
    state_miss = app_missing.state.diagnostics_store.read_state()
    assert state_miss.evaluation_status == "degraded"
    pairs_miss = {(i.issue_code, i.subject) for i in state_miss.active_issues}
    assert ("account_refresh_failed", "refresh:accounts") in pairs_miss
    assert ("account_refresh_failed", "refresh:cfd") in pairs_miss
    assert ("diagnostics_rule_failed", "rule:account_refresh.accounts") in pairs_miss
    assert ("diagnostics_rule_failed", "rule:account_refresh") not in pairs_miss
    acct_row = next(i for i in state_miss.active_issues if i.subject == "refresh:accounts")
    assert acct_row.last_confirmed_at == t0

    with q_miss.database.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
            "attempts, created_at, started_at, finished_at, cancel_requested) "
            "VALUES ('q3-m2', 'accounts', 'on_demand', 0, '[]', 'succeeded', 1, ?, ?, ?, 0)",
            (t53.isoformat(), t53.isoformat(), t53.isoformat()),
        )
    app_missing.state.diagnostics.evaluate_once(now=t53)
    state_healed = app_missing.state.diagnostics_store.read_state()
    pairs_healed = {(i.issue_code, i.subject) for i in state_healed.active_issues}
    assert ("account_refresh_failed", "refresh:accounts") not in pairs_healed
    assert ("diagnostics_rule_failed", "rule:account_refresh.accounts") not in pairs_healed
    assert ("account_refresh_failed", "refresh:cfd") in pairs_healed

    app_in_window = _make_app(tmp_path / "missing-in-window")
    q_iw = app_in_window.state.jobs.queue
    t_iw1 = t0 + timedelta(hours=1)
    t_iw2 = t0 + timedelta(hours=2)
    with q_iw.database.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
            "attempts, created_at, started_at, finished_at, cancel_requested) "
            "VALUES ('q3-iw0', 'accounts', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
            (t0.isoformat(), t0.isoformat(), t0.isoformat()),
        )
    app_in_window.state.diagnostics.evaluate_once(now=t0)
    with q_iw.database.transaction(immediate=True) as conn:
        conn.execute("DELETE FROM jobs WHERE job_id = 'q3-iw0'")
        conn.execute(
            "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
            "attempts, created_at, started_at, finished_at, cancel_requested) "
            "VALUES ('q3-iwc', 'cfd', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
            (t_iw1.isoformat(), t_iw1.isoformat(), t_iw1.isoformat()),
        )
    app_in_window.state.diagnostics.evaluate_once(now=t_iw2)
    state_iw = app_in_window.state.diagnostics_store.read_state()
    pairs_iw = {(i.issue_code, i.subject) for i in state_iw.active_issues}
    assert ("account_refresh_failed", "refresh:accounts") in pairs_iw
    assert ("account_refresh_failed", "refresh:cfd") in pairs_iw
    assert ("diagnostics_rule_failed", "rule:account_refresh.accounts") in pairs_iw


def test_q4_missing_or_incomplete_diagnostics_migrations_keep_api_up_and_return_503(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import trading_max.diagnostics.store as diag_store_mod
    from trading_max.diagnostics.store import (
        default_diagnostics_migrations_dir,
        expected_diagnostics_migrations,
    )

    real_dir = default_diagnostics_migrations_dir()
    missing_dir = tmp_path / "missing-migrations"
    incomplete_dir = tmp_path / "incomplete-migrations"
    incomplete_dir.mkdir()
    (incomplete_dir / "0001_initial.sql").write_text(
        (real_dir / "0001_initial.sql").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    with pytest.raises(FileNotFoundError):
        expected_diagnostics_migrations(missing_dir)
    with pytest.raises(FileNotFoundError):
        expected_diagnostics_migrations(incomplete_dir)

    for idx, bad_dir in enumerate((missing_dir, incomplete_dir)):
        monkeypatch.setattr(
            diag_store_mod,
            "default_diagnostics_migrations_dir",
            lambda target=bad_dir: expected_diagnostics_migrations(target) and target,
        )
        orig_expected = expected_diagnostics_migrations
        monkeypatch.setattr(
            diag_store_mod,
            "expected_diagnostics_migrations",
            lambda migrations_dir=None, target=bad_dir, fn=orig_expected: fn(
                migrations_dir if migrations_dir is not None else target
            ),
        )
        monkeypatch.setattr(
            "trading_max_api.diagnostics.expected_diagnostics_migrations",
            lambda migrations_dir=None, target=bad_dir, fn=orig_expected: fn(
                migrations_dir if migrations_dir is not None else target
            ),
        )
        app = _make_app(tmp_path / f"case-{idx}", diagnostics_enabled=False)
        with TestClient(app, base_url="http://127.0.0.1:8421") as client:
            assert client.get("/health").status_code == 200
            resp = client.get(
                "/admin/v1/state",
                headers={"Authorization": f"Bearer tmadm_000000000000.{'a' * 36}"},
            )
            assert resp.status_code == 503
            assert resp.json()["detail"]["code"] == "diagnostics_unavailable"
        degraded = app.state.diagnostics.evaluate_once(now=datetime(2026, 12, 8, 12, 0, tzinfo=UTC))
        assert degraded is not None
        assert degraded.evaluation_status == "degraded"


def test_q5_embedded_worker_lanes_share_single_start_timestamp(tmp_path: Path) -> None:
    import time

    app = create_app(
        Settings(
            data_root=tmp_path,
            api_token=_SYNTHETIC_PRODUCT_BEARER,
            embedded_worker=True,
            worker_poll_seconds=0.05,
            diagnostics_enabled=False,
        ),
        credential_store=InMemoryCredentialStore(),
    )
    try:
        deadline = time.monotonic() + 5.0
        rows: list[Any] = []
        while time.monotonic() < deadline:
            with app.state.jobs.queue.database.read() as conn:
                rows = conn.execute(
                    "SELECT worker_id, pid, started_at FROM worker_heartbeats"
                ).fetchall()
            if len(rows) >= 3:
                break
            time.sleep(0.05)
        assert len(rows) == 3
        assert len({row["started_at"] for row in rows}) == 1
        assert len({row["pid"] for row in rows}) == 1

        now = datetime.now(UTC) + timedelta(seconds=1)
        state = app.state.diagnostics.evaluate_once(now=now)
        assert state is not None
        assert all(i.issue_code != "service_restart_loop" for i in state.active_issues)
        starts = app.state.diagnostics_store.recent_service_starts("worker", now=now)
        assert len(starts) == 1
    finally:
        app.state.jobs.request_stop()
        app.state.jobs.close()
        app.state.diagnostics.close()


def test_q7_degraded_snapshot_does_not_rewait_contended_open_lock(tmp_path: Path) -> None:
    import threading
    import time
    from contextlib import suppress

    from trading_max.diagnostics import DiagnosticsUnavailableError
    from trading_max_api.diagnostics import DiagnosticsMonitor

    app = _make_app(tmp_path, diagnostics_enabled=False)
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    db_file = diagnostics_db_path(tmp_path)
    seed = DiagnosticsStore(tmp_path)
    seed.close()

    lock_held = threading.Event()
    release_lock = threading.Event()

    def hold_sqlite_exclusive() -> None:
        conn = sqlite3.connect(db_file, isolation_level=None)
        try:
            conn.execute("BEGIN EXCLUSIVE")
            lock_held.set()
            release_lock.wait(timeout=3.0)
        finally:
            conn.rollback()
            conn.close()

    sqlite_holder = threading.Thread(target=hold_sqlite_exclusive, daemon=True)
    sqlite_holder.start()
    assert lock_held.wait(timeout=2.0)

    open_entered = threading.Event()

    def slow_ensure_open() -> None:
        open_entered.set()
        with suppress(DiagnosticsUnavailableError):
            app.state.diagnostics_store.ensure_open(now=t0, deadline=time.monotonic() + 2.0)

    opener = threading.Thread(target=slow_ensure_open, daemon=True)
    opener.start()
    assert open_entered.wait(timeout=2.0)
    time.sleep(0.05)

    def release_later() -> None:
        time.sleep(0.55)
        release_lock.set()

    releaser = threading.Thread(target=release_later, daemon=True)
    releaser.start()

    monitor = DiagnosticsMonitor(
        app.state.diagnostics_store,
        settings=app.state.settings,
        store=app.state.store,
        jobs=app.state.jobs,
        assistant_database=app.state.jobs.queue.database,
        preferences=app.state.settings_repository,
        enabled=False,
        round_timeout_seconds=0.10,
        rule_timeout_seconds=0.05,
    )
    started = time.monotonic()
    degraded = monitor.evaluate_once(now=t0)
    elapsed = time.monotonic() - started

    broken_started = time.monotonic()
    app.state.diagnostics_store.mark_broken(
        TimeoutError("budget exhausted"), now=t0, close_deadline=time.monotonic()
    )
    broken_elapsed = time.monotonic() - broken_started

    releaser.join(timeout=2.0)
    sqlite_holder.join(timeout=2.0)
    opener.join(timeout=2.0)

    assert degraded is not None
    assert degraded.evaluation_status == "degraded"
    assert elapsed < 0.25
    assert broken_elapsed < 0.05


def test_q9_admin_reads_and_auth_use_unified_readonly_snapshot(tmp_path: Path) -> None:
    from trading_max.diagnostics.store import revoke_admin_credential_direct
    from trading_max_api.diagnostics import ManagedDiagnosticsStore

    assert not hasattr(ManagedDiagnosticsStore, "_cold_readonly")
    assert not hasattr(ManagedDiagnosticsStore, "_run_read")

    app = _make_app(tmp_path, diagnostics_enabled=False)
    credential_id, headers = _issue_admin_headers(app)
    app.state.diagnostics.evaluate_once(now=datetime(2026, 12, 8, 12, 0, tzinfo=UTC))

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        assert client.get("/admin/v1/state", headers=headers).status_code == 200
        assert client.get("/admin/v1/issues", headers=headers).status_code == 200

        assert revoke_admin_credential_direct(tmp_path, credential_id=credential_id) == "revoked"
        revoked = client.get("/admin/v1/state", headers=headers)
        assert revoked.status_code == 401
        assert revoked.json()["detail"]["code"] == "admin_credential_revoked"


def test_v1_post_gap_first_reconfirmation_delivers_incremental_update_once(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    queue = app.state.jobs.queue
    t0 = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    t52 = t0 + timedelta(hours=52)
    t53 = t0 + timedelta(hours=53)

    with queue.database.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
            "attempts, created_at, started_at, finished_at, cancel_requested) "
            "VALUES ('v1-j0', 'accounts', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
            (t0.isoformat(), t0.isoformat(), t0.isoformat()),
        )
    app.state.diagnostics.evaluate_once(now=t0)

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        page0 = client.get("/admin/v1/issues", headers=headers).json()
        acct0 = [i for i in page0["issues"] if i["subject"] == "refresh:accounts"]
        assert len(acct0) == 1
        first_event_id = acct0[0]["eventId"]
        assert datetime.fromisoformat(acct0[0]["lastConfirmedAt"]) == t0
        cursor0 = page0["nextCursor"]

        app.state.diagnostics.evaluate_once(now=t52)
        app.state.diagnostics.evaluate_once(now=t52 + timedelta(seconds=30))
        page_gap = client.get(
            "/admin/v1/issues", params={"cursor": cursor0}, headers=headers
        ).json()
        gap_codes = [i["issueCode"] for i in page_gap["issues"]]
        assert "diagnostics_monitoring_gap" in gap_codes
        assert all(i["eventId"] != first_event_id for i in page_gap["issues"])
        cursor_gap = page_gap["nextCursor"]

        state52 = client.get("/admin/v1/state", headers=headers).json()
        acct52 = [i for i in state52["activeIssues"] if i["subject"] == "refresh:accounts"]
        assert len(acct52) == 1
        assert acct52[0]["eventId"] == first_event_id
        assert datetime.fromisoformat(acct52[0]["lastConfirmedAt"]) == t0

        with queue.database.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
                "attempts, created_at, started_at, finished_at, cancel_requested) "
                "VALUES ('v1-j1', 'accounts', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
                (t53.isoformat(), t53.isoformat(), t53.isoformat()),
            )
        app.state.diagnostics.evaluate_once(now=t53)

        state53 = client.get("/admin/v1/state", headers=headers).json()
        acct53_state = [i for i in state53["activeIssues"] if i["subject"] == "refresh:accounts"]
        assert len(acct53_state) == 1
        assert acct53_state[0]["eventId"] == first_event_id
        assert datetime.fromisoformat(acct53_state[0]["lastConfirmedAt"]) == t53

        page53 = client.get(
            "/admin/v1/issues", params={"cursor": cursor_gap}, headers=headers
        ).json()
        acct53_delta = [i for i in page53["issues"] if i["subject"] == "refresh:accounts"]
        assert len(acct53_delta) == 1
        assert acct53_delta[0]["eventId"] == first_event_id
        assert acct53_delta[0]["status"] == "active"
        assert datetime.fromisoformat(acct53_delta[0]["lastConfirmedAt"]) == t53
        cursor53 = page53["nextCursor"]
        assert cursor53 != cursor_gap

        app.state.diagnostics.evaluate_once(now=t53 + timedelta(seconds=30))
        with queue.database.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
                "attempts, created_at, started_at, finished_at, cancel_requested) "
                "VALUES ('v1-j2', 'accounts', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
                (
                    (t53 + timedelta(seconds=60)).isoformat(),
                    (t53 + timedelta(seconds=60)).isoformat(),
                    (t53 + timedelta(seconds=60)).isoformat(),
                ),
            )
        app.state.diagnostics.evaluate_once(now=t53 + timedelta(seconds=60))
        page_steady = client.get(
            "/admin/v1/issues", params={"cursor": cursor53}, headers=headers
        ).json()
        assert page_steady["issues"] == []
        assert page_steady["nextCursor"] == cursor53


def test_v3_short_lived_enabled_api_records_starts_eagerly_and_retries_idempotently(
    tmp_path: Path,
) -> None:
    import threading

    from trading_max.diagnostics.contracts import RuleEvaluationResult
    from trading_max.diagnostics.rules import evaluate_service_restarts_rule
    from trading_max_api.diagnostics import DiagnosticsMonitor

    short_root = tmp_path / "short-lived"
    release_freshness = threading.Event()
    try:
        for _ in range(3):
            app = create_app(
                Settings(
                    data_root=short_root,
                    api_token=_SYNTHETIC_PRODUCT_BEARER,
                    diagnostics_enabled=True,
                    diagnostics_interval_seconds=30.0,
                ),
                credential_store=InMemoryCredentialStore(),
            )
            app.state.diagnostics.rule_overrides["data_freshness"] = lambda _now: (
                release_freshness.wait(timeout=5.0),
                RuleEvaluationResult(succeeded=True),
            )[1]
            with TestClient(app, base_url="http://127.0.0.1:8421") as client:
                assert client.get("/health").status_code == 200
    finally:
        release_freshness.set()

    check_store = DiagnosticsStore(short_root)
    try:
        now_check = datetime.now(UTC) + timedelta(seconds=5)
        recorded_starts = check_store.recent_service_starts("api", now=now_check)
        assert len(recorded_starts) == 3
        restart_eval = evaluate_service_restarts_rule(check_store, now=now_check, services=("api",))
        assert any(
            seg.issue_code == "service_restart_loop" and seg.subject == "service:api"
            for seg in restart_eval.segments
        )
    finally:
        check_store.close()

    retry_root = tmp_path / "locked-retry"
    seed_store = DiagnosticsStore(retry_root)
    seed_store.close()
    app_retry = _make_app(retry_root, diagnostics_enabled=False)
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    monitor = DiagnosticsMonitor(
        app_retry.state.diagnostics_store,
        settings=app_retry.state.settings,
        store=app_retry.state.store,
        jobs=app_retry.state.jobs,
        assistant_database=app_retry.state.jobs.queue.database,
        preferences=app_retry.state.settings_repository,
        enabled=True,
        interval_seconds=30.0,
        round_timeout_seconds=0.10,
        rule_timeout_seconds=0.05,
    )
    locker = sqlite3.connect(diagnostics_db_path(retry_root), isolation_level=None)
    locker.execute("BEGIN EXCLUSIVE")
    try:
        monitor.schedule_api_start(started_at=t0)
        recorder = monitor._start_recorder_thread
        if recorder is not None:
            recorder.join(timeout=2.0)
            assert not recorder.is_alive()
        assert monitor._pending_api_start is not None
    finally:
        locker.execute("ROLLBACK")
        locker.close()

    assert monitor.evaluate_once(now=t0 + timedelta(seconds=30)) is not None
    monitor.schedule_api_start(started_at=t0)
    assert monitor.close(timeout=2.0)
    assert (
        len(
            app_retry.state.diagnostics_store.recent_service_starts(
                "api", now=t0 + timedelta(seconds=30)
            )
        )
        == 1
    )


def _reduce_http_issues(
    initial: dict[str, dict[str, object]],
    updates: list[dict[str, object]],
) -> dict[str, dict[str, object]]:
    reduced = dict(initial)
    for item in updates:
        event_id = str(item["eventId"])
        if item["status"] == "merged":
            reduced.pop(event_id, None)
        else:
            reduced[event_id] = item
    return reduced


def test_w1_http_late_start_merges_overlapping_restart_events_for_incremental_and_fresh_clients(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    store = app.state.diagnostics_store.ensure_open()
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    for offset in (0, 2, 4, 11):
        store.record_service_start(
            "worker",
            started_at=t0 + timedelta(minutes=offset),
            pid=9100 + offset,
            worker_id="w-http-w1",
        )

    t1130 = t0 + timedelta(minutes=11, seconds=30)
    app.state.diagnostics.evaluate_once(now=t1130)

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        page_1130 = client.get("/admin/v1/issues", headers=headers).json()
        restarts_1130 = [
            item for item in page_1130["issues"] if item["issueCode"] == "service_restart_loop"
        ]
        assert len(restarts_1130) == 2
        e1_id = restarts_1130[0]["eventId"]
        e2_id = restarts_1130[1]["eventId"]
        assert restarts_1130[0]["status"] == "resolved"
        assert datetime.fromisoformat(restarts_1130[0]["firstSeenAt"]) == t0 + timedelta(minutes=4)
        assert datetime.fromisoformat(restarts_1130[0]["resolvedAt"]) == t0 + timedelta(minutes=10)
        assert restarts_1130[1]["status"] == "active"
        assert datetime.fromisoformat(restarts_1130[1]["firstSeenAt"]) == t0 + timedelta(minutes=11)
        cursor_1130 = page_1130["nextCursor"]
        ovh_history = _reduce_http_issues({}, restarts_1130)

        store.record_service_start(
            "worker",
            started_at=t0 + timedelta(minutes=7),
            pid=9107,
            worker_id="w-http-w1",
        )
        t1145 = t0 + timedelta(minutes=11, seconds=45)
        app.state.diagnostics.evaluate_once(now=t1145)

        state_1145 = client.get("/admin/v1/state", headers=headers).json()
        active_1145 = [
            item
            for item in state_1145["activeIssues"]
            if item["issueCode"] == "service_restart_loop"
        ]
        assert len(active_1145) == 1
        assert active_1145[0]["eventId"] == e1_id
        assert active_1145[0]["status"] == "active"
        assert datetime.fromisoformat(active_1145[0]["firstSeenAt"]) == t0 + timedelta(minutes=4)
        assert active_1145[0]["mergedIntoEventId"] is None

        delta_1145 = client.get(
            "/admin/v1/issues", params={"cursor": cursor_1130}, headers=headers
        ).json()
        restarts_delta_1145 = [
            item for item in delta_1145["issues"] if item["issueCode"] == "service_restart_loop"
        ]
        assert [item["eventId"] for item in restarts_delta_1145] == [e2_id, e1_id]
        assert restarts_delta_1145[0]["status"] == "merged"
        assert restarts_delta_1145[0]["mergedIntoEventId"] == e1_id
        assert restarts_delta_1145[1]["status"] == "active"
        assert restarts_delta_1145[1]["mergedIntoEventId"] is None
        ovh_history = _reduce_http_issues(ovh_history, restarts_delta_1145)
        assert list(ovh_history) == [e1_id]
        cursor_1145 = delta_1145["nextCursor"]

        t15 = t0 + timedelta(minutes=15)
        app.state.diagnostics.evaluate_once(now=t15)

        state_15 = client.get("/admin/v1/state", headers=headers).json()
        assert [
            item for item in state_15["activeIssues"] if item["issueCode"] == "service_restart_loop"
        ] == []

        delta_15 = client.get(
            "/admin/v1/issues", params={"cursor": cursor_1145}, headers=headers
        ).json()
        restarts_delta_15 = [
            item for item in delta_15["issues"] if item["issueCode"] == "service_restart_loop"
        ]
        assert len(restarts_delta_15) == 1
        assert restarts_delta_15[0]["eventId"] == e1_id
        assert restarts_delta_15[0]["status"] == "resolved"
        ovh_history = _reduce_http_issues(ovh_history, restarts_delta_15)

        fresh_page = client.get("/admin/v1/issues", headers=headers).json()
        fresh_restarts = [
            item for item in fresh_page["issues"] if item["issueCode"] == "service_restart_loop"
        ]
        ovh_fresh = _reduce_http_issues({}, fresh_restarts)

        for reconstructed in (ovh_history, ovh_fresh):
            assert list(reconstructed) == [e1_id]
            surviving = reconstructed[e1_id]
            assert surviving["status"] == "resolved"
            assert datetime.fromisoformat(str(surviving["firstSeenAt"])) == t0 + timedelta(
                minutes=4
            )
            assert datetime.fromisoformat(str(surviving["resolvedAt"])) == t0 + timedelta(
                minutes=14
            )
            assert surviving["mergedIntoEventId"] is None


def test_w2_post_gap_first_reconfirmation_delivers_after_90d_gap_pruning(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    queue = app.state.jobs.queue
    t0 = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    t52 = t0 + timedelta(hours=52)

    with queue.database.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
            "attempts, created_at, started_at, finished_at, cancel_requested) "
            "VALUES ('w2-j0', 'accounts', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
            (t0.isoformat(), t0.isoformat(), t0.isoformat()),
        )
    app.state.diagnostics.evaluate_once(now=t0)

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        page0 = client.get("/admin/v1/issues", headers=headers).json()
        acct0 = [i for i in page0["issues"] if i["subject"] == "refresh:accounts"]
        assert len(acct0) == 1
        first_event_id = acct0[0]["eventId"]
        cursor = page0["nextCursor"]

        app.state.diagnostics.evaluate_once(now=t52)
        gap_resp = client.get("/admin/v1/issues", params={"cursor": cursor}, headers=headers)
        assert gap_resp.status_code == 200
        gap_body = gap_resp.json()
        assert any(i["issueCode"] == "diagnostics_monitoring_gap" for i in gap_body["issues"])
        assert all(i["eventId"] != first_event_id for i in gap_body["issues"])
        cursor = gap_body["nextCursor"]

        current = t52
        for _ in range(91):
            current += timedelta(days=1)
            app.state.diagnostics.evaluate_once(now=current)
            poll = client.get("/admin/v1/issues", params={"cursor": cursor}, headers=headers)
            assert poll.status_code == 200
            cursor = poll.json()["nextCursor"]

        with sqlite3.connect(diagnostics_db_path(tmp_path)) as conn:
            gap_rows = conn.execute(
                "SELECT COUNT(*) FROM diagnostic_issues "
                "WHERE issue_code = 'diagnostics_monitoring_gap'"
            ).fetchone()[0]
            meta_row = conn.execute(
                "SELECT last_gap_seq, cursor_floor_seq FROM diagnostics_meta WHERE id = 1"
            ).fetchone()
        assert gap_rows == 0
        assert meta_row[0] > 0
        assert meta_row[1] >= meta_row[0]

        t_reconfirm = current + timedelta(hours=1)
        with queue.database.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
                "attempts, created_at, started_at, finished_at, cancel_requested) "
                "VALUES ('w2-j1', 'accounts', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
                (t_reconfirm.isoformat(), t_reconfirm.isoformat(), t_reconfirm.isoformat()),
            )
        app.state.diagnostics.evaluate_once(now=t_reconfirm)

        state_after = client.get("/admin/v1/state", headers=headers).json()
        acct_state = [i for i in state_after["activeIssues"] if i["subject"] == "refresh:accounts"]
        assert len(acct_state) == 1
        assert acct_state[0]["eventId"] == first_event_id
        assert datetime.fromisoformat(acct_state[0]["lastConfirmedAt"]) == t_reconfirm

        reconfirm_resp = client.get("/admin/v1/issues", params={"cursor": cursor}, headers=headers)
        assert reconfirm_resp.status_code == 200
        reconfirm_body = reconfirm_resp.json()
        acct_delta = [i for i in reconfirm_body["issues"] if i["subject"] == "refresh:accounts"]
        assert len(acct_delta) == 1
        assert acct_delta[0]["eventId"] == first_event_id
        assert acct_delta[0]["status"] == "active"
        assert datetime.fromisoformat(acct_delta[0]["lastConfirmedAt"]) == t_reconfirm
        next_cursor = reconfirm_body["nextCursor"]
        assert next_cursor != cursor

        t_steady = t_reconfirm + timedelta(seconds=60)
        with queue.database.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
                "attempts, created_at, started_at, finished_at, cancel_requested) "
                "VALUES ('w2-j2', 'accounts', 'on_demand', 0, '[]', 'failed', 1, ?, ?, ?, 0)",
                (t_steady.isoformat(), t_steady.isoformat(), t_steady.isoformat()),
            )
        app.state.diagnostics.evaluate_once(now=t_steady)
        steady_resp = client.get(
            "/admin/v1/issues", params={"cursor": next_cursor}, headers=headers
        )
        assert steady_resp.status_code == 200
        assert steady_resp.json()["issues"] == []
        assert steady_resp.json()["nextCursor"] == next_cursor


def test_w2_migration_0003_backfills_last_gap_seq_from_existing_gap_row(tmp_path: Path) -> None:
    from trading_max.diagnostics.contracts import ObservedIssue, RuleEvaluationResult
    from trading_max.diagnostics.store import default_diagnostics_migrations_dir

    migrations_dir = default_diagnostics_migrations_dir()
    mig_0001 = (migrations_dir / "0001_initial.sql").read_text(encoding="utf-8")
    mig_0002 = (migrations_dir / "0002_single_active_admin_credential.sql").read_text(
        encoding="utf-8"
    )
    db_file = diagnostics_db_path(tmp_path)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    t52 = t0 + timedelta(hours=52)
    with sqlite3.connect(db_file) as conn:
        conn.executescript(
            "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL);"
        )
        conn.executescript(mig_0001)
        conn.executescript(mig_0002)
        conn.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES "
            "('0001_initial.sql', '2026-12-01T00:00:00Z'), "
            "('0002_single_active_admin_credential.sql', '2026-12-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO diagnostics_meta(id, epoch, last_evaluated_at, last_evaluation_status, "
            "backup_configured, cursor_floor_seq, next_seq) "
            "VALUES (1, '00000000000000000000000000000002', ?, 'ok', 0, 0, 2)",
            (t52.isoformat(timespec="microseconds"),),
        )
        conn.execute(
            "INSERT INTO diagnostic_issues(event_id, dedup_key, rule_name, issue_code, subject, "
            "impact, status, first_seen_at, last_confirmed_at, resolved_at, update_seq) VALUES "
            "('evt_000000000000000000000001', 'account_refresh_failed:refresh:accounts', "
            "'account_refresh', 'account_refresh_failed', 'refresh:accounts', 'degraded', "
            "'active', ?, ?, NULL, 1), "
            "('evt_000000000000000000000002', 'diagnostics_monitoring_gap:monitor:diagnostics', "
            "'diagnostics_evaluator', 'diagnostics_monitoring_gap', 'monitor:diagnostics', "
            "'degraded', 'resolved', ?, ?, ?, 2)",
            (
                t0.isoformat(timespec="microseconds"),
                t0.isoformat(timespec="microseconds"),
                t0.isoformat(timespec="microseconds"),
                t52.isoformat(timespec="microseconds"),
                t52.isoformat(timespec="microseconds"),
            ),
        )

    store = DiagnosticsStore(tmp_path)
    try:
        cursor_at_gap = store.read_issues().next_cursor
        with sqlite3.connect(db_file) as conn:
            assert (
                conn.execute("SELECT last_gap_seq FROM diagnostics_meta WHERE id = 1").fetchone()[0]
                == 2
            )

        t_after_prune = t52 + timedelta(days=91)
        store.reconcile_rules(
            rule_results={
                "account_refresh": RuleEvaluationResult(
                    succeeded=True,
                    active=(
                        ObservedIssue(
                            issue_code="account_refresh_failed",
                            subject="refresh:accounts",
                            impact="degraded",
                            observed_at=t_after_prune,
                        ),
                    ),
                )
            },
            now=t_after_prune,
        )
        delta = store.read_issues(cursor=cursor_at_gap)
        assert len(delta.issues) == 1
        assert delta.issues[0].event_id == "evt_000000000000000000000001"
        assert delta.issues[0].last_confirmed_at == t_after_prune
    finally:
        store.close()


def test_cache_monitor_reports_after_eviction_and_keeps_confirmed_issue_on_unsafe_path(tmp_path):
    app = _make_app(tmp_path, diagnostics_enabled=False)
    root = tmp_path / "research-cache"
    cache = root / "disclosures"
    cache.mkdir(parents=True, exist_ok=True)
    entry = cache / ("a" * 64 + ".parsed.json")
    with entry.open("wb") as stream:
        stream.truncate(64_000_001)
    t = datetime(2026, 12, 12, tzinfo=UTC)

    def observed(step):
        app.state.diagnostics.evaluate_once(now=t + timedelta(minutes=step))
        state = app.state.diagnostics_store.read_state()
        return {
            v.issue_code: v
            for v in state.active_issues
            if v.subject in ("storage:filings", "rule:filing_cache")
        }

    key = "disk_space_low"
    first = observed(0)[key]
    assert first.subject == "storage:filings"
    assert entry.stat().st_size == 64_000_001
    other = tmp_path / "detached"
    root.rename(other)
    root.symlink_to(other, target_is_directory=True)
    gap = observed(1)
    assert gap[key].event_id == first.event_id
    assert gap["diagnostics_rule_failed"].subject == "rule:filing_cache"
    root.unlink()
    other.rename(root)
    entry.write_text("small")
    document = cache / ("b" * 64 + ".html")
    with document.open("wb") as stream:
        stream.truncate(64_000_001)
    assert key not in observed(2)
    assert not document.exists()
    assert entry.read_text() == "small"


def test_freshness_uses_parallel_budget_and_reserves_restart_time(tmp_path: Path) -> None:
    monitor = _make_app(tmp_path, diagnostics_enabled=False).state.diagnostics
    start = monitor._monotonic()
    end = start + monitor.round_timeout_seconds
    results = monitor._run_batch_bounded(
        {"data_freshness": float, "backup": float}, round_deadline=end, respect_stop=False
    )
    assert results is not None
    assert results["data_freshness"][0] == end - monitor.rule_timeout_seconds
    assert results["backup"][0] < results["data_freshness"][0]


def test_only_first_scheduled_diagnostics_round_can_use_cold_budget(tmp_path, monkeypatch):
    monitor = _make_app(tmp_path).state.diagnostics
    limits = []
    start = monitor._monotonic()
    monkeypatch.setattr(monitor, "_monotonic", lambda: start)

    def capture(tasks, *, round_deadline, respect_stop):
        limits.append(round(round_deadline - start, 2))

    monkeypatch.setattr(monitor, "_run_batch_bounded", capture)
    monitor.evaluate_once(respect_stop=False)
    monitor.evaluate_once(respect_stop=True)
    monitor._initial_round.set()
    monitor.evaluate_once(respect_stop=True)
    assert limits == [24, 45, 24]


def _write_web_runtime(
    data_root: Path,
    *,
    now: datetime,
    host_guard: str | None = "ok",
    status: str = "running",
    pid: int | None = None,
    include_host_guard: bool = True,
) -> Path:
    import os
    import socket

    path = data_root / "runtime" / "web-runtime.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "schema": 1,
        "status": status,
        "pid": os.getpid() if pid is None else pid,
        "host": socket.gethostname(),
        "started_at": (now - timedelta(minutes=2)).isoformat().replace("+00:00", "Z"),
        "last_seen_at": now.isoformat().replace("+00:00", "Z"),
        "version": "1.97.86",
        "git_commit": "a" * 40,
        "build_time": "2026-12-15T00:00:00Z",
        "build_id": "synthetic-web-build",
    }
    if include_host_guard:
        record["host_guard"] = host_guard
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _seed_ready_hub(
    research_root: Path,
    data_root: Path,
    typed_fixture,
    *,
    monkeypatch,
    api_sqlite_info,
    worker_sqlite_info,
) -> tuple[Any, dict[str, str]]:
    from trading_max.infrastructure import sqlite_version
    from trading_max_api import app as app_module
    from trading_max_api.artifacts import ArtifactStore
    from trading_max_api.routes import system as system_routes

    ArtifactStore(data_root)
    typed_fixture(research_root, ArtifactStore(data_root))
    monkeypatch.setattr(sqlite_version, "get_sqlite_runtime_info", lambda: api_sqlite_info)
    monkeypatch.setattr(app_module, "get_sqlite_runtime_info", lambda: api_sqlite_info)
    monkeypatch.setattr(system_routes, "get_sqlite_runtime_info", lambda: api_sqlite_info)
    app = _make_app(data_root, diagnostics_enabled=False)
    queue = app.state.jobs.queue
    queue.register_worker(
        "synthetic-worker-main",
        worker_version="durable-worker-v1",
        pid=4321,
        sqlite_info=worker_sqlite_info,
    )
    queue.heartbeat_worker("synthetic-worker-main", status="idle")
    _, headers = _issue_admin_headers(app)
    app.state.diagnostics.evaluate_once(now=datetime.now(UTC))
    return app, headers


def test_obs4_host_guard_injection_unknown_and_recovery_keep_ready_unchanged(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    from trading_max.infrastructure.sqlite_version import evaluate_sqlite_version

    safe_sqlite = evaluate_sqlite_version("3.53.1", "2026-04-09 00:00:00 synthetic-safe")
    data_root = tmp_path / "runtime"
    app, headers = _seed_ready_hub(
        research_root,
        data_root,
        typed_fixture,
        monkeypatch=monkeypatch,
        api_sqlite_info=safe_sqlite,
        worker_sqlite_info=safe_sqlite,
    )
    now = datetime.now(UTC)

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        initial = client.get("/admin/v1/state", headers=headers).json()
        assert initial["runtimeSafety"] == {
            "hostGuard": "unknown",
            "apiSqlite": "ok",
            "workerSqlite": "ok",
        }
        assert client.get("/ready").json()["status"] == "ready"

        _write_web_runtime(data_root, now=now, host_guard="degraded")
        degraded = client.get("/admin/v1/state", headers=headers).json()
        assert degraded["runtimeSafety"] == {
            "hostGuard": "degraded",
            "apiSqlite": "ok",
            "workerSqlite": "ok",
        }
        assert client.get("/ready").json()["status"] == "ready"

        _write_web_runtime(data_root, now=now, host_guard="ok")
        recovered = client.get("/admin/v1/state", headers=headers).json()
        assert recovered["runtimeSafety"] == {
            "hostGuard": "ok",
            "apiSqlite": "ok",
            "workerSqlite": "ok",
        }

        _write_web_runtime(data_root, now=now, host_guard="ok", status="stopped")
        assert (
            client.get("/admin/v1/state", headers=headers).json()["runtimeSafety"]["hostGuard"]
            == "unknown"
        )

        _write_web_runtime(data_root, now=now - timedelta(seconds=180), host_guard="ok")
        assert (
            client.get("/admin/v1/state", headers=headers).json()["runtimeSafety"]["hostGuard"]
            == "unknown"
        )

        _write_web_runtime(data_root, now=now, host_guard="ok", pid=2_000_000_001)
        assert (
            client.get("/admin/v1/state", headers=headers).json()["runtimeSafety"]["hostGuard"]
            == "unknown"
        )

        path = _write_web_runtime(data_root, now=now, include_host_guard=False)
        assert (
            client.get("/admin/v1/state", headers=headers).json()["runtimeSafety"]["hostGuard"]
            == "unknown"
        )

        path.write_text("{corrupt", encoding="utf-8")
        assert (
            client.get("/admin/v1/state", headers=headers).json()["runtimeSafety"]["hostGuard"]
            == "unknown"
        )

        outside = tmp_path / "outside.json"
        outside.write_text(json.dumps({"schema": 1, "host_guard": "ok"}), encoding="utf-8")
        path.unlink()
        path.symlink_to(outside)
        assert (
            client.get("/admin/v1/state", headers=headers).json()["runtimeSafety"]["hostGuard"]
            == "unknown"
        )


def test_obs4_api_sqlite_injection_unknown_and_recovery_keep_ready_unchanged(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    from trading_max.infrastructure import sqlite_version
    from trading_max.infrastructure.sqlite_version import evaluate_sqlite_version
    from trading_max_api.routes import system as system_routes

    safe_sqlite = evaluate_sqlite_version("3.53.1", "2026-04-09 00:00:00 synthetic-safe")
    backport_sqlite = evaluate_sqlite_version(
        "3.50.7",
        "2026-03-05 01:44:06 c7facf7ac58d2cdac619a2da838c5fd5c5270f52b3458c7881b5a4fca1ca4791",
    )
    affected_sqlite = evaluate_sqlite_version("3.50.4", "2025-07-30 19:33:53 synthetic-affected")
    unparsable_sqlite = evaluate_sqlite_version("not-a-version", "2026-04-09 00:00:00 synthetic")

    data_root = tmp_path / "runtime"
    app, headers = _seed_ready_hub(
        research_root,
        data_root,
        typed_fixture,
        monkeypatch=monkeypatch,
        api_sqlite_info=affected_sqlite,
        worker_sqlite_info=safe_sqlite,
    )
    _write_web_runtime(data_root, now=datetime.now(UTC), host_guard="ok")

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        degraded = client.get("/admin/v1/state", headers=headers).json()
        assert degraded["runtimeSafety"] == {
            "hostGuard": "ok",
            "apiSqlite": "degraded",
            "workerSqlite": "ok",
        }
        ready = client.get("/ready")
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"
        assert ready.json()["sqlite"]["status"] == "affected"

        monkeypatch.setattr(sqlite_version, "get_sqlite_runtime_info", lambda: unparsable_sqlite)
        monkeypatch.setattr(system_routes, "get_sqlite_runtime_info", lambda: unparsable_sqlite)
        assert client.get("/admin/v1/state", headers=headers).json()["runtimeSafety"] == {
            "hostGuard": "ok",
            "apiSqlite": "unknown",
            "workerSqlite": "ok",
        }
        assert client.get("/ready").json()["status"] == "ready"

        monkeypatch.setattr(sqlite_version, "get_sqlite_runtime_info", lambda: backport_sqlite)
        monkeypatch.setattr(system_routes, "get_sqlite_runtime_info", lambda: backport_sqlite)
        assert client.get("/admin/v1/state", headers=headers).json()["runtimeSafety"] == {
            "hostGuard": "ok",
            "apiSqlite": "ok",
            "workerSqlite": "ok",
        }

        monkeypatch.setattr(sqlite_version, "get_sqlite_runtime_info", lambda: safe_sqlite)
        monkeypatch.setattr(system_routes, "get_sqlite_runtime_info", lambda: safe_sqlite)
        assert client.get("/admin/v1/state", headers=headers).json()["runtimeSafety"] == {
            "hostGuard": "ok",
            "apiSqlite": "ok",
            "workerSqlite": "ok",
        }


def test_obs4_worker_sqlite_injection_unknown_and_recovery_keep_ready_unchanged(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    from trading_max.infrastructure.sqlite_version import evaluate_sqlite_version

    safe_sqlite = evaluate_sqlite_version("3.53.1", "2026-04-09 00:00:00 synthetic-safe")
    affected_sqlite = evaluate_sqlite_version("3.50.4", "2025-07-30 19:33:53 synthetic-affected")

    data_root = tmp_path / "runtime"
    app, headers = _seed_ready_hub(
        research_root,
        data_root,
        typed_fixture,
        monkeypatch=monkeypatch,
        api_sqlite_info=safe_sqlite,
        worker_sqlite_info=affected_sqlite,
    )
    _write_web_runtime(data_root, now=datetime.now(UTC), host_guard="ok")

    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        degraded = client.get("/admin/v1/state", headers=headers).json()
        assert degraded["runtimeSafety"] == {
            "hostGuard": "ok",
            "apiSqlite": "ok",
            "workerSqlite": "degraded",
        }
        ready = client.get("/ready")
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"
        assert ready.json()["worker"]["sqlite"]["status"] == "affected"

        queue = app.state.jobs.queue
        queue.register_worker(
            "synthetic-worker-main",
            worker_version="durable-worker-v1",
            pid=4322,
            sqlite_info=safe_sqlite,
        )
        queue.heartbeat_worker("synthetic-worker-main", status="idle")
        recovered = client.get("/admin/v1/state", headers=headers).json()
        assert recovered["runtimeSafety"] == {
            "hostGuard": "ok",
            "apiSqlite": "ok",
            "workerSqlite": "ok",
        }

        state_file = data_root / "runtime" / "worker-sqlite.json"
        state_file.write_text("{corrupt", encoding="utf-8")
        assert client.get("/admin/v1/state", headers=headers).json()["runtimeSafety"] == {
            "hostGuard": "ok",
            "apiSqlite": "ok",
            "workerSqlite": "unknown",
        }

        state_file.unlink()
        assert client.get("/admin/v1/state", headers=headers).json()["runtimeSafety"] == {
            "hostGuard": "ok",
            "apiSqlite": "ok",
            "workerSqlite": "unknown",
        }

        queue.register_worker(
            "synthetic-worker-main",
            worker_version="durable-worker-v1",
            pid=4323,
            sqlite_info=safe_sqlite,
        )
        queue.heartbeat_worker("synthetic-worker-main", status="idle")
        assert (
            client.get("/admin/v1/state", headers=headers).json()["runtimeSafety"]["workerSqlite"]
            == "ok"
        )

        queue.unregister_worker("synthetic-worker-main")
        assert (
            client.get("/admin/v1/state", headers=headers).json()["runtimeSafety"]["workerSqlite"]
            == "unknown"
        )


def test_obs4_worker_heartbeat_timestamp_overflow_returns_unknown(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    from trading_max.infrastructure.sqlite_version import evaluate_sqlite_version

    safe_sqlite = evaluate_sqlite_version("3.53.1", "2026-04-09 00:00:00 synthetic-safe")
    data_root = tmp_path / "runtime"
    app, headers = _seed_ready_hub(
        research_root,
        data_root,
        typed_fixture,
        monkeypatch=monkeypatch,
        api_sqlite_info=safe_sqlite,
        worker_sqlite_info=safe_sqlite,
    )
    with app.state.jobs.queue.database.transaction(immediate=True) as conn:
        conn.execute(
            "UPDATE worker_heartbeats SET last_seen_at = ? WHERE worker_id = ?",
            ("0001-01-01T00:00:00+01:00", "synthetic-worker-main"),
        )
    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        response = client.get("/admin/v1/state", headers=headers)
        assert response.status_code == 200
        assert response.json()["runtimeSafety"]["workerSqlite"] == "unknown"


def _patch_diagnostics_clock(monkeypatch: pytest.MonkeyPatch, clock: Any) -> None:
    import time as real_time
    from types import SimpleNamespace

    from trading_max.diagnostics import store as store_module
    from trading_max.infrastructure import sqlite as sqlite_module
    from trading_max_api import diagnostics as diagnostics_module

    monkeypatch.setattr(diagnostics_module, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(store_module, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(
        sqlite_module, "time", SimpleNamespace(monotonic=clock, sleep=real_time.sleep)
    )


def _make_controlled_monitor(
    app: Any,
    *,
    monotonic: Any,
    round_timeout_seconds: float = 0.30,
    rule_timeout_seconds: float = 0.12,
    backup_policy_provider: Any = None,
    rule_overrides: dict[str, Any] | None = None,
) -> Any:
    from trading_max_api.diagnostics import DiagnosticsMonitor

    overrides: dict[str, Any] = {
        "data_freshness": _healthy_rule,
        "worker": lambda _now: (RuleEvaluationResult(), []),
        "account_refresh": _healthy_rule,
        "filing_cache": _healthy_rule,
        "disk_space": _healthy_rule,
        "assistant": _healthy_rule,
        "service_restarts": _healthy_rule,
    }
    if rule_overrides:
        overrides.update(rule_overrides)
    overrides = {key: value for key, value in overrides.items() if value is not None}
    return DiagnosticsMonitor(
        app.state.diagnostics_store,
        settings=app.state.settings,
        store=app.state.store,
        jobs=app.state.jobs,
        assistant_database=app.state.jobs.queue.database,
        preferences=app.state.settings_repository,
        enabled=False,
        interval_seconds=1.0,
        round_timeout_seconds=round_timeout_seconds,
        rule_timeout_seconds=rule_timeout_seconds,
        monotonic=monotonic,
        backup_policy_provider=backup_policy_provider,
        rule_overrides=overrides,
    )


def test_diag1_round_timeout_before_write_preserves_healthy_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging
    import threading

    app = _make_app(tmp_path)
    diagnostics_store = app.state.diagnostics_store
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    t1 = t0 + timedelta(seconds=30)
    t2 = t1 + timedelta(seconds=30)
    evaluator = threading.current_thread()
    finished: set[threading.Thread] = set()
    now_mono = [0.0]
    inject_write_delay = [False]

    def current_clock() -> float:
        return now_mono[0]

    def monitor_clock() -> float:
        current = threading.current_thread()
        if current is not evaluator:
            finished.add(current)
            return now_mono[0]
        if inject_write_delay[0] and len(finished) >= 8:
            now_mono[0] = 0.52
        return now_mono[0]

    _patch_diagnostics_clock(monkeypatch, current_clock)
    diagnostics_store.ensure_open(now=t0)
    monitor = _make_controlled_monitor(app, monotonic=monitor_clock)

    try:
        seed_state = monitor.evaluate_once(now=t0)
        assert seed_state is not None
        assert seed_state.evaluation_status == "ok"
        assert seed_state.evaluated_at == t0

        reconcile_calls = 0
        read_calls = 0
        original_reconcile = diagnostics_store.reconcile_rules
        original_read_state = diagnostics_store.read_state

        def counted_reconcile(*args: Any, **kwargs: Any) -> datetime:
            nonlocal reconcile_calls
            reconcile_calls += 1
            return original_reconcile(*args, **kwargs)

        def counted_read_state(*args: Any, **kwargs: Any) -> Any:
            nonlocal read_calls
            read_calls += 1
            return original_read_state(*args, **kwargs)

        monkeypatch.setattr(diagnostics_store, "reconcile_rules", counted_reconcile)
        monkeypatch.setattr(diagnostics_store, "read_state", counted_read_state)

        finished.clear()
        now_mono[0] = 0.0
        inject_write_delay[0] = True
        with caplog.at_level(logging.WARNING, logger="trading_max_api.diagnostics"):
            state_timeout = monitor.evaluate_once(now=t1)

        assert reconcile_calls == 0
        assert read_calls == 0
        assert state_timeout is not None
        assert state_timeout.evaluation_status == "degraded"
        assert [
            (item.issue_code, item.subject, item.impact) for item in state_timeout.active_issues
        ] == [("diagnostics_round_timeout", "round:write", "degraded")]
        assert not diagnostics_store.degraded
        assert diagnostics_store.failure_since is None
        assert any(
            getattr(record, "error_code", None) == "diagnostics.round_timeout"
            and getattr(record, "stage", None) == "write"
            for record in caplog.records
        )

        persisted = original_read_state()
        assert persisted.evaluated_at == t0
        assert persisted.evaluation_status == "ok"

        finished.clear()
        now_mono[0] = 1.0
        inject_write_delay[0] = False
        state_next = monitor.evaluate_once(now=t2)

        assert reconcile_calls == 1
        assert read_calls == 1
        assert state_next is not None
        assert state_next.evaluation_status == "ok"
        assert state_next.evaluated_at == t2
        assert state_next.active_issues == []
        issues = diagnostics_store.read_issues().issues
        assert [item for item in issues if item.issue_code == "diagnostics_store_unavailable"] == []
        round_timeouts = [item for item in issues if item.issue_code == "diagnostics_round_timeout"]
        assert len(round_timeouts) == 1
        assert round_timeouts[0].subject == "round:write"
        assert round_timeouts[0].impact == "degraded"
        assert round_timeouts[0].status == "resolved"
        assert round_timeouts[0].first_seen_at == t1
        assert round_timeouts[0].resolved_at == t1
    finally:
        diagnostics_store.close()


def test_diag1_round_timeout_after_commit_before_readback_preserves_committed_alerts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging
    import threading

    app = _make_app(tmp_path)
    diagnostics_store = app.state.diagnostics_store
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    t1 = t0 + timedelta(seconds=30)
    release = threading.Event()
    evaluator = threading.current_thread()
    finished: set[threading.Thread] = set()
    round_one = [True]
    base_mono = [0.0]
    extra_delay = [0.0]

    def current_clock() -> float:
        rule_elapsed = 0.12 if round_one[0] and len(finished) >= 4 else 0.0
        return base_mono[0] + rule_elapsed + extra_delay[0]

    def monitor_clock() -> float:
        current = threading.current_thread()
        if round_one[0] and current is not evaluator:
            finished.add(current)
        return current_clock()

    def slow_rule(_now: datetime) -> RuleEvaluationResult:
        release.wait()
        return RuleEvaluationResult()

    _patch_diagnostics_clock(monkeypatch, current_clock)
    diagnostics_store.ensure_open(now=t0)

    reconcile_calls = 0
    read_calls = 0
    original_reconcile = diagnostics_store.reconcile_rules
    original_read_state = diagnostics_store.read_state

    def delayed_after_commit(*args: Any, **kwargs: Any) -> datetime:
        nonlocal reconcile_calls
        reconcile_calls += 1
        committed = original_reconcile(*args, **kwargs)
        if reconcile_calls == 1:
            extra_delay[0] = 0.40
        return committed

    def counted_read_state(*args: Any, **kwargs: Any) -> Any:
        nonlocal read_calls
        read_calls += 1
        return original_read_state(*args, **kwargs)

    monkeypatch.setattr(diagnostics_store, "reconcile_rules", delayed_after_commit)
    monkeypatch.setattr(diagnostics_store, "read_state", counted_read_state)

    monitor = _make_controlled_monitor(
        app,
        monotonic=monitor_clock,
        backup_policy_provider=lambda: BackupPolicy(
            configured=True,
            expected_interval_seconds=86400,
            last_success_at=t0 - timedelta(days=5),
        ),
        rule_overrides={
            "data_freshness": slow_rule,
            "worker": slow_rule,
            "account_refresh": slow_rule,
        },
    )

    try:
        with caplog.at_level(logging.WARNING, logger="trading_max_api.diagnostics"):
            state_timeout = monitor.evaluate_once(now=t0)

        assert reconcile_calls == 1
        assert read_calls == 0
        assert state_timeout is not None
        assert state_timeout.evaluation_status == "degraded"
        assert [
            (item.issue_code, item.subject, item.impact) for item in state_timeout.active_issues
        ] == [("diagnostics_round_timeout", "round:readback", "degraded")]
        assert not diagnostics_store.degraded
        assert diagnostics_store.failure_since is None
        assert any(
            getattr(record, "error_code", None) == "diagnostics.round_timeout"
            and getattr(record, "stage", None) == "readback"
            for record in caplog.records
        )

        persisted = original_read_state()
        assert persisted.evaluated_at == t0
        assert persisted.evaluation_status == "degraded"
        persisted_pairs = {(item.issue_code, item.subject) for item in persisted.active_issues}
        assert ("diagnostics_rule_failed", "rule:data_freshness") in persisted_pairs
        assert ("diagnostics_rule_failed", "rule:worker") in persisted_pairs
        assert ("diagnostics_rule_failed", "rule:account_refresh") in persisted_pairs
        assert ("backup_overdue", "backup:state") in persisted_pairs
        assert all(
            item.issue_code != "diagnostics_store_unavailable" for item in persisted.active_issues
        )

        release.set()
        with monitor._inflight_lock:
            inflight = list(monitor._inflight_rules.values())
        for thread in inflight:
            thread.join(timeout=2.0)

        round_one[0] = False
        base_mono[0] = 1.0
        extra_delay[0] = 0.0
        monitor.rule_overrides.update(
            {
                "data_freshness": _healthy_rule,
                "worker": lambda _now: (RuleEvaluationResult(), []),
                "account_refresh": _healthy_rule,
            }
        )
        state_next = monitor.evaluate_once(now=t1)

        assert reconcile_calls == 2
        assert read_calls == 1
        assert state_next is not None
        assert state_next.evaluation_status == "ok"
        assert state_next.evaluated_at == t1
        assert [(item.issue_code, item.subject) for item in state_next.active_issues] == [
            ("backup_overdue", "backup:state")
        ]
        issues = diagnostics_store.read_issues().issues
        assert [item for item in issues if item.issue_code == "diagnostics_store_unavailable"] == []
        round_timeouts = [item for item in issues if item.issue_code == "diagnostics_round_timeout"]
        assert len(round_timeouts) == 1
        assert round_timeouts[0].subject == "round:readback"
        assert round_timeouts[0].impact == "degraded"
        assert round_timeouts[0].status == "resolved"
        assert round_timeouts[0].first_seen_at == t0
        assert round_timeouts[0].resolved_at == t0
    finally:
        release.set()
        diagnostics_store.close()


@pytest.mark.parametrize("rule_timeout_seconds", [0.30, 0.12])
def test_diag1_service_restarts_second_query_timeout_preserves_healthy_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rule_timeout_seconds: float
) -> None:
    app = _make_app(tmp_path)
    diagnostics_store = app.state.diagnostics_store
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    t1 = t0 + timedelta(seconds=30)
    now_mono = [0.0]
    inject_after_api = [True]

    _patch_diagnostics_clock(monkeypatch, lambda: now_mono[0])
    diagnostics_store.ensure_open(now=t0)

    reconcile_calls = 0
    queried: list[str] = []
    original_reconcile = diagnostics_store.reconcile_rules
    original_recent = diagnostics_store.recent_service_starts

    def counted_reconcile(*args: Any, **kwargs: Any) -> datetime:
        nonlocal reconcile_calls
        reconcile_calls += 1
        return original_reconcile(*args, **kwargs)

    def timed_recent(service_name: str, *args: Any, **kwargs: Any) -> list[datetime]:
        queried.append(service_name)
        result = original_recent(service_name, *args, **kwargs)
        if inject_after_api[0] and service_name == "api":
            now_mono[0] = kwargs["deadline"] + 0.01
        return result

    monkeypatch.setattr(diagnostics_store, "reconcile_rules", counted_reconcile)
    monkeypatch.setattr(diagnostics_store, "recent_service_starts", timed_recent)

    monitor = _make_controlled_monitor(
        app,
        monotonic=lambda: now_mono[0],
        round_timeout_seconds=0.30,
        rule_timeout_seconds=rule_timeout_seconds,
        backup_policy_provider=lambda: BackupPolicy(
            configured=True,
            expected_interval_seconds=86400,
            last_success_at=t0 - timedelta(days=5),
        ),
        rule_overrides={"service_restarts": None},
    )
    monitor._pending_api_start = (t0, 7100)

    try:
        state_first = monitor.evaluate_once(now=t0)
        with monitor._inflight_lock:
            inflight = list(monitor._inflight_rules.values())
        for thread in inflight:
            thread.join(timeout=2.0)

        assert queried == ["api", "worker"]
        assert not diagnostics_store.degraded
        assert diagnostics_store.failure_since is None
        assert state_first is not None
        assert state_first.evaluation_status == "degraded"
        assert state_first.backup_configured is True
        persisted = diagnostics_store.read_state()

        if rule_timeout_seconds == 0.30:
            assert reconcile_calls == 0
            assert [
                (item.issue_code, item.subject, item.impact) for item in state_first.active_issues
            ] == [("diagnostics_round_timeout", "round:rules", "degraded")]
            assert persisted.evaluated_at is None
        else:
            assert reconcile_calls == 1
            expected = {
                ("diagnostics_rule_failed", "rule:service_restarts"),
                ("backup_overdue", "backup:state"),
            }
            assert {(i.issue_code, i.subject) for i in state_first.active_issues} == expected
            assert persisted.evaluated_at == t0
            assert {(i.issue_code, i.subject) for i in persisted.active_issues} == expected

        now_mono[0] = 1.0
        inject_after_api[0] = False
        state_next = monitor.evaluate_once(now=t1)
        assert state_next is not None
        assert state_next.evaluation_status == "ok"
        assert [(i.issue_code, i.subject) for i in state_next.active_issues] == [
            ("backup_overdue", "backup:state")
        ]
        issues = diagnostics_store.read_issues().issues
        assert [i for i in issues if i.issue_code == "diagnostics_store_unavailable"] == []
        round_timeouts = [i for i in issues if i.issue_code == "diagnostics_round_timeout"]
        if rule_timeout_seconds == 0.30:
            assert reconcile_calls == 1
            assert len(round_timeouts) == 1
            assert (round_timeouts[0].subject, round_timeouts[0].status) == (
                "round:rules",
                "resolved",
            )
            assert (round_timeouts[0].first_seen_at, round_timeouts[0].resolved_at) == (t0, t0)
        else:
            assert reconcile_calls == 2
            assert round_timeouts == []
            assert [
                i.status
                for i in issues
                if i.issue_code == "diagnostics_rule_failed"
                and i.subject == "rule:service_restarts"
            ] == ["resolved"]
    finally:
        diagnostics_store.close()


def test_diag1_real_sqlite_lock_timeout_still_reports_store_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from contextlib import closing

    app = _make_app(tmp_path)
    diagnostics_store = app.state.diagnostics_store
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    t1 = t0 + timedelta(seconds=30)
    evaluator = threading.current_thread()
    finished: set[threading.Thread] = set()
    now_mono = [0.0]
    advance_for_lock = [True]

    def current_clock() -> float:
        return now_mono[0]

    def monitor_clock() -> float:
        current = threading.current_thread()
        if current is not evaluator:
            finished.add(current)
            return now_mono[0]
        if advance_for_lock[0] and len(finished) >= 8:
            now_mono[0] = 0.04
        return now_mono[0]

    _patch_diagnostics_clock(monkeypatch, current_clock)
    diagnostics_store.ensure_open(now=t0)
    monitor = _make_controlled_monitor(
        app,
        monotonic=monitor_clock,
        round_timeout_seconds=0.05,
        rule_timeout_seconds=0.05,
    )

    try:
        with closing(sqlite3.connect(diagnostics_db_path(tmp_path))) as locker:
            locker.execute("BEGIN EXCLUSIVE")
            state_locked = monitor.evaluate_once(now=t0)
            locker.rollback()

        assert state_locked is not None
        assert state_locked.evaluation_status == "degraded"
        assert [
            (item.issue_code, item.subject, item.impact) for item in state_locked.active_issues
        ] == [("diagnostics_store_unavailable", "store:diagnostics", "outage")]
        assert diagnostics_store.degraded
        assert diagnostics_store.failure_since == t0

        finished.clear()
        now_mono[0] = 1.0
        advance_for_lock[0] = False
        state_recovered = monitor.evaluate_once(now=t1)

        assert state_recovered is not None
        assert state_recovered.evaluation_status == "ok"
        assert not diagnostics_store.degraded
        assert diagnostics_store.failure_since is None
        issues = diagnostics_store.read_issues().issues
        assert [item for item in issues if item.issue_code == "diagnostics_round_timeout"] == []
        store_events = [
            item for item in issues if item.issue_code == "diagnostics_store_unavailable"
        ]
        assert len(store_events) == 1
        assert store_events[0].subject == "store:diagnostics"
        assert store_events[0].status == "resolved"
        assert store_events[0].first_seen_at == t0
    finally:
        diagnostics_store.close()


def test_performance_state_budget(tmp_path):
    from typing import get_args

    from trading_max.domain.contracts import JobScope
    from trading_max_api.models import JobTrigger
    from trading_max_api.performance import GROUPS

    app = _make_app(tmp_path)
    _, headers = _issue_admin_headers(app)
    with TestClient(app) as client:
        now = datetime.now(UTC).replace(minute=1, second=0, microsecond=0)
        hour = int(now.timestamp()) // 3600
        meter = app.state.performance
        for route in ("/health", "/ready", "/admin/v1/state", "/v1/browser-events"):
            meter.record(route, 200, 10)
        assert not meter.hours
        meter.record("/v1/assistant/chat", 503, 50)
        meter.record("/v1/research/{ticker}/valuation-draft", 200, 30001)
        assert list(meter.hours[hour]["stream"]) == [2, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 1]
        groups = {*GROUPS, "other"}
        for prefixes in GROUPS.values():
            meter.record(prefixes[0], 200, 10)
        meter.record("/unmatched/{private}", 200, 10)
        assert set(meter.hours[hour]) == groups
        meter.hours = {hour - i: {name: [10, 1, *([1] * 10)] for name in groups} for i in range(49)}
        db = sqlite3.connect(tmp_path / "trading_max.db")
        with db:
            for age in range(48):
                end = now - timedelta(hours=age)
                db.executemany(
                    """INSERT INTO jobs(job_id,scope,trigger,status,created_at,started_at,finished_at)
                    VALUES (?,?,?,'failed',?,?,?)""",
                    [
                        (
                            f"{age}-{scope}-{trigger}",
                            scope,
                            trigger,
                            (end - timedelta(seconds=41)).isoformat(),
                            (end - timedelta(seconds=31)).isoformat(),
                            end.isoformat(),
                        )
                        for scope in get_args(JobScope)
                        for trigger in (*get_args(JobTrigger), "system")
                    ],
                )
            db.executemany(
                """INSERT INTO model_requests(day,provider,model,input_tokens,output_tokens,cost_nano_usd)
                VALUES (?,'synthetic',?,10000,500,123456789)""",
                [
                    ((now.date() - timedelta(days=i)).isoformat(), f"model-{j}")
                    for i in range(8)
                    for j in range(4)
                ],
            )
            days = [(now.date() - timedelta(days=i)).isoformat() for i in range(9)]
            db.executemany(
                """INSERT INTO model_requests(day,provider,model,cost_nano_usd)
                VALUES (?,?,?,?)""",
                [
                    (day, "synthetic", model, 999999999)
                    for day in days
                    for model in ("model-0", "pending")
                ]
                + [(days[0], "ollama", "synthetic", 0)],
            )
        db.close()
        response = client.get("/admin/v1/state", headers=headers)
        data = response.json()["performance"]
        assert data["unsettled"] == dict.fromkeys(days[:8], 2)
        assert all(row[3:] == [1, 10000, 500, 123456789] for row in data["models"])
        assert set(data["api"]) == groups and all(len(rows) == 48 for rows in data["api"].values())
        assert len(data["jobs"]) == 56 and all(len(rows) == 48 for rows in data["jobs"].values())
        assert [0, 1, 1, -10, 12] in data["jobs"]["all/nightly"]
        assert len(data["models"]) == 32
        assert len(response.content) < 64000


def test_sensitive_settings_export_only_codes_and_times(tmp_path, monkeypatch, caplog):
    app = _make_app(tmp_path)
    _, admin = _issue_admin_headers(app)
    cursor = app.state.diagnostics_store.read_state().cursor
    headers = {"Authorization": f"Bearer {_SYNTHETIC_PRODUCT_BEARER}"}
    monkeypatch.setattr(
        "trading_max_api.routes.settings.Trading212Client.snapshot", lambda _client: object()
    )
    monkeypatch.setattr(
        "trading_max_api.routes.settings._check_openai_compatible_connection",
        lambda **kwargs: "ok",
    )
    secret = "synthetic-secret"
    with TestClient(app) as client:
        for path, candidate, key in (
            (
                "/v1/settings/integrations/trading212/invest",
                {"apiKeyId": "synthetic-id", "environment": "live"},
                "secretKey",
            ),
            (
                "/v1/settings/llm/providers/opencode",
                {"model": "deepseek-v4-flash"},
                "apiKey",
            ),
        ):
            for value in (secret, secret, "replacement"):
                candidate[key] = value
                receipt = client.post(path + "/test", headers=headers, json=candidate)
                body = {**candidate, "validationToken": receipt.json()["validationToken"]}
                assert client.put(path, headers=headers, json=body).status_code == 200
            assert client.delete(path, headers=headers).status_code == 204
            assert client.delete(path, headers=headers).status_code == 204

        policy = "/v1/settings/llm/route-policy"
        route = {"defaultRoute": "opencode/deepseek-v4-flash"}
        for _ in range(2):
            assert client.put(policy, headers=headers, json=route).status_code == 200
        registration = client.post("/v1/device-sessions", json={"client": "ios", "label": secret})
        device = registration.json()
        assert (
            client.delete(
                "/v1/device-sessions/" + device["id"],
                headers={"Authorization": "Bearer " + device["token"]},
            ).status_code
            == 204
        )

        def fail(code):
            raise RuntimeError(secret)

        monkeypatch.setattr(app.state.settings_repository, "change_sink", fail)
        assert (
            client.put(
                policy, headers=headers, json={"defaultRoute": "deepseek/deepseek-chat"}
            ).status_code
            == 200
        )
        assert "Settings change diagnostic unavailable" in caplog.text
        assert secret not in caplog.text

        app.state.diagnostics.evaluate_once()
        app.state.diagnostics.evaluate_once()
        response = client.get("/admin/v1/issues", headers=admin)
        state = client.get("/admin/v1/state", headers=admin)
        for private in (secret, "synthetic-id", device["token"], device["id"], "deepseek-v4-flash"):
            assert private not in response.text + state.text
        events = response.json()["settingsChanges"]
        incremental = client.get("/admin/v1/issues", params={"cursor": cursor}, headers=admin)
        assert incremental.json()["settingsChanges"] == events
        assert [event["code"] for event in events] == [
            "broker_connected",
            "broker_replaced",
            "broker_disconnected",
            "model_connected",
            "model_replaced",
            "model_disconnected",
            "model_route_changed",
            "device_enrolled",
            "device_revoked",
        ]
        assert all(
            set(event) == {"code", "at"} and datetime.fromisoformat(event["at"]).tzinfo
            for event in events
        )
        assert "settings:change" not in response.text
        with sqlite3.connect(diagnostics_db_path(tmp_path)) as db:
            rows = db.execute(
                "SELECT * FROM diagnostic_issues WHERE rule_name = 'settings'"
            ).fetchall()
            assert len(rows) == len(events)
            assert secret not in repr(rows)
