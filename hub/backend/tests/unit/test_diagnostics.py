from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from trading_max.cli import main as cli_main
from trading_max.diagnostics import (
    DIAGNOSTICS_DB_FILENAME,
    RESOLVED_ISSUE_RETENTION_DAYS,
    AccountRefreshEvent,
    ActiveAdminCredentialExistsError,
    BackupPolicy,
    CursorExpiredError,
    CursorInvalidError,
    DiagnosticIssue,
    DiagnosticsStore,
    ObservedIssue,
    PersistedConversationChain,
    PointInTimeEvent,
    RuleEvaluationResult,
    RunningJobProgress,
    WorkerLaneHeartbeat,
    WorkerSnapshot,
    decode_cursor,
    diagnostics_db_path,
    encode_cursor,
    evaluate_account_refresh_window,
    evaluate_assistant_rule,
    evaluate_backup_rule,
    evaluate_disk_space_rule,
    evaluate_service_restarts_rule,
    evaluate_worker_rule,
    read_account_refresh_window,
    read_assistant_conversations_window,
    read_volume_available_bytes,
    read_worker_snapshot_readonly,
)
from trading_max.infrastructure import SqliteDatabase


def test_diagnostics_db_is_separate_migrated_and_survives_restart(tmp_path: Path) -> None:
    trading_db = SqliteDatabase(tmp_path / "trading_max.db")
    trading_db.close()

    store = DiagnosticsStore(tmp_path)
    assert store.path == diagnostics_db_path(tmp_path)
    assert store.path.name == DIAGNOSTICS_DB_FILENAME
    assert store.path != (tmp_path / "trading_max.db").resolve()

    t1 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    store.reconcile_rules(
        rule_results={
            "worker": RuleEvaluationResult(
                succeeded=True,
                active=(
                    ObservedIssue(
                        issue_code="worker_stalled",
                        subject="worker:main",
                        impact="outage",
                        observed_at=t1,
                    ),
                ),
            )
        },
        now=t1,
    )
    first_state = store.read_state()
    assert len(first_state.active_issues) == 1
    event_id = first_state.active_issues[0].event_id
    store.close()

    with sqlite3.connect(tmp_path / "trading_max.db") as conn:
        trading_tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    assert "diagnostic_issues" not in trading_tables
    assert "admin_credentials" not in trading_tables
    assert "diagnostics_meta" not in trading_tables

    with sqlite3.connect(store.path) as conn:
        migrations = [
            row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")
        ]
    assert migrations == [
        "0001_initial.sql",
        "0002_single_active_admin_credential.sql",
        "0003_merged_issues_and_last_gap_seq.sql",
        "0004_stale_price_count.sql",
    ]

    reopened = DiagnosticsStore(tmp_path)
    t2 = t1 + timedelta(minutes=5)
    reopened.reconcile_rules(
        rule_results={
            "worker": RuleEvaluationResult(
                succeeded=True,
                active=(
                    ObservedIssue(
                        issue_code="worker_stalled",
                        subject="worker:main",
                        impact="outage",
                        observed_at=t2,
                    ),
                ),
            )
        },
        now=t2,
    )
    second_state = reopened.read_state()
    assert len(second_state.active_issues) == 1
    assert second_state.active_issues[0].event_id == event_id
    assert second_state.active_issues[0].first_seen_at == t1
    assert second_state.active_issues[0].last_confirmed_at == t2
    reopened.close()


def test_admin_credentials_store_only_hashes_and_support_cli_issue_list_revoke(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(tmp_path))
    assert (
        cli_main(
            [
                "admin-credential",
                "issue",
                "--label",
                "ovh-primary",
            ]
        )
        == 0
    )
    issued_out = capsys.readouterr().out
    lines = dict(line.split(": ", 1) for line in issued_out.splitlines() if ": " in line)
    credential_id = lines["credential id"]
    token = lines["token"]
    assert credential_id.startswith("adm_")
    assert token.startswith("tmadm_")
    assert "will not be shown again" in issued_out

    raw_db_bytes = diagnostics_db_path(tmp_path).read_bytes()
    assert token.encode("utf-8") not in raw_db_bytes
    assert token.split(".", 1)[1].encode("utf-8") not in raw_db_bytes

    assert cli_main(["admin-credential", "list", "--state-root", str(tmp_path)]) == 0
    list_out = capsys.readouterr().out
    assert credential_id in list_out
    assert "status=active" in list_out
    assert "label=ovh-primary" in list_out
    assert token not in list_out

    store = DiagnosticsStore(tmp_path)
    assert store.verify_credential(token) == "valid"
    assert store.verify_credential("synthetic-wrong-token") == "invalid"
    wrong_secret = f"{token.split('.', 1)[0]}.{'a' * 40}"
    assert store.verify_credential(wrong_secret) == "invalid"

    other_hub = DiagnosticsStore(tmp_path / "other-hub")
    other_issued = other_hub.issue_credential(label="ovh-secondary")
    assert store.verify_credential(other_issued.token) == "invalid"
    assert other_hub.verify_credential(token) == "invalid"
    other_hub.close()
    store.close()

    assert (
        cli_main(
            [
                "admin-credential",
                "revoke",
                "--state-root",
                str(tmp_path),
                "--id",
                credential_id,
            ]
        )
        == 0
    )
    revoke_out = capsys.readouterr().out
    assert f"revoked admin credential: {credential_id}" in revoke_out

    store = DiagnosticsStore(tmp_path)
    assert store.verify_credential(token) == "revoked"
    assert store.verify_credential(wrong_secret) == "invalid"
    store.close()

    assert (
        cli_main(
            [
                "admin-credential",
                "revoke",
                "--state-root",
                str(tmp_path),
                "--id",
                "adm_000000000000",
            ]
        )
        == 1
    )
    capsys.readouterr()

    assert (
        cli_main(
            [
                "admin-credential",
                "issue",
                "--state-root",
                str(tmp_path),
                "--replace",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert cli_main(["admin-credential", "revoke", "--state-root", str(tmp_path), "--all"]) == 0
    assert "revoked 1 active admin credential(s)" in capsys.readouterr().out


def test_retention_prunes_resolved_after_90_days_and_expires_old_cursors(tmp_path: Path) -> None:
    store = DiagnosticsStore(tmp_path)
    day0 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    store.reconcile_rules(
        rule_results={
            "backup": RuleEvaluationResult(
                succeeded=True,
                active=(
                    ObservedIssue(
                        issue_code="backup_overdue",
                        subject="backup:state",
                        impact="outage",
                        observed_at=day0,
                    ),
                ),
            ),
            "worker": RuleEvaluationResult(
                succeeded=True,
                active=(
                    ObservedIssue(
                        issue_code="worker_stalled",
                        subject="worker:main",
                        impact="outage",
                        observed_at=day0,
                    ),
                ),
            ),
        },
        now=day0,
        backup_configured=True,
    )
    page_open = store.read_issues()
    cursor_after_open = page_open.next_cursor
    assert len(page_open.issues) == 2

    day1 = day0 + timedelta(days=1)
    store.reconcile_rules(
        rule_results={
            "backup": RuleEvaluationResult(
                succeeded=True,
                active=(
                    ObservedIssue(
                        issue_code="backup_overdue",
                        subject="backup:state",
                        impact="outage",
                        observed_at=day0,
                    ),
                ),
            ),
            "worker": RuleEvaluationResult(succeeded=True, active=()),
        },
        now=day1,
        backup_configured=True,
    )
    page_resolved = store.read_issues(cursor=cursor_after_open)
    assert len(page_resolved.issues) == 1
    assert page_resolved.issues[0].issue_code == "worker_stalled"
    assert page_resolved.issues[0].status == "resolved"
    cursor_after_resolve = page_resolved.next_cursor

    day92 = day1 + timedelta(days=RESOLVED_ISSUE_RETENTION_DAYS + 1)
    store.reconcile_rules(
        rule_results={
            "backup": RuleEvaluationResult(
                succeeded=True,
                active=(
                    ObservedIssue(
                        issue_code="backup_overdue",
                        subject="backup:state",
                        impact="outage",
                        observed_at=day0,
                    ),
                ),
            ),
            "worker": RuleEvaluationResult(succeeded=True, active=()),
        },
        now=day92,
        backup_configured=True,
    )

    state = store.read_state()
    assert len(state.active_issues) == 1
    assert state.active_issues[0].issue_code == "backup_overdue"

    with pytest.raises(CursorExpiredError):
        store.read_issues(cursor=cursor_after_open)

    caught_up = store.read_issues(cursor=cursor_after_resolve)
    assert caught_up.issues == []

    with pytest.raises(CursorInvalidError):
        store.read_issues(cursor="bad-cursor")

    epoch, seq = decode_cursor(cursor_after_resolve)
    with pytest.raises(CursorExpiredError):
        store.read_issues(cursor=encode_cursor("0" * 32, seq))
    with pytest.raises(CursorExpiredError):
        store.read_issues(cursor=encode_cursor(epoch, seq + 99))
    store.close()


@pytest.mark.parametrize(("offset", "healthy"), [(-10, True), (5, True), (6, False)])
def test_worker_clock_skew(tmp_path: Path, monkeypatch, offset: int, healthy: bool) -> None:
    from trading_max.diagnostics import QueueLaneBacklog
    from trading_max.diagnostics.rules import read_worker_sqlite_status_readonly
    from trading_max.infrastructure import job_queue

    now = datetime(2026, 12, 8, tzinfo=UTC)
    seen = now + timedelta(seconds=offset)
    monkeypatch.setattr(job_queue, "_now", lambda: seen)
    queue = job_queue.SqliteJobQueue(SqliteDatabase(tmp_path / "trading_max.db"))
    queue.register_worker("worker", worker_version="test", pid=1)
    monkeypatch.setattr(job_queue, "_now", lambda: now)
    assert queue.worker_health()["healthy"] is healthy
    assert queue.workers_health()[0]["healthy"] is healthy
    assert (read_worker_sqlite_status_readonly(tmp_path, now=now) != "unknown") is healthy
    queue.register_worker("peer", worker_version="test", pid=2)
    workers = json.loads((tmp_path / "runtime" / "worker-sqlite.json").read_text())["workers"]
    assert ("worker" in workers) is healthy
    snapshot = WorkerSnapshot(
        heartbeats=(WorkerLaneHeartbeat("worker", "main", "idle", 1, now, seen),),
        queue_lanes=(QueueLaneBacklog("live", queued=1, oldest_queued_at=seen),),
        running_jobs=(RunningJobProgress("analysis", seen),),
    )
    result = evaluate_worker_rule(snapshot, default_lease_seconds=300, now=now)
    assert {issue.subject for issue in result.active} == (
        set() if healthy else {"worker:main", "worker:live", "worker:analysis"}
    )


def test_worker_rule_detects_lease_renewing_no_progress_and_stale_heartbeat() -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    snapshot = WorkerSnapshot(
        heartbeats=(
            WorkerLaneHeartbeat(
                base_worker_id="w-1",
                lane="main",
                status="running",
                pid=1001,
                started_at=now - timedelta(hours=1),
                last_seen_at=now - timedelta(seconds=5),
                lease_seconds=300,
                requires_live_lane=True,
            ),
            WorkerLaneHeartbeat(
                base_worker_id="w-1",
                lane="live",
                status="idle",
                pid=1001,
                started_at=now - timedelta(hours=1),
                last_seen_at=now - timedelta(minutes=5),
                lease_seconds=300,
            ),
        ),
        running_jobs=(
            RunningJobProgress(
                lane="main",
                last_progress_at=now - timedelta(minutes=8),
                lease_expires_at=now + timedelta(minutes=4),
            ),
        ),
    )
    result = evaluate_worker_rule(snapshot, default_lease_seconds=300, now=now)
    assert {(item.issue_code, item.subject, item.impact) for item in result.active} == {
        ("worker_stalled", "worker:main", "outage"),
        ("worker_stalled", "worker:live", "outage"),
    }


def test_disk_backup_account_and_service_restart_rules(tmp_path: Path) -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

    warn = evaluate_disk_space_rule(150_000_000, budget_bytes=1_000_000_000, now=now)
    assert len(warn.active) == 1
    assert warn.active[0].issue_code == "disk_space_low"
    assert warn.active[0].impact == "degraded"

    crit = evaluate_disk_space_rule(80_000_000, budget_bytes=1_000_000_000, now=now)
    assert crit.active[0].impact == "outage"

    ok = evaluate_disk_space_rule(250_000_000, budget_bytes=1_000_000_000, now=now)
    assert ok.active == ()

    unconfigured_backup = evaluate_backup_rule(BackupPolicy(configured=False), now=now)
    assert unconfigured_backup.active == ()

    overdue_backup = evaluate_backup_rule(
        BackupPolicy(
            configured=True,
            expected_interval_seconds=86400,
            last_success_at=now - timedelta(days=1, minutes=1),
        ),
        now=now,
    )
    assert len(overdue_backup.active) == 1
    assert overdue_backup.active[0].issue_code == "backup_overdue"

    refresh = evaluate_account_refresh_window(
        [
            AccountRefreshEvent(
                job_id="j-acct-1",
                scope="accounts",
                skip_sync=False,
                status="failed",
                observed_at=now,
                created_at=now,
            ),
            AccountRefreshEvent(
                job_id="j-perf-1",
                scope="performance",
                skip_sync=False,
                status="succeeded",
                observed_at=now,
                created_at=now,
            ),
            AccountRefreshEvent(
                job_id="j-cfd-1",
                scope="cfd",
                skip_sync=False,
                status="failed",
                observed_at=now,
                created_at=now,
            ),
        ],
        now=now,
    )
    assert refresh.mode == "windowed"
    assert {
        (seg.issue_code, seg.subject, seg.impact, seg.resolved_at) for seg in refresh.segments
    } == {
        ("account_refresh_failed", "refresh:accounts", "outage", None),
        ("account_refresh_failed", "refresh:cfd", "degraded", None),
    }

    store = DiagnosticsStore(tmp_path)
    store.record_service_start("api", started_at=now - timedelta(minutes=8), pid=101)
    store.record_service_start("api", started_at=now - timedelta(minutes=4), pid=102)
    assert evaluate_service_restarts_rule(store, now=now).segments == ()
    store.record_service_start("api", started_at=now - timedelta(minutes=1), pid=103)
    loop = evaluate_service_restarts_rule(store, now=now)
    assert loop.mode == "windowed"
    assert len(loop.segments) == 1
    assert loop.segments[0].issue_code == "service_restart_loop"
    assert loop.segments[0].subject == "service:api"
    assert loop.segments[0].resolved_at is None
    later = evaluate_service_restarts_rule(store, now=now + timedelta(minutes=3))
    assert len(later.segments) == 1
    assert later.segments[0].resolved_at == now + timedelta(minutes=2)
    store.close()


def test_assistant_rule_distinguishes_turn_failure_partial_tool_and_same_turn_recovery() -> None:
    t0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)

    recovered_chain = PersistedConversationChain(
        conversation_id="conv-secret-1",
        has_deferred_approval=False,
        entries=(
            {
                "id": "e1",
                "message": {
                    "kind": "request",
                    "run_id": "run-rec",
                    "timestamp": t0.isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "private prompt"}],
                },
            },
            {
                "id": "e2",
                "message": {
                    "kind": "request",
                    "run_id": "run-rec",
                    "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-return",
                            "tool_name": "lookup_total",
                            "outcome": "retried",
                            "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                        }
                    ],
                },
            },
            {
                "id": "e3",
                "message": {
                    "kind": "request",
                    "run_id": "run-rec",
                    "timestamp": (t0 + timedelta(seconds=5)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-return",
                            "tool_name": "lookup_total",
                            "outcome": "success",
                            "timestamp": (t0 + timedelta(seconds=5)).isoformat(),
                        }
                    ],
                },
            },
            {
                "id": "e4",
                "message": {
                    "kind": "response",
                    "run_id": "run-rec",
                    "timestamp": (t0 + timedelta(seconds=7)).isoformat(),
                    "state": "complete",
                    "finish_reason": "stop",
                    "parts": [{"part_kind": "text", "content": "ok"}],
                },
            },
        ),
    )
    rec_result = evaluate_assistant_rule([recovered_chain], now=t0 + timedelta(seconds=10))
    assert rec_result.active == ()
    assert len(rec_result.point_in_time) == 1
    assert rec_result.point_in_time[0] == PointInTimeEvent(
        issue_code="assistant_turn_recovered",
        subject="assistant:chat",
        impact="minor",
        fingerprint=rec_result.point_in_time[0].fingerprint,
        first_seen_at=t0 + timedelta(seconds=2),
        resolved_at=t0 + timedelta(seconds=7),
    )

    partial_chain = PersistedConversationChain(
        conversation_id="conv-secret-2",
        has_deferred_approval=False,
        entries=(
            {
                "id": "p1",
                "message": {
                    "kind": "request",
                    "run_id": "run-part",
                    "timestamp": (t0 + timedelta(minutes=1)).isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "private prompt 2"}],
                },
            },
            {
                "id": "p2",
                "message": {
                    "kind": "request",
                    "run_id": "run-part",
                    "timestamp": (t0 + timedelta(minutes=1, seconds=2)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-return",
                            "tool_name": "research_lens",
                            "outcome": "failed",
                            "timestamp": (t0 + timedelta(minutes=1, seconds=2)).isoformat(),
                        },
                        {
                            "part_kind": "tool-return",
                            "tool_name": "holdings",
                            "outcome": "success",
                            "timestamp": (t0 + timedelta(minutes=1, seconds=3)).isoformat(),
                        },
                    ],
                },
            },
            {
                "id": "p3",
                "message": {
                    "kind": "response",
                    "run_id": "run-part",
                    "timestamp": (t0 + timedelta(minutes=1, seconds=6)).isoformat(),
                    "state": "complete",
                    "finish_reason": "stop",
                    "parts": [{"part_kind": "text", "content": "partial answer"}],
                },
            },
        ),
    )
    partial_result = evaluate_assistant_rule([partial_chain], now=t0 + timedelta(minutes=2))
    assert partial_result.active == ()
    assert len(partial_result.point_in_time) == 1
    assert partial_result.point_in_time[0].issue_code == "assistant_tool_partial_failure"
    assert partial_result.point_in_time[0].impact == "degraded"
    assert (
        partial_result.point_in_time[0].first_seen_at
        == partial_result.point_in_time[0].resolved_at
        == t0 + timedelta(minutes=1, seconds=6)
    )

    failed_chain = PersistedConversationChain(
        conversation_id="conv-secret-3",
        has_deferred_approval=False,
        entries=(
            {
                "id": "f1",
                "message": {
                    "kind": "request",
                    "run_id": "run-fail",
                    "timestamp": (t0 + timedelta(minutes=3)).isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "private prompt 3"}],
                },
            },
            {
                "id": "f2",
                "message": {
                    "kind": "response",
                    "run_id": "run-fail",
                    "timestamp": (t0 + timedelta(minutes=3, seconds=5)).isoformat(),
                    "state": "incomplete",
                    "finish_reason": "error",
                    "parts": [],
                },
            },
        ),
    )
    failed_result = evaluate_assistant_rule([failed_chain], now=t0 + timedelta(minutes=4))
    assert failed_result.active == ()
    assert len(failed_result.point_in_time) == 1
    assert failed_result.point_in_time[0].issue_code == "assistant_turn_failed"
    assert failed_result.point_in_time[0].impact == "outage"
    assert (
        failed_result.point_in_time[0].first_seen_at
        == failed_result.point_in_time[0].resolved_at
        == t0 + timedelta(minutes=3, seconds=5)
    )


def test_p1_3_catchup_pagination_traverses_retained_rows_after_90d_prune(tmp_path: Path) -> None:
    store = DiagnosticsStore(tmp_path)
    day0 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    store.reconcile_rules(
        rule_results={
            "backup": RuleEvaluationResult(
                succeeded=True,
                active=(
                    ObservedIssue(
                        issue_code="backup_overdue",
                        subject="backup:state",
                        impact="outage",
                        observed_at=day0,
                    ),
                ),
            ),
            "disk_space": RuleEvaluationResult(
                succeeded=True,
                active=(
                    ObservedIssue(
                        issue_code="disk_space_low",
                        subject="storage:installation",
                        impact="degraded",
                        observed_at=day0,
                    ),
                ),
            ),
            "worker": RuleEvaluationResult(
                succeeded=True,
                active=(
                    ObservedIssue(
                        issue_code="worker_stalled",
                        subject="worker:main",
                        impact="outage",
                        observed_at=day0,
                    ),
                ),
            ),
        },
        now=day0,
        backup_configured=True,
    )
    day1 = day0 + timedelta(days=1)
    store.reconcile_rules(
        rule_results={
            "backup": RuleEvaluationResult(
                succeeded=True,
                active=(
                    ObservedIssue(
                        issue_code="backup_overdue",
                        subject="backup:state",
                        impact="outage",
                        observed_at=day0,
                    ),
                ),
            ),
            "disk_space": RuleEvaluationResult(
                succeeded=True,
                active=(
                    ObservedIssue(
                        issue_code="disk_space_low",
                        subject="storage:installation",
                        impact="degraded",
                        observed_at=day0,
                    ),
                ),
            ),
            "worker": RuleEvaluationResult(succeeded=True, active=()),
        },
        now=day1,
        backup_configured=True,
    )
    day92 = day1 + timedelta(days=RESOLVED_ISSUE_RETENTION_DAYS + 1)
    store.reconcile_rules(
        rule_results={
            "backup": RuleEvaluationResult(
                succeeded=True,
                active=(
                    ObservedIssue(
                        issue_code="backup_overdue",
                        subject="backup:state",
                        impact="outage",
                        observed_at=day0,
                    ),
                ),
            ),
            "disk_space": RuleEvaluationResult(
                succeeded=True,
                active=(
                    ObservedIssue(
                        issue_code="disk_space_low",
                        subject="storage:installation",
                        impact="degraded",
                        observed_at=day0,
                    ),
                ),
            ),
            "worker": RuleEvaluationResult(succeeded=True, active=()),
        },
        now=day92,
        backup_configured=True,
    )

    page1 = store.read_issues(limit=1)
    assert len(page1.issues) == 1
    assert page1.has_more is True

    page2 = store.read_issues(cursor=page1.next_cursor, limit=1)
    assert len(page2.issues) == 1
    assert page2.has_more is False
    assert {page1.issues[0].issue_code, page2.issues[0].issue_code} == {
        "backup_overdue",
        "disk_space_low",
    }

    steady = store.read_issues(cursor=page2.next_cursor, limit=10)
    assert steady.issues == []
    assert steady.has_more is False
    assert steady.next_cursor == page2.next_cursor
    store.close()


def test_p1_6_disk_space_rule_preserves_last_confirmed_state_on_missing_sample(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    store = DiagnosticsStore(tmp_path)
    low = evaluate_disk_space_rule(80_000_000, budget_bytes=1_000_000_000, now=now)
    assert low.succeeded is True
    assert len(low.active) == 1
    store.reconcile_rules(rule_results={"disk_space": low}, now=now)
    initial_event_id = store.read_state().active_issues[0].event_id

    missing = evaluate_disk_space_rule(
        None, budget_bytes=1_000_000_000, now=now + timedelta(minutes=1)
    )
    assert missing.succeeded is False
    store.reconcile_rules(rule_results={"disk_space": missing}, now=now + timedelta(minutes=1))
    after_missing = store.read_state()
    assert after_missing.evaluation_status == "degraded"
    active_by_code = {item.issue_code: item for item in after_missing.active_issues}
    assert "disk_space_low" in active_by_code
    assert active_by_code["disk_space_low"].event_id == initial_event_id
    assert "diagnostics_rule_failed" in active_by_code

    negative = evaluate_disk_space_rule(
        -1, budget_bytes=1_000_000_000, now=now + timedelta(minutes=2)
    )
    assert negative.succeeded is False
    store.reconcile_rules(rule_results={"disk_space": negative}, now=now + timedelta(minutes=2))
    after_negative = store.read_state()
    assert any(item.event_id == initial_event_id for item in after_negative.active_issues)
    store.close()


def test_p2_2_healthy_replacement_worker_clears_stale_predecessor_in_same_lane() -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    stale = [
        WorkerLaneHeartbeat(
            "worker-old-dead",
            "main",
            "running",
            101,
            now - timedelta(hours=1),
            now - timedelta(minutes=10),
            300,
            True,
        ),
        WorkerLaneHeartbeat(
            "worker-old-dead",
            "live",
            "idle",
            101,
            now - timedelta(hours=1),
            now - timedelta(minutes=10),
            300,
        ),
    ]
    healthy = [
        WorkerLaneHeartbeat(
            "worker-new-alive",
            "main",
            "idle",
            102,
            now - timedelta(minutes=1),
            now - timedelta(seconds=5),
            300,
            True,
        ),
        WorkerLaneHeartbeat(
            "worker-new-alive",
            "live",
            "idle",
            102,
            now - timedelta(minutes=1),
            now - timedelta(seconds=5),
            300,
        ),
    ]
    for ordered in (stale + healthy, healthy + stale):
        result = evaluate_worker_rule(
            WorkerSnapshot(heartbeats=tuple(ordered)),
            default_lease_seconds=300,
            now=now,
        )
        assert result.active == ()


def test_p2_3_same_tool_different_targets_vs_real_corrective_retry() -> None:
    t0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)

    parallel_diff_targets = PersistedConversationChain(
        conversation_id="conv-same-tool-parallel",
        has_deferred_approval=False,
        entries=(
            {
                "id": "d1",
                "message": {
                    "kind": "request",
                    "run_id": "run-diff-1",
                    "timestamp": t0.isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "Compare AAPL and MSFT"}],
                },
            },
            {
                "id": "d2",
                "message": {
                    "kind": "response",
                    "run_id": "run-diff-1",
                    "timestamp": (t0 + timedelta(seconds=1)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-call",
                            "tool_name": "research_lens",
                            "tool_call_id": "call_aapl",
                            "args": {"ticker": "AAPL", "lens": "profile"},
                        },
                        {
                            "part_kind": "tool-call",
                            "tool_name": "research_lens",
                            "tool_call_id": "call_msft",
                            "args": {"ticker": "MSFT", "lens": "profile"},
                        },
                    ],
                },
            },
            {
                "id": "d3",
                "message": {
                    "kind": "request",
                    "run_id": "run-diff-1",
                    "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-return",
                            "tool_name": "research_lens",
                            "tool_call_id": "call_aapl",
                            "outcome": "failed",
                            "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                        },
                        {
                            "part_kind": "tool-return",
                            "tool_name": "research_lens",
                            "tool_call_id": "call_msft",
                            "outcome": "success",
                            "timestamp": (t0 + timedelta(seconds=3)).isoformat(),
                        },
                    ],
                },
            },
            {
                "id": "d4",
                "message": {
                    "kind": "response",
                    "run_id": "run-diff-1",
                    "timestamp": (t0 + timedelta(seconds=5)).isoformat(),
                    "state": "complete",
                    "finish_reason": "stop",
                    "parts": [{"part_kind": "text", "content": "Only MSFT loaded"}],
                },
            },
        ),
    )
    diff_result = evaluate_assistant_rule([parallel_diff_targets], now=t0 + timedelta(seconds=10))
    assert diff_result.active == ()
    assert [item.issue_code for item in diff_result.point_in_time] == [
        "assistant_tool_partial_failure"
    ]

    sequential_diff_targets = PersistedConversationChain(
        conversation_id="conv-same-tool-seq",
        has_deferred_approval=False,
        entries=(
            {
                "id": "s1",
                "message": {
                    "kind": "request",
                    "run_id": "run-seq-1",
                    "timestamp": t0.isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "Check AAPL then MSFT"}],
                },
            },
            {
                "id": "s2",
                "message": {
                    "kind": "response",
                    "run_id": "run-seq-1",
                    "timestamp": (t0 + timedelta(seconds=1)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-call",
                            "tool_name": "research_lens",
                            "tool_call_id": "call_seq_a",
                            "args": {"ticker": "AAPL"},
                        }
                    ],
                },
            },
            {
                "id": "s3",
                "message": {
                    "kind": "request",
                    "run_id": "run-seq-1",
                    "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-return",
                            "tool_name": "research_lens",
                            "tool_call_id": "call_seq_a",
                            "outcome": "failed",
                            "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                        }
                    ],
                },
            },
            {
                "id": "s4",
                "message": {
                    "kind": "response",
                    "run_id": "run-seq-1",
                    "timestamp": (t0 + timedelta(seconds=3)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-call",
                            "tool_name": "research_lens",
                            "tool_call_id": "call_seq_b",
                            "args": {"ticker": "MSFT"},
                        }
                    ],
                },
            },
            {
                "id": "s5",
                "message": {
                    "kind": "request",
                    "run_id": "run-seq-1",
                    "timestamp": (t0 + timedelta(seconds=4)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-return",
                            "tool_name": "research_lens",
                            "tool_call_id": "call_seq_b",
                            "outcome": "success",
                            "timestamp": (t0 + timedelta(seconds=4)).isoformat(),
                        }
                    ],
                },
            },
            {
                "id": "s6",
                "message": {
                    "kind": "response",
                    "run_id": "run-seq-1",
                    "timestamp": (t0 + timedelta(seconds=5)).isoformat(),
                    "state": "complete",
                    "finish_reason": "stop",
                    "parts": [{"part_kind": "text", "content": "MSFT only"}],
                },
            },
        ),
    )
    seq_result = evaluate_assistant_rule([sequential_diff_targets], now=t0 + timedelta(seconds=10))
    assert seq_result.active == ()
    assert [item.issue_code for item in seq_result.point_in_time] == [
        "assistant_tool_partial_failure"
    ]

    corrective_retry = PersistedConversationChain(
        conversation_id="conv-corrective-retry",
        has_deferred_approval=False,
        entries=(
            {
                "id": "c1",
                "message": {
                    "kind": "request",
                    "run_id": "run-corr-1",
                    "timestamp": t0.isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "Lookup note"}],
                },
            },
            {
                "id": "c2",
                "message": {
                    "kind": "response",
                    "run_id": "run-corr-1",
                    "timestamp": (t0 + timedelta(seconds=1)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-call",
                            "tool_name": "lookup_note",
                            "tool_call_id": "call_bad_1",
                            "args": {"wrong": 1},
                        }
                    ],
                },
            },
            {
                "id": "c3",
                "message": {
                    "kind": "request",
                    "run_id": "run-corr-1",
                    "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-return",
                            "tool_name": "lookup_note",
                            "tool_call_id": "call_bad_1",
                            "outcome": "retried",
                            "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                        }
                    ],
                },
            },
            {
                "id": "c4",
                "message": {
                    "kind": "response",
                    "run_id": "run-corr-1",
                    "timestamp": (t0 + timedelta(seconds=3)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-call",
                            "tool_name": "lookup_note",
                            "tool_call_id": "call_good_1",
                            "args": {"text": "ok"},
                        }
                    ],
                },
            },
            {
                "id": "c5",
                "message": {
                    "kind": "request",
                    "run_id": "run-corr-1",
                    "timestamp": (t0 + timedelta(seconds=4)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-return",
                            "tool_name": "lookup_note",
                            "tool_call_id": "call_good_1",
                            "outcome": "success",
                            "timestamp": (t0 + timedelta(seconds=4)).isoformat(),
                        }
                    ],
                },
            },
            {
                "id": "c6",
                "message": {
                    "kind": "response",
                    "run_id": "run-corr-1",
                    "timestamp": (t0 + timedelta(seconds=5)).isoformat(),
                    "state": "complete",
                    "finish_reason": "stop",
                    "parts": [{"part_kind": "text", "content": "Recovered answer"}],
                },
            },
        ),
    )
    corr_result = evaluate_assistant_rule([corrective_retry], now=t0 + timedelta(seconds=10))
    assert corr_result.active == ()
    assert [item.issue_code for item in corr_result.point_in_time] == ["assistant_turn_recovered"]


def test_p2_4_single_active_credential_enforced_including_concurrency(tmp_path: Path) -> None:
    import concurrent.futures

    store = DiagnosticsStore(tmp_path)
    first = store.issue_credential(label="ovh-1")
    assert store.verify_credential(first.token) == "valid"

    with pytest.raises(ActiveAdminCredentialExistsError):
        store.issue_credential(label="ovh-2")

    assert store.verify_credential(first.token) == "valid"
    active_creds = [item for item in store.list_credentials() if item.active]
    assert len(active_creds) == 1

    with (
        sqlite3.connect(diagnostics_db_path(tmp_path)) as raw_conn,
        pytest.raises(sqlite3.IntegrityError),
    ):
        raw_conn.execute(
            "INSERT INTO admin_credentials "
            "(credential_id, label, salt_hex, token_hash, created_at, revoked_at) "
            "VALUES ('adm_rawdup000001', 'dup', '00', '00', '2026-12-08T12:00:00+00:00', NULL)"
        )

    replaced = store.issue_credential(label="ovh-rotated", replace=True)
    assert store.verify_credential(first.token) == "revoked"
    assert store.verify_credential(replaced.token) == "valid"
    store.revoke_all_credentials()
    store.close()

    def attempt_issue(idx: int) -> str | None:
        local_store = DiagnosticsStore(tmp_path)
        try:
            return local_store.issue_credential(label=f"worker-{idx}").credential_id
        except ActiveAdminCredentialExistsError:
            return None
        finally:
            local_store.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(attempt_issue, range(6)))
    succeeded = [item for item in results if item is not None]
    assert len(succeeded) == 1

    def attempt_replace(idx: int) -> str:
        local_store = DiagnosticsStore(tmp_path)
        try:
            return local_store.issue_credential(label=f"rotate-{idx}", replace=True).credential_id
        finally:
            local_store.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        rotated = list(pool.map(attempt_replace, range(6)))
    assert len(rotated) == 6

    check_store = DiagnosticsStore(tmp_path)
    assert len([item for item in check_store.list_credentials() if item.active]) == 1
    check_store.close()


def test_p1_2_windowed_keyset_pagination_and_terminal_index_plan(tmp_path: Path) -> None:
    trading_db = SqliteDatabase(tmp_path / "trading_max.db")
    base = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    with trading_db.transaction(immediate=True) as conn:
        plan_rows = conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT job_id, scope, skip_sync, status, "
            "COALESCE(finished_at, started_at, created_at) AS observed_at, created_at "
            "FROM jobs "
            "WHERE scope = ? AND trigger != 'system' "
            "AND status IN ('succeeded', 'failed', 'interrupted') "
            "AND cancel_requested = 0 AND error_code IS NOT 'job.cancelled' "
            "AND COALESCE(finished_at, started_at, created_at) >= ? "
            "AND COALESCE(finished_at, started_at, created_at) <= ? "
            "AND (COALESCE(finished_at, started_at, created_at), created_at, job_id) < (?, ?, ?) "
            "ORDER BY COALESCE(finished_at, started_at, created_at) DESC, created_at DESC, job_id DESC "
            "LIMIT ?",
            (
                "accounts",
                "2026-12-06T00:00:00",
                "2026-12-08T12:00:00",
                "2026-12-08T12:00:00",
                "2026-12-08T12:00:00",
                "job-9",
                500,
            ),
        ).fetchall()
        plan_text = " ".join(str(row["detail"]) for row in plan_rows)
        assert "idx_jobs_scope_terminal" in plan_text
        assert "TEMP B-TREE" not in plan_text

        for i in range(10):
            ts = (base + timedelta(seconds=i)).isoformat(timespec="microseconds")
            status = "failed" if i % 2 == 0 else "succeeded"
            conn.execute(
                "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
                "attempts, created_at, started_at, finished_at, cancel_requested) "
                "VALUES (?, 'accounts', 'on_demand', 0, '[]', ?, 1, ?, ?, ?, 0)",
                (f"batch-job-{i:02d}", status, ts, ts, ts),
            )
    trading_db.close()

    events = read_account_refresh_window(
        tmp_path / "trading_max.db",
        since=base - timedelta(hours=1),
        page_size=3,
    )
    assert [event.job_id for event in events] == [f"batch-job-{i:02d}" for i in range(10)]
    result = evaluate_account_refresh_window(events, now=base + timedelta(minutes=1))
    assert result.mode == "windowed"
    assert len(result.segments) == 5
    assert all(seg.resolved_at is not None for seg in result.segments)

    with sqlite3.connect(tmp_path / "trading_max.db") as conn:
        for i in range(5):
            ts = (base + timedelta(minutes=i)).isoformat(timespec="microseconds")
            entry_id = f"ent-{i}"
            entry_payload = {
                "id": entry_id,
                "parent_id": None,
                "kind": "message",
                "message": {
                    "kind": "response",
                    "run_id": f"run-{i}",
                    "timestamp": ts,
                    "state": "complete",
                    "finish_reason": "stop",
                    "parts": [{"part_kind": "text", "content": "ok"}],
                },
            }
            conn.execute(
                "INSERT INTO assistant_conversation_entries "
                "(entry_id, parent_id, entry_json, created_at) VALUES (?, NULL, ?, ?)",
                (entry_id, json.dumps(entry_payload), ts),
            )
            conn.execute(
                "INSERT INTO assistant_conversations "
                "(conversation_id, scope, head_id, branches_json, revision, title, "
                "updated_at, record_json) VALUES (?, 'workspace', ?, '[]', ?, 't', ?, ?)",
                (
                    f"conv-b-{i}",
                    entry_id,
                    f"rev-{i}",
                    ts,
                    json.dumps({"deferred_tool_requests": None}),
                ),
            )

    chains = read_assistant_conversations_window(
        tmp_path / "trading_max.db",
        since=base - timedelta(hours=1),
        page_size=2,
        entry_chunk_size=1,
    )
    assert [chain.conversation_id for chain in chains] == [f"conv-b-{i}" for i in range(5)]


def test_windowed_account_refresh_sliding_edge_and_recurrence(
    tmp_path: Path,
) -> None:
    store = DiagnosticsStore(tmp_path)
    t0 = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=30)
    t2 = t0 + timedelta(hours=50)
    t3 = t2 + timedelta(minutes=10)

    ev_j1 = AccountRefreshEvent("j1", "accounts", False, "failed", t0, t0)
    ev_j2 = AccountRefreshEvent("j2", "accounts", False, "failed", t1, t1)
    ev_j3 = AccountRefreshEvent("j3", "accounts", False, "succeeded", t2, t2)
    ev_j4 = AccountRefreshEvent("j4", "accounts", False, "failed", t3, t3)

    initial = evaluate_account_refresh_window([ev_j1, ev_j2], now=t1 + timedelta(minutes=5))
    store.reconcile_rules(rule_results={"account_refresh": initial}, now=t1 + timedelta(minutes=5))
    st_initial = store.read_state()
    assert len(st_initial.active_issues) == 1
    first_id = st_initial.active_issues[0].event_id
    assert st_initial.active_issues[0].last_confirmed_at == t1 + timedelta(minutes=5)

    slid_still_active = evaluate_account_refresh_window([ev_j2], now=t2 - timedelta(minutes=1))
    store.reconcile_rules(
        rule_results={"account_refresh": slid_still_active}, now=t2 - timedelta(minutes=1)
    )
    assert [item.event_id for item in store.read_state().active_issues] == [first_id]

    slid_recovered = evaluate_account_refresh_window([ev_j2, ev_j3], now=t2 + timedelta(seconds=30))
    store.reconcile_rules(
        rule_results={"account_refresh": slid_recovered}, now=t2 + timedelta(seconds=30)
    )
    assert store.read_state().active_issues == []
    issues_after_rec = store.read_issues().issues
    assert len(issues_after_rec) == 1
    assert issues_after_rec[0].event_id == first_id
    assert issues_after_rec[0].resolved_at == t2
    assert issues_after_rec[0].last_confirmed_at == t2

    store.reconcile_rules(
        rule_results={"account_refresh": slid_recovered}, now=t2 + timedelta(minutes=1)
    )
    assert len(store.read_issues().issues) == 1

    slid_recurred = evaluate_account_refresh_window([ev_j3, ev_j4], now=t3 + timedelta(seconds=30))
    store.reconcile_rules(
        rule_results={"account_refresh": slid_recurred}, now=t3 + timedelta(seconds=30)
    )
    active_recur = store.read_state().active_issues
    assert len(active_recur) == 1
    assert active_recur[0].event_id != first_id
    store.reconcile_rules(
        rule_results={"account_refresh": slid_recurred}, now=t3 + timedelta(minutes=1)
    )
    assert [item.event_id for item in store.read_state().active_issues] == [
        active_recur[0].event_id
    ]
    store.close()


def test_p1_6_volume_reader_checks_all_roots_and_returns_none_on_oserror(tmp_path: Path) -> None:
    from types import SimpleNamespace

    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    values = {
        root_a.resolve(): SimpleNamespace(f_frsize=1000, f_blocks=1_000_000, f_bavail=500_000),
        root_b.resolve(): SimpleNamespace(f_frsize=1000, f_blocks=1_000_000, f_bavail=120_000),
    }
    assert read_volume_available_bytes([root_a, root_b], statvfs=lambda p: values[p]) == 120_000_000

    def failing_statvfs(_path: Path) -> object:
        raise OSError("disk unreachable")

    assert read_volume_available_bytes([root_a], statvfs=failing_statvfs) is None


def test_cli_admin_credential_ignores_legacy_data_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    dir_a = tmp_path / "root-a"
    dir_b = tmp_path / "root-b"
    monkeypatch.setenv("TRADING_MAX_DATA_ROOT", str(dir_b))
    monkeypatch.delenv("TRADING_MAX_STATE_ROOT", raising=False)
    assert cli_main(["admin-credential", "list"]) == 1
    assert "TRADING_MAX_STATE_ROOT" in capsys.readouterr().err

    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(dir_a))
    assert cli_main(["admin-credential", "issue"]) == 0
    assert diagnostics_db_path(dir_a).is_file()
    assert not diagnostics_db_path(dir_b).exists()
    assert cli_main(["admin-credential", "issue", "--state-root", str(dir_b)]) == 0
    assert diagnostics_db_path(dir_b).is_file()
    capsys.readouterr()


def test_f9_credential_migration_keeps_newest_revokes_rest_and_cli_revoke_unblocked(
    tmp_path: Path,
) -> None:
    import trading_max.diagnostics.store as diag_store_mod
    from trading_max.diagnostics.store import default_diagnostics_migrations_dir

    assert not hasattr(diag_store_mod, "_deduplicate_active_credentials_before_migration")
    mig_0001 = (default_diagnostics_migrations_dir() / "0001_initial.sql").read_text(
        encoding="utf-8"
    )

    def seed_legacy_two_active(root: Path) -> Path:
        db_file = diagnostics_db_path(root)
        db_file.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db_file) as conn:
            conn.executescript(
                "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL);"
            )
            conn.executescript(mig_0001)
            conn.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES ('0001_initial.sql', '2026-12-01T00:00:00Z')"
            )
            conn.execute(
                "INSERT INTO diagnostics_meta(id, epoch, last_evaluation_status, backup_configured, "
                "cursor_floor_seq, next_seq) VALUES (1, '00000000000000000000000000000001', 'never', 0, 0, 0)"
            )
            conn.execute(
                "INSERT INTO admin_credentials(credential_id, label, salt_hex, token_hash, created_at, revoked_at) "
                "VALUES ('adm_000000000001', 'older', '00112233445566778899aabbccddeeff', 'aa', "
                "'2026-12-01T10:00:00.000000+00:00', NULL)"
            )
            conn.execute(
                "INSERT INTO admin_credentials(credential_id, label, salt_hex, token_hash, created_at, revoked_at) "
                "VALUES ('adm_000000000002', 'newer', '00112233445566778899aabbccddeeff', 'bb', "
                "'2026-12-02T10:00:00.000000+00:00', NULL)"
            )
        return db_file

    revoke_root = tmp_path / "revoke-before-migrate"
    seed_legacy_two_active(revoke_root)
    assert (
        cli_main(
            [
                "admin-credential",
                "revoke",
                "--state-root",
                str(revoke_root),
                "--id",
                "adm_000000000001",
            ]
        )
        == 0
    )

    upgrade_root = tmp_path / "upgrade-dedup"
    seed_legacy_two_active(upgrade_root)
    store = DiagnosticsStore(upgrade_root)
    try:
        creds = {item.credential_id: item for item in store.list_credentials()}
        assert creds["adm_000000000002"].active is True
        assert creds["adm_000000000001"].active is False
        with pytest.raises(ActiveAdminCredentialExistsError):
            store.issue_credential(label="third")
    finally:
        store.close()


def test_f10_healthy_replacement_lanes_not_evicted_by_stale_main_heartbeats(
    tmp_path: Path,
) -> None:
    from trading_max.infrastructure.job_queue import LIVE_LANE_WORKER_VERSION, SqliteJobQueue
    from trading_max.infrastructure.sqlite import SqliteDatabase

    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    db = SqliteDatabase(tmp_path / "trading_max.db")
    SqliteJobQueue(db)
    stale_ts = (now - timedelta(hours=2)).isoformat(timespec="microseconds")
    fresh_ts = (now - timedelta(seconds=5)).isoformat(timespec="microseconds")

    with db.transaction(immediate=True) as conn:
        for idx in range(205):
            conn.execute(
                "INSERT INTO worker_heartbeats "
                "(worker_id, status, started_at, last_seen_at, current_job_id, worker_version, pid, host) "
                "VALUES (?, 'idle', ?, ?, NULL, ?, ?, 'h')",
                (f"worker-old-{idx:04d}", stale_ts, stale_ts, LIVE_LANE_WORKER_VERSION, 1000 + idx),
            )
        for suffix, version in (
            ("", LIVE_LANE_WORKER_VERSION),
            ("-live", "durable-worker-v1"),
            ("-analysis", "durable-worker-v1"),
        ):
            conn.execute(
                "INSERT INTO worker_heartbeats "
                "(worker_id, status, started_at, last_seen_at, current_job_id, worker_version, pid, host) "
                "VALUES (?, 'idle', ?, ?, NULL, ?, 9999, 'h')",
                (f"worker-healthy{suffix}", fresh_ts, fresh_ts, version),
            )

    snapshot = read_worker_snapshot_readonly(db, now=now)
    result = evaluate_worker_rule(snapshot, default_lease_seconds=300, now=now)
    assert result.succeeded is True
    assert result.active == ()
    db.close()


def test_f11_fixed_worker_id_with_reused_pid_counts_each_distinct_start(
    tmp_path: Path,
) -> None:
    store = DiagnosticsStore(tmp_path)
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    for offset in (0, 1, 2):
        ts = t0 + timedelta(minutes=offset)
        store.record_service_start(
            "worker",
            started_at=ts,
            pid=4242,
            worker_id="fixed-worker-1",
        )
    starts = store.recent_service_starts("worker", now=t0 + timedelta(minutes=3))
    assert len(starts) == 3
    result = evaluate_service_restarts_rule(store, now=t0 + timedelta(minutes=3))
    assert [(seg.issue_code, seg.subject, seg.resolved_at) for seg in result.segments] == [
        ("service_restart_loop", "service:worker", None)
    ]
    store.close()


def test_f12_wrapped_args_separates_different_targets_and_allows_corrective_view_retry() -> None:
    t0 = datetime(2026, 12, 8, 13, 0, tzinfo=UTC)

    different_targets_wrapped = PersistedConversationChain(
        conversation_id="conv-wrap-diff",
        has_deferred_approval=False,
        entries=(
            {
                "id": "wd1",
                "message": {
                    "kind": "request",
                    "run_id": "run-wrap-diff",
                    "timestamp": t0.isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "Compare AAA and BBB"}],
                },
            },
            {
                "id": "wd2",
                "message": {
                    "kind": "response",
                    "run_id": "run-wrap-diff",
                    "timestamp": (t0 + timedelta(seconds=1)).isoformat(),
                    "state": "complete",
                    "finish_reason": "tool_call",
                    "parts": [
                        {
                            "part_kind": "tool-call",
                            "tool_call_id": "call-aaa",
                            "tool_name": "security_detail",
                            "args": {"args": {"ticker": "AAA", "view": "summary"}},
                        }
                    ],
                },
            },
            {
                "id": "wd3",
                "message": {
                    "kind": "request",
                    "run_id": "run-wrap-diff",
                    "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-return",
                            "tool_call_id": "call-aaa",
                            "tool_name": "security_detail",
                            "outcome": "retried",
                            "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                        }
                    ],
                },
            },
            {
                "id": "wd4",
                "message": {
                    "kind": "response",
                    "run_id": "run-wrap-diff",
                    "timestamp": (t0 + timedelta(seconds=3)).isoformat(),
                    "state": "complete",
                    "finish_reason": "tool_call",
                    "parts": [
                        {
                            "part_kind": "tool-call",
                            "tool_call_id": "call-bbb",
                            "tool_name": "security_detail",
                            "args": {"args": {"ticker": "BBB", "view": "summary"}},
                        }
                    ],
                },
            },
            {
                "id": "wd5",
                "message": {
                    "kind": "request",
                    "run_id": "run-wrap-diff",
                    "timestamp": (t0 + timedelta(seconds=4)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-return",
                            "tool_call_id": "call-bbb",
                            "tool_name": "security_detail",
                            "outcome": "success",
                            "timestamp": (t0 + timedelta(seconds=4)).isoformat(),
                        }
                    ],
                },
            },
            {
                "id": "wd6",
                "message": {
                    "kind": "response",
                    "run_id": "run-wrap-diff",
                    "timestamp": (t0 + timedelta(seconds=5)).isoformat(),
                    "state": "complete",
                    "finish_reason": "stop",
                    "parts": [{"part_kind": "text", "content": "Only BBB loaded"}],
                },
            },
        ),
    )
    diff_result = evaluate_assistant_rule(
        [different_targets_wrapped],
        now=t0 + timedelta(seconds=10),
    )
    diff_codes = [item.issue_code for item in diff_result.point_in_time] + [
        item.issue_code for item in diff_result.active
    ]
    assert "assistant_tool_partial_failure" in diff_codes
    assert "assistant_turn_recovered" not in diff_codes

    same_target_view_retry = PersistedConversationChain(
        conversation_id="conv-wrap-retry",
        has_deferred_approval=False,
        entries=(
            {
                "id": "wr1",
                "message": {
                    "kind": "request",
                    "run_id": "run-wrap-retry",
                    "timestamp": (t0 + timedelta(minutes=1)).isoformat(),
                    "state": "complete",
                    "parts": [{"part_kind": "user-prompt", "content": "Check AAA"}],
                },
            },
            {
                "id": "wr2",
                "message": {
                    "kind": "response",
                    "run_id": "run-wrap-retry",
                    "timestamp": (t0 + timedelta(minutes=1, seconds=1)).isoformat(),
                    "state": "complete",
                    "finish_reason": "tool_call",
                    "parts": [
                        {
                            "part_kind": "tool-call",
                            "tool_call_id": "call-aaa-bad",
                            "tool_name": "security_detail",
                            "args": {"args": {"ticker": "AAA", "view": "invalid_view"}},
                        }
                    ],
                },
            },
            {
                "id": "wr3",
                "message": {
                    "kind": "request",
                    "run_id": "run-wrap-retry",
                    "timestamp": (t0 + timedelta(minutes=1, seconds=2)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-return",
                            "tool_call_id": "call-aaa-bad",
                            "tool_name": "security_detail",
                            "outcome": "retried",
                            "timestamp": (t0 + timedelta(minutes=1, seconds=2)).isoformat(),
                        }
                    ],
                },
            },
            {
                "id": "wr4",
                "message": {
                    "kind": "response",
                    "run_id": "run-wrap-retry",
                    "timestamp": (t0 + timedelta(minutes=1, seconds=3)).isoformat(),
                    "state": "complete",
                    "finish_reason": "tool_call",
                    "parts": [
                        {
                            "part_kind": "tool-call",
                            "tool_call_id": "call-aaa-good",
                            "tool_name": "security_detail",
                            "args": {"args": {"ticker": "AAA", "view": "summary"}},
                        }
                    ],
                },
            },
            {
                "id": "wr5",
                "message": {
                    "kind": "request",
                    "run_id": "run-wrap-retry",
                    "timestamp": (t0 + timedelta(minutes=1, seconds=4)).isoformat(),
                    "state": "complete",
                    "parts": [
                        {
                            "part_kind": "tool-return",
                            "tool_call_id": "call-aaa-good",
                            "tool_name": "security_detail",
                            "outcome": "success",
                            "timestamp": (t0 + timedelta(minutes=1, seconds=4)).isoformat(),
                        }
                    ],
                },
            },
            {
                "id": "wr6",
                "message": {
                    "kind": "response",
                    "run_id": "run-wrap-retry",
                    "timestamp": (t0 + timedelta(minutes=1, seconds=5)).isoformat(),
                    "state": "complete",
                    "finish_reason": "stop",
                    "parts": [{"part_kind": "text", "content": "AAA summary"}],
                },
            },
        ),
    )
    retry_result = evaluate_assistant_rule(
        [same_target_view_retry],
        now=t0 + timedelta(minutes=2),
    )
    assert [item.issue_code for item in retry_result.point_in_time] == ["assistant_turn_recovered"]
    assert retry_result.active == ()


def test_r3_diagnostics_writes_use_synchronous_full_for_durability(tmp_path: Path) -> None:
    import sqlite3

    from trading_max.diagnostics.store import revoke_admin_credential_direct

    store = DiagnosticsStore(tmp_path)
    try:
        conn = store.database.connection
        journal = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        assert journal == "wal"

        sync_at_commit: list[int] = []
        current_sync = [int(conn.execute("PRAGMA synchronous").fetchone()[0])]

        def trace(sql: str) -> None:
            upper = sql.strip().upper()
            if upper.startswith("PRAGMA SYNCHRONOUS="):
                val = upper.split("=", 1)[1].strip()
                current_sync[0] = (
                    2 if val in {"2", "FULL"} else (1 if val in {"1", "NORMAL"} else 0)
                )
            elif upper == "COMMIT":
                sync_at_commit.append(current_sync[0])

        conn.set_trace_callback(trace)
        now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
        first = store.issue_credential(label="ovh-1", now=now)
        second = store.issue_credential(label="ovh-2", replace=True, now=now + timedelta(seconds=1))
        store.record_service_start("api", started_at=now, pid=1234)
        store.reconcile_rules(
            rule_results={
                "disk_space": RuleEvaluationResult(
                    succeeded=True,
                    active=(
                        ObservedIssue(
                            issue_code="disk_space_low",
                            subject="storage:installation",
                            impact="outage",
                            observed_at=now,
                        ),
                    ),
                )
            },
            now=now,
        )
        assert (
            store.revoke_credential(second.credential_id, now=now + timedelta(seconds=2))
            == "revoked"
        )
        conn.set_trace_callback(None)
        assert len(sync_at_commit) >= 5
        assert all(level == 2 for level in sync_at_commit)
        assert first.credential_id != second.credential_id
    finally:
        store.close()

    direct_sync_at_commit: list[int] = []
    real_connect = sqlite3.connect

    class TracingConnection(sqlite3.Connection):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._sync_level = 1

            def _trace(sql: str) -> None:
                upper = sql.strip().upper()
                if upper.startswith("PRAGMA SYNCHRONOUS="):
                    val = upper.split("=", 1)[1].strip()
                    self._sync_level = (
                        2 if val in {"2", "FULL"} else (1 if val in {"1", "NORMAL"} else 0)
                    )
                elif upper == "COMMIT":
                    direct_sync_at_commit.append(self._sync_level)

            self.set_trace_callback(_trace)

    store2 = DiagnosticsStore(tmp_path / "direct")
    issued = store2.issue_credential(label="ovh-direct")
    store2.close()

    orig_connect = sqlite3.connect
    sqlite3.connect = lambda *a, **kw: real_connect(*a, factory=TracingConnection, **kw)
    try:
        assert (
            revoke_admin_credential_direct(
                tmp_path / "direct",
                credential_id=issued.credential_id,
            )
            == "revoked"
        )
    finally:
        sqlite3.connect = orig_connect
    assert direct_sync_at_commit == [2]


def test_r5_restart_loop_between_polls_is_recorded_from_persisted_starts(tmp_path: Path) -> None:
    store = DiagnosticsStore(tmp_path)
    try:
        base = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
        t_start_1 = base + timedelta(seconds=10)
        t_start_2 = base + timedelta(minutes=4)
        t_start_3 = base + timedelta(minutes=10, seconds=5)
        t_loop_end = t_start_1 + timedelta(minutes=10)

        store.record_service_start("worker", started_at=t_start_1, pid=5001, worker_id="w-loop")
        store.record_service_start("worker", started_at=t_start_2, pid=5002, worker_id="w-loop")
        before = evaluate_service_restarts_rule(store, now=base + timedelta(minutes=10))
        store.reconcile_rules(
            rule_results={"service_restarts": before},
            now=base + timedelta(minutes=10),
        )
        assert store.read_issues().issues == []

        store.record_service_start("worker", started_at=t_start_3, pid=5003, worker_id="w-loop")
        after = evaluate_service_restarts_rule(store, now=base + timedelta(minutes=11))
        store.reconcile_rules(
            rule_results={"service_restarts": after},
            now=base + timedelta(minutes=11),
        )
        assert store.read_state().active_issues == []
        issues = store.read_issues().issues
        assert len(issues) == 1
        assert issues[0].issue_code == "service_restart_loop"
        assert issues[0].subject == "service:worker"
        assert issues[0].status == "resolved"
        assert issues[0].first_seen_at == t_start_3
        assert issues[0].resolved_at == t_loop_end
        assert issues[0].last_confirmed_at == t_loop_end

        repeat = evaluate_service_restarts_rule(store, now=base + timedelta(minutes=11, seconds=30))
        store.reconcile_rules(
            rule_results={"service_restarts": repeat},
            now=base + timedelta(minutes=11, seconds=30),
        )
        assert len(store.read_issues().issues) == 1
    finally:
        store.close()


def test_r6_readonly_readers_distinguish_missing_or_uninitialized_db_from_empty_tables(
    tmp_path: Path,
) -> None:
    import sqlite3

    from trading_max.infrastructure.sqlite import SqliteDatabase

    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    since = now - timedelta(hours=48)

    missing_path = tmp_path / "does-not-exist.db"
    with pytest.raises((FileNotFoundError, LookupError, sqlite3.Error)):
        read_worker_snapshot_readonly(missing_path, now=now)
    with pytest.raises((FileNotFoundError, LookupError, sqlite3.Error)):
        read_account_refresh_window(missing_path, since=since)
    with pytest.raises((FileNotFoundError, LookupError, sqlite3.Error)):
        read_assistant_conversations_window(missing_path, since=since)

    empty_schema_path = tmp_path / "uninitialized.db"
    with sqlite3.connect(empty_schema_path) as conn:
        conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
    with pytest.raises((FileNotFoundError, LookupError, sqlite3.Error)):
        read_worker_snapshot_readonly(empty_schema_path, now=now)
    with pytest.raises((FileNotFoundError, LookupError, sqlite3.Error)):
        read_account_refresh_window(empty_schema_path, since=since)
    with pytest.raises((FileNotFoundError, LookupError, sqlite3.Error)):
        read_assistant_conversations_window(empty_schema_path, since=since)

    initialized = SqliteDatabase(tmp_path / "initialized.db")
    try:
        snap = read_worker_snapshot_readonly(initialized, now=now)
        assert snap is not None
        assert read_account_refresh_window(initialized, since=since) == []
        assert read_assistant_conversations_window(initialized, since=since) == []
    finally:
        initialized.close()


def test_r9_issues_and_state_read_single_consistent_snapshot(tmp_path: Path) -> None:
    from trading_max.diagnostics.store import (
        open_readonly_sqlite,
        read_issues_on_connection,
        read_state_on_connection,
    )

    store = DiagnosticsStore(tmp_path)
    try:
        t0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
        store.reconcile_rules(
            rule_results={
                "disk_space": RuleEvaluationResult(
                    succeeded=True,
                    active=(
                        ObservedIssue(
                            issue_code="disk_space_low",
                            subject="storage:installation",
                            impact="degraded",
                            observed_at=t0,
                        ),
                    ),
                )
            },
            now=t0,
        )
        store.reconcile_rules(
            rule_results={"disk_space": RuleEvaluationResult(succeeded=True, active=())},
            now=t0 + timedelta(minutes=1),
        )
        store.reconcile_rules(
            rule_results={
                "backup": RuleEvaluationResult(
                    succeeded=True,
                    active=(
                        ObservedIssue(
                            issue_code="backup_overdue",
                            subject="backup:state",
                            impact="outage",
                            observed_at=t0 + timedelta(minutes=2),
                        ),
                    ),
                )
            },
            now=t0 + timedelta(minutes=2),
        )
        store.reconcile_rules(
            rule_results={"backup": RuleEvaluationResult(succeeded=True, active=())},
            now=t0 + timedelta(minutes=3),
        )
        meta_row = store.database.connection.execute(
            "SELECT epoch FROM diagnostics_meta WHERE id = 1"
        ).fetchone()
        epoch = str(meta_row["epoch"])
        cursor_seq_1 = encode_cursor(epoch, 1)

        class InterleavingConnection:
            def __init__(self, inner: sqlite3.Connection, on_meta_read: Any) -> None:
                self._inner = inner
                self._on_meta_read = on_meta_read
                self._triggered = False

            @property
            def in_transaction(self) -> bool:
                return self._inner.in_transaction

            def execute(self, sql: str, params: Any = ()) -> Any:
                cur = self._inner.execute(sql, params)
                if not self._triggered and "FROM diagnostics_meta" in sql:
                    self._triggered = True
                    self._on_meta_read()
                return cur

        def prune_seq_2_and_add_seq_3() -> None:
            t_prune = t0 + timedelta(days=100)
            store.reconcile_rules(
                rule_results={
                    "worker": RuleEvaluationResult(
                        succeeded=True,
                        active=(
                            ObservedIssue(
                                issue_code="worker_stalled",
                                subject="worker:main",
                                impact="outage",
                                observed_at=t_prune,
                            ),
                        ),
                    )
                },
                now=t_prune,
            )

        with open_readonly_sqlite(store.path) as ro_conn:
            assert ro_conn is not None
            wrapped = InterleavingConnection(ro_conn, prune_seq_2_and_add_seq_3)
            page = read_issues_on_connection(wrapped, cursor=cursor_seq_1, limit=10)
            codes = [item.issue_code for item in page.issues]
            assert "worker_stalled" not in codes
            assert "disk_space_low" in codes or "backup_overdue" in codes

        with pytest.raises(CursorExpiredError):
            store.read_issues(cursor=cursor_seq_1)

        def add_active_after_state_meta() -> None:
            t_next = t0 + timedelta(days=100, minutes=1)
            store.reconcile_rules(
                rule_results={
                    "disk_space": RuleEvaluationResult(
                        succeeded=True,
                        active=(
                            ObservedIssue(
                                issue_code="disk_space_low",
                                subject="storage:installation",
                                impact="outage",
                                observed_at=t_next,
                            ),
                        ),
                    )
                },
                now=t_next,
            )

        with open_readonly_sqlite(store.path) as ro_conn2:
            assert ro_conn2 is not None
            wrapped2 = InterleavingConnection(ro_conn2, add_active_after_state_meta)
            state_snap = read_state_on_connection(wrapped2)
            assert all(item.issue_code != "disk_space_low" for item in state_snap.active_issues)
    finally:
        store.close()


def test_r11_test_only_contract_fields_removed() -> None:
    import inspect

    import trading_max.diagnostics as diag_pkg

    result = RuleEvaluationResult()
    assert not hasattr(result, "caught_up")
    assert not hasattr(result, "resolved_at_overrides")
    assert "caught_up" not in inspect.signature(evaluate_account_refresh_window).parameters
    assert (
        "pre_window_resolutions"
        not in inspect.signature(evaluate_account_refresh_window).parameters
    )
    assert not hasattr(diag_pkg, "read_account_refresh_pre_window_status")


def test_q6_restart_loop_does_not_duplicate_when_7d_window_slides(tmp_path: Path) -> None:
    store = DiagnosticsStore(tmp_path)
    try:
        t0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        for offset in (0, 1, 2, 3):
            store.record_service_start(
                "worker",
                started_at=t0 + timedelta(minutes=offset),
                pid=6000 + offset,
                worker_id="w-slide",
            )

        t_eval_1 = t0 + timedelta(minutes=20)
        res1 = evaluate_service_restarts_rule(store, now=t_eval_1)
        store.reconcile_rules(rule_results={"service_restarts": res1}, now=t_eval_1)
        issues1 = store.read_issues().issues
        assert len(issues1) == 1
        assert issues1[0].issue_code == "service_restart_loop"
        assert issues1[0].status == "resolved"
        assert issues1[0].first_seen_at == t0 + timedelta(minutes=2)
        assert issues1[0].resolved_at == t0 + timedelta(minutes=11)
        original_id = issues1[0].event_id

        t_slide_1 = t0 + timedelta(days=7, seconds=30)
        res2 = evaluate_service_restarts_rule(store, now=t_slide_1)
        store.reconcile_rules(rule_results={"service_restarts": res2}, now=t_slide_1)
        issues2 = store.read_issues().issues
        assert len(issues2) == 1
        assert issues2[0].event_id == original_id
        assert issues2[0].first_seen_at == t0 + timedelta(minutes=2)
        assert issues2[0].resolved_at == t0 + timedelta(minutes=11)

        t_slide_2 = t0 + timedelta(days=7, seconds=90)
        res3 = evaluate_service_restarts_rule(store, now=t_slide_2)
        store.reconcile_rules(rule_results={"service_restarts": res3}, now=t_slide_2)
        issues3 = store.read_issues().issues
        assert len(issues3) == 1
        assert issues3[0].event_id == original_id
    finally:
        store.close()


def test_q8_reconcile_rejects_stale_evaluation_and_preserves_newer_state(tmp_path: Path) -> None:
    store_a = DiagnosticsStore(tmp_path)
    store_b = DiagnosticsStore(tmp_path)
    try:
        t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
        t2 = t0 + timedelta(seconds=2)

        committed_b = store_b.reconcile_rules(
            rule_results={
                "worker": RuleEvaluationResult(
                    succeeded=True,
                    active=(
                        ObservedIssue(
                            issue_code="worker_stalled",
                            subject="worker:main",
                            impact="outage",
                            observed_at=t2,
                        ),
                    ),
                )
            },
            now=t2,
        )
        assert committed_b == t2
        state_before = store_b.read_state()
        assert state_before.evaluated_at == t2
        assert len(state_before.active_issues) == 1
        stalled_id = state_before.active_issues[0].event_id

        committed_a = store_a.reconcile_rules(
            rule_results={"worker": RuleEvaluationResult(succeeded=True, active=())},
            now=t0,
        )
        assert committed_a == t2

        state_after = store_a.read_state()
        assert state_after.evaluated_at == t2
        assert state_after.cursor == state_before.cursor
        assert len(state_after.active_issues) == 1
        assert state_after.active_issues[0].event_id == stalled_id
        assert state_after.active_issues[0].status == "active"
    finally:
        store_a.close()
        store_b.close()


def test_q10_account_refresh_queries_use_terminal_index_without_temp_btree(tmp_path: Path) -> None:
    from trading_max.diagnostics.rules import (
        _ACCOUNT_PRIOR_EVIDENCE_SQL,
        _ACCOUNT_WINDOW_FIRST_SQL,
        _ACCOUNT_WINDOW_NEXT_SQL,
    )
    from trading_max.infrastructure.sqlite import SqliteDatabase

    db = SqliteDatabase(tmp_path / "trading_max.db")
    try:
        with db.read() as conn:
            for sql, params in (
                (_ACCOUNT_WINDOW_FIRST_SQL, ("accounts", "2026-12-06T00:00:00", 500)),
                (
                    _ACCOUNT_WINDOW_NEXT_SQL,
                    (
                        "accounts",
                        "2026-12-06T00:00:00",
                        "2026-12-08T00:00:00",
                        "2026-12-08T00:00:00",
                        "2026-12-08T00:00:00",
                        "job-1",
                        500,
                    ),
                ),
                (
                    _ACCOUNT_PRIOR_EVIDENCE_SQL,
                    ("accounts", "2026-12-01T00:00:00", "2026-12-06T00:00:00", 1),
                ),
            ):
                plan = " ".join(
                    str(row["detail"])
                    for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
                )
                assert "idx_jobs_scope_terminal" in plan
                assert "USE TEMP B-TREE" not in plan
    finally:
        db.close()


def test_v2_late_service_starts_reconcile_overlapping_restart_intervals(tmp_path: Path) -> None:
    store = DiagnosticsStore(tmp_path / "left-shift")
    try:
        t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
        for offset in (1, 2, 3):
            store.record_service_start(
                "worker",
                started_at=t0 + timedelta(minutes=offset),
                pid=7100 + offset,
                worker_id="w-v2",
            )
        t3 = t0 + timedelta(minutes=3)
        store.reconcile_rules(
            rule_results={"service_restarts": evaluate_service_restarts_rule(store, now=t3)},
            now=t3,
        )
        state3 = store.read_state()
        assert len(state3.active_issues) == 1
        worker_event_id = state3.active_issues[0].event_id
        assert state3.active_issues[0].subject == "service:worker"
        assert state3.active_issues[0].first_seen_at == t3
        cursor_active = store.read_issues().next_cursor

        store.record_service_start("worker", started_at=t0, pid=7100, worker_id="w-v2")

        t15 = t0 + timedelta(minutes=15)
        store.reconcile_rules(
            rule_results={"service_restarts": evaluate_service_restarts_rule(store, now=t15)},
            now=t15,
        )
        assert store.read_state().active_issues == []
        all_at_15 = store.read_issues().issues
        assert len(all_at_15) == 1
        assert all_at_15[0].event_id == worker_event_id
        assert all_at_15[0].status == "resolved"
        assert all_at_15[0].first_seen_at == t0 + timedelta(minutes=2)
        assert all_at_15[0].resolved_at == t0 + timedelta(minutes=11)
        assert all_at_15[0].last_confirmed_at == t0 + timedelta(minutes=11)

        delta_15 = store.read_issues(cursor=cursor_active)
        assert len(delta_15.issues) == 1
        assert delta_15.issues[0].event_id == worker_event_id
        assert delta_15.issues[0].status == "resolved"
        assert delta_15.issues[0].first_seen_at == t0 + timedelta(minutes=2)
        assert delta_15.issues[0].resolved_at == t0 + timedelta(minutes=11)
        cursor_resolved = delta_15.next_cursor
        assert cursor_resolved != cursor_active

        t30 = t0 + timedelta(minutes=30)
        store.reconcile_rules(
            rule_results={"service_restarts": evaluate_service_restarts_rule(store, now=t30)},
            now=t30,
        )
        assert store.read_state().active_issues == []
        assert len(store.read_issues().issues) == 1
        delta_30 = store.read_issues(cursor=cursor_resolved)
        assert delta_30.issues == []
        assert delta_30.next_cursor == cursor_resolved

        for offset in (1, 2, 3):
            store.record_service_start(
                "api",
                started_at=t30 + timedelta(minutes=offset),
                pid=7200 + offset,
            )
        t33 = t30 + timedelta(minutes=3)
        store.reconcile_rules(
            rule_results={"service_restarts": evaluate_service_restarts_rule(store, now=t33)},
            now=t33,
        )
        api_active = [i for i in store.read_state().active_issues if i.subject == "service:api"]
        assert len(api_active) == 1
        api_event_id = api_active[0].event_id
        assert api_active[0].first_seen_at == t33
        cursor_api_1 = store.read_issues().next_cursor

        store.record_service_start("api", started_at=t30, pid=7200)
        t34 = t30 + timedelta(minutes=4)
        store.reconcile_rules(
            rule_results={"service_restarts": evaluate_service_restarts_rule(store, now=t34)},
            now=t34,
        )
        api_active_shifted = [
            i for i in store.read_state().active_issues if i.subject == "service:api"
        ]
        assert len(api_active_shifted) == 1
        assert api_active_shifted[0].event_id == api_event_id
        assert api_active_shifted[0].first_seen_at == t30 + timedelta(minutes=2)
        delta_api_shift = store.read_issues(cursor=cursor_api_1)
        assert len(delta_api_shift.issues) == 1
        assert delta_api_shift.issues[0].event_id == api_event_id
        assert delta_api_shift.issues[0].first_seen_at == t30 + timedelta(minutes=2)
        assert delta_api_shift.issues[0].status == "active"
        cursor_api_2 = delta_api_shift.next_cursor

        t35 = t30 + timedelta(minutes=5)
        store.reconcile_rules(
            rule_results={"service_restarts": evaluate_service_restarts_rule(store, now=t35)},
            now=t35,
        )
        delta_api_steady = store.read_issues(cursor=cursor_api_2)
        assert delta_api_steady.issues == []
        assert delta_api_steady.next_cursor == cursor_api_2
    finally:
        store.close()

    store_right = DiagnosticsStore(tmp_path / "right-shift")
    try:
        t1 = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
        for offset in (0, 1, 2):
            store_right.record_service_start(
                "worker",
                started_at=t1 + timedelta(minutes=offset),
                pid=7300 + offset,
                worker_id="w-right",
            )
        t_eval_resolved = t1 + timedelta(minutes=10, seconds=30)
        store_right.reconcile_rules(
            rule_results={
                "service_restarts": evaluate_service_restarts_rule(store_right, now=t_eval_resolved)
            },
            now=t_eval_resolved,
        )
        assert store_right.read_state().active_issues == []
        first_page = store_right.read_issues()
        assert len(first_page.issues) == 1
        right_event_id = first_page.issues[0].event_id
        assert first_page.issues[0].status == "resolved"
        assert first_page.issues[0].first_seen_at == t1 + timedelta(minutes=2)
        assert first_page.issues[0].resolved_at == t1 + timedelta(minutes=10)
        cursor_before_extend = first_page.next_cursor

        store_right.record_service_start(
            "worker",
            started_at=t1 + timedelta(minutes=4),
            pid=7304,
            worker_id="w-right",
        )
        t_eval_reactivated = t1 + timedelta(minutes=10, seconds=45)
        store_right.reconcile_rules(
            rule_results={
                "service_restarts": evaluate_service_restarts_rule(
                    store_right, now=t_eval_reactivated
                )
            },
            now=t_eval_reactivated,
        )
        active_after_extend = store_right.read_state().active_issues
        assert len(active_after_extend) == 1
        assert active_after_extend[0].event_id == right_event_id
        assert active_after_extend[0].status == "active"
        assert active_after_extend[0].first_seen_at == t1 + timedelta(minutes=2)
        assert active_after_extend[0].resolved_at is None
        assert len(store_right.read_issues().issues) == 1
        delta_reactivated = store_right.read_issues(cursor=cursor_before_extend)
        assert len(delta_reactivated.issues) == 1
        assert delta_reactivated.issues[0].event_id == right_event_id
        assert delta_reactivated.issues[0].status == "active"
        cursor_reactivated = delta_reactivated.next_cursor

        t_eval_final = t1 + timedelta(minutes=15)
        store_right.reconcile_rules(
            rule_results={
                "service_restarts": evaluate_service_restarts_rule(store_right, now=t_eval_final)
            },
            now=t_eval_final,
        )
        assert store_right.read_state().active_issues == []
        all_after_final = store_right.read_issues().issues
        assert len(all_after_final) == 1
        assert all_after_final[0].event_id == right_event_id
        assert all_after_final[0].status == "resolved"
        assert all_after_final[0].first_seen_at == t1 + timedelta(minutes=2)
        assert all_after_final[0].resolved_at == t1 + timedelta(minutes=11)
        delta_final = store_right.read_issues(cursor=cursor_reactivated)
        assert len(delta_final.issues) == 1
        assert delta_final.issues[0].event_id == right_event_id
        assert delta_final.issues[0].resolved_at == t1 + timedelta(minutes=11)

        for offset in (30, 31, 32):
            store_right.record_service_start(
                "worker",
                started_at=t1 + timedelta(minutes=offset),
                pid=7400 + offset,
                worker_id="w-right",
            )
        t_recur = t1 + timedelta(minutes=32)
        store_right.reconcile_rules(
            rule_results={
                "service_restarts": evaluate_service_restarts_rule(store_right, now=t_recur)
            },
            now=t_recur,
        )
        recur_active = store_right.read_state().active_issues
        assert len(recur_active) == 1
        assert recur_active[0].event_id != right_event_id
        assert recur_active[0].first_seen_at == t_recur
        assert len(store_right.read_issues().issues) == 2
    finally:
        store_right.close()


def _reduce_issue_history(
    initial: dict[str, DiagnosticIssue],
    updates: Sequence[DiagnosticIssue],
) -> dict[str, DiagnosticIssue]:
    reduced = dict(initial)
    for issue in updates:
        if issue.status == "merged":
            reduced.pop(issue.event_id, None)
        else:
            reduced[issue.event_id] = issue
    return reduced


def test_w1_late_start_merges_overlapping_restart_events_into_earliest_id(tmp_path: Path) -> None:
    from pydantic import ValidationError

    t_check = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    with pytest.raises(ValidationError):
        DiagnosticIssue(
            event_id="evt_" + "1" * 24,
            issue_code="service_restart_loop",
            subject="service:worker",
            impact="outage",
            status="merged",
            first_seen_at=t_check,
            last_confirmed_at=t_check,
            resolved_at=t_check,
            merged_into_event_id=None,
        )
    with pytest.raises(ValidationError):
        DiagnosticIssue(
            event_id="evt_" + "1" * 24,
            issue_code="service_restart_loop",
            subject="service:worker",
            impact="outage",
            status="merged",
            first_seen_at=t_check,
            last_confirmed_at=t_check,
            resolved_at=t_check,
            merged_into_event_id="evt_" + "1" * 24,
        )
    with pytest.raises(ValidationError):
        DiagnosticIssue(
            event_id="evt_" + "1" * 24,
            issue_code="service_restart_loop",
            subject="service:worker",
            impact="outage",
            status="resolved",
            first_seen_at=t_check,
            last_confirmed_at=t_check,
            resolved_at=t_check,
            merged_into_event_id="evt_" + "2" * 24,
        )

    store = DiagnosticsStore(tmp_path / "w1-merge")
    try:
        t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
        for offset in (0, 2, 4, 11):
            store.record_service_start(
                "worker",
                started_at=t0 + timedelta(minutes=offset),
                pid=8100 + offset,
                worker_id="w-w1",
            )

        t1130 = t0 + timedelta(minutes=11, seconds=30)
        store.reconcile_rules(
            rule_results={"service_restarts": evaluate_service_restarts_rule(store, now=t1130)},
            now=t1130,
        )
        initial_page = store.read_issues()
        assert len(initial_page.issues) == 2
        e1, e2 = initial_page.issues
        assert e1.status == "resolved"
        assert e1.first_seen_at == t0 + timedelta(minutes=4)
        assert e1.resolved_at == t0 + timedelta(minutes=10)
        assert e1.merged_into_event_id is None
        assert e2.status == "active"
        assert e2.first_seen_at == t0 + timedelta(minutes=11)
        assert e2.resolved_at is None
        assert e2.merged_into_event_id is None
        cursor_1130 = initial_page.next_cursor

        ovh_stepwise = _reduce_issue_history({}, initial_page.issues)
        ovh_delayed = dict(ovh_stepwise)
        assert set(ovh_stepwise) == {e1.event_id, e2.event_id}

        store.record_service_start(
            "worker",
            started_at=t0 + timedelta(minutes=7),
            pid=8107,
            worker_id="w-w1",
        )

        t1145 = t0 + timedelta(minutes=11, seconds=45)
        store.reconcile_rules(
            rule_results={"service_restarts": evaluate_service_restarts_rule(store, now=t1145)},
            now=t1145,
        )
        state_1145 = store.read_state()
        assert len(state_1145.active_issues) == 1
        assert state_1145.active_issues[0].event_id == e1.event_id
        assert state_1145.active_issues[0].status == "active"
        assert state_1145.active_issues[0].first_seen_at == t0 + timedelta(minutes=4)
        assert state_1145.active_issues[0].resolved_at is None
        assert state_1145.active_issues[0].merged_into_event_id is None

        delta_1145 = store.read_issues(cursor=cursor_1130)
        assert [item.event_id for item in delta_1145.issues] == [e2.event_id, e1.event_id]
        merged_e2, reactivated_e1 = delta_1145.issues
        assert merged_e2.status == "merged"
        assert merged_e2.merged_into_event_id == e1.event_id
        assert merged_e2.resolved_at == t1145
        assert merged_e2.first_seen_at <= merged_e2.last_confirmed_at <= merged_e2.resolved_at
        assert reactivated_e1.status == "active"
        assert reactivated_e1.first_seen_at == t0 + timedelta(minutes=4)
        assert reactivated_e1.resolved_at is None
        assert reactivated_e1.merged_into_event_id is None
        cursor_1145 = delta_1145.next_cursor
        assert cursor_1145 != cursor_1130

        ovh_stepwise = _reduce_issue_history(ovh_stepwise, delta_1145.issues)
        assert list(ovh_stepwise) == [e1.event_id]
        assert ovh_stepwise[e1.event_id].status == "active"
        assert ovh_stepwise[e1.event_id].first_seen_at == t0 + timedelta(minutes=4)

        t15 = t0 + timedelta(minutes=15)
        store.reconcile_rules(
            rule_results={"service_restarts": evaluate_service_restarts_rule(store, now=t15)},
            now=t15,
        )
        assert store.read_state().active_issues == []

        delta_15 = store.read_issues(cursor=cursor_1145)
        assert len(delta_15.issues) == 1
        assert delta_15.issues[0].event_id == e1.event_id
        assert delta_15.issues[0].status == "resolved"
        assert delta_15.issues[0].first_seen_at == t0 + timedelta(minutes=4)
        assert delta_15.issues[0].resolved_at == t0 + timedelta(minutes=14)
        assert delta_15.issues[0].last_confirmed_at == t0 + timedelta(minutes=14)
        assert delta_15.issues[0].merged_into_event_id is None
        cursor_15 = delta_15.next_cursor
        assert cursor_15 != cursor_1145

        ovh_stepwise = _reduce_issue_history(ovh_stepwise, delta_15.issues)
        ovh_delayed = _reduce_issue_history(
            ovh_delayed, store.read_issues(cursor=cursor_1130).issues
        )

        fresh_items: list[DiagnosticIssue] = []
        page_cursor: str | None = None
        while True:
            page = store.read_issues(cursor=page_cursor, limit=1)
            fresh_items.extend(page.issues)
            page_cursor = page.next_cursor
            if not page.has_more:
                break
        ovh_fresh = _reduce_issue_history({}, fresh_items)

        for reconstructed in (ovh_stepwise, ovh_delayed, ovh_fresh):
            assert list(reconstructed) == [e1.event_id]
            surviving = reconstructed[e1.event_id]
            assert surviving.status == "resolved"
            assert surviving.first_seen_at == t0 + timedelta(minutes=4)
            assert surviving.resolved_at == t0 + timedelta(minutes=14)
            assert surviving.merged_into_event_id is None

        t20 = t0 + timedelta(minutes=20)
        store.reconcile_rules(
            rule_results={"service_restarts": evaluate_service_restarts_rule(store, now=t20)},
            now=t20,
        )
        delta_steady = store.read_issues(cursor=cursor_15)
        assert delta_steady.issues == []
        assert delta_steady.next_cursor == cursor_15
    finally:
        store.close()

    chain_store = DiagnosticsStore(tmp_path / "w1-chain")
    try:
        t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
        for offset in (0, 2, 4, 14, 16, 18, 28, 30, 32):
            chain_store.record_service_start(
                "worker",
                started_at=t0 + timedelta(minutes=offset),
                pid=8200 + offset,
                worker_id="w-chain",
            )
        t40 = t0 + timedelta(minutes=40)
        chain_store.reconcile_rules(
            rule_results={"service_restarts": evaluate_service_restarts_rule(chain_store, now=t40)},
            now=t40,
        )
        bursts = chain_store.read_issues().issues
        assert len(bursts) == 3
        id_a, id_b, id_c = (item.event_id for item in bursts)
        cursor_3 = chain_store.read_issues().next_cursor

        for offset in (21, 25):
            chain_store.record_service_start(
                "worker",
                started_at=t0 + timedelta(minutes=offset),
                pid=8200 + offset,
                worker_id="w-chain",
            )
        t41 = t0 + timedelta(minutes=41)
        chain_store.reconcile_rules(
            rule_results={"service_restarts": evaluate_service_restarts_rule(chain_store, now=t41)},
            now=t41,
        )
        delta_bc = chain_store.read_issues(cursor=cursor_3)
        by_id_bc = {item.event_id: item for item in delta_bc.issues}
        assert by_id_bc[id_c].status == "merged"
        assert by_id_bc[id_c].merged_into_event_id == id_b
        assert by_id_bc[id_b].status == "resolved"
        assert by_id_bc[id_b].resolved_at == t0 + timedelta(minutes=38)
        cursor_bc = delta_bc.next_cursor

        for offset in (8, 12):
            chain_store.record_service_start(
                "worker",
                started_at=t0 + timedelta(minutes=offset),
                pid=8200 + offset,
                worker_id="w-chain",
            )
        t42 = t0 + timedelta(minutes=42)
        chain_store.reconcile_rules(
            rule_results={"service_restarts": evaluate_service_restarts_rule(chain_store, now=t42)},
            now=t42,
        )
        delta_abc = chain_store.read_issues(cursor=cursor_bc)
        by_id_abc = {item.event_id: item for item in delta_abc.issues}
        assert by_id_abc[id_b].status == "merged"
        assert by_id_abc[id_b].merged_into_event_id == id_a
        assert by_id_abc[id_c].status == "merged"
        assert by_id_abc[id_c].merged_into_event_id == id_a
        assert by_id_abc[id_a].status == "resolved"
        assert by_id_abc[id_a].first_seen_at == t0 + timedelta(minutes=4)
        assert by_id_abc[id_a].resolved_at == t0 + timedelta(minutes=38)

        final_reduced = _reduce_issue_history({}, chain_store.read_issues().issues)
        assert list(final_reduced) == [id_a]

        t_prune = t42 + timedelta(days=91)
        chain_store.reconcile_rules(
            rule_results={
                "service_restarts": evaluate_service_restarts_rule(chain_store, now=t_prune)
            },
            now=t_prune,
        )
        assert chain_store.read_issues().issues == []
    finally:
        chain_store.close()


def test_performance_price_count_changes_advance_cursor(tmp_path: Path) -> None:
    store = DiagnosticsStore(tmp_path)
    now = datetime(2026, 12, 8, tzinfo=UTC)
    cursor = None
    for count in (2, 1, None):
        issue = ObservedIssue("data_source_partial", "source:performance", "degraded", now, count)
        result = RuleEvaluationResult(succeeded=True, active=(issue,))
        store.reconcile_rules(rule_results={"freshness": result}, now=now)
        page = store.read_issues(cursor=cursor)
        assert len(page.issues) == 1
        assert page.issues[0].stale_price_count == count
        assert page.issues == store.read_state().active_issues
        cursor = page.next_cursor
        now += timedelta(seconds=30)
