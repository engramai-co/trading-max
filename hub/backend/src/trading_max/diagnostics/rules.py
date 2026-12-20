"""Server-side Hub diagnostic rules over read-only runtime and state inputs."""

from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from trading_max.domain.freshness import (
    CLOCK_SKEW_TOLERANCE_SECONDS,
    DataFreshnessReport,
    parse_utc_timestamp,
)
from trading_max.infrastructure import sqlite_version
from trading_max.infrastructure.job_queue import (
    LIVE_LANE_WORKER_VERSION,
    SqliteJobQueue,
    base_worker_id,
    infer_worker_lane,
    worker_age_seconds,
)
from trading_max.infrastructure.sqlite import SqliteDatabase
from trading_max.storage_budget import budget_status, configured_budget

from .contracts import (
    BackupPolicy,
    DiagnosticIssue,
    IncidentSegment,
    ObservedIssue,
    PointInTimeEvent,
    RuleEvaluationResult,
    RuntimeSafetyChecks,
    RuntimeSafetyStatus,
    issue_dedup_key,
)
from .store import open_readonly_sqlite

WORKER_HEARTBEAT_MAX_AGE_SECONDS = 120
SERVICE_RESTART_WINDOW_SECONDS = 600
SERVICE_RESTART_THRESHOLD = 3
DEFAULT_RECENT_WINDOW_HOURS = 48
_WEB_RUNTIME_FILENAME = "web-runtime.json"
_MAX_WEB_RUNTIME_BYTES = 64 * 1024
_WEB_HEARTBEAT_MAX_AGE_SECONDS = 120
_MAX_WEB_PID = 2**31 - 1
_WORKER_SQLITE_HEARTBEAT_LIMIT = 200
_SERVICE_RESTART_LOOKBACK_SECONDS = 7 * 86400
_CANONICAL_LANES: tuple[str, ...] = ("main", "live", "analysis")
_LIVE_WORKER_STATUSES = frozenset({"starting", "idle", "running"})
_FAILED_TOOL_OUTCOMES = frozenset({"failed", "retried", "interrupted"})
_SOURCE_ID_SANITIZE_RE = re.compile(r"[^a-z0-9_.-]+")
_ACCOUNT_REFRESH_SCOPES: tuple[str, ...] = ("all", "accounts", "performance", "cfd")
_MAX_ACTIVE_JOBS_SCAN = 500
_HEARTBEAT_LANE_LIMIT = 50
_ACCOUNT_PAGE_SIZE = 500
_CONVERSATION_PAGE_SIZE = 100
_ENTRY_CHUNK_SIZE = 500
_OBS_SQL = "COALESCE(finished_at, started_at, created_at)"
_ACCOUNT_TERMINAL_WHERE = (
    "FROM jobs WHERE scope = ? AND trigger != 'system' "
    "AND status IN ('succeeded', 'failed', 'interrupted') "
    "AND cancel_requested = 0 AND error_code IS NOT 'job.cancelled' "
    f"AND {_OBS_SQL} >= ? "
)
_ACCOUNT_ORDER_DESC = f"ORDER BY {_OBS_SQL} DESC, created_at DESC, job_id DESC "
_ACCOUNT_SELECT = f"SELECT job_id, scope, skip_sync, status, {_OBS_SQL} AS observed_at, created_at "
_ACCOUNT_WINDOW_FIRST_SQL = (
    f"{_ACCOUNT_SELECT}{_ACCOUNT_TERMINAL_WHERE}{_ACCOUNT_ORDER_DESC}LIMIT ?"
)
_ACCOUNT_WINDOW_NEXT_SQL = (
    f"{_ACCOUNT_SELECT}{_ACCOUNT_TERMINAL_WHERE}"
    f"AND {_OBS_SQL} <= ? AND ({_OBS_SQL}, created_at, job_id) < (?, ?, ?) "
    f"{_ACCOUNT_ORDER_DESC}LIMIT ?"
)
_ACCOUNT_PRIOR_EVIDENCE_SQL = (
    f"SELECT {_OBS_SQL} AS observed_at {_ACCOUNT_TERMINAL_WHERE}"
    f"AND {_OBS_SQL} <= ? AND (? = 0 OR skip_sync = 0) {_ACCOUNT_ORDER_DESC}LIMIT 1"
)
_HEARTBEAT_SELECT = (
    "SELECT worker_id, status, started_at, last_seen_at, worker_version, pid "
    "FROM worker_heartbeats "
)
_HEARTBEAT_ORDER = (
    "ORDER BY CASE WHEN status = 'stopped' THEN 1 ELSE 0 END, last_seen_at DESC, worker_id ASC "
    "LIMIT ?"
)
_HEARTBEAT_LANE_QUERIES: tuple[str, ...] = (
    _HEARTBEAT_SELECT + _HEARTBEAT_ORDER,
    _HEARTBEAT_SELECT
    + "WHERE worker_id NOT LIKE '%-live' AND worker_id NOT LIKE '%-analysis' "
    + _HEARTBEAT_ORDER,
    _HEARTBEAT_SELECT + "WHERE worker_id LIKE '%-live' " + _HEARTBEAT_ORDER,
    _HEARTBEAT_SELECT + "WHERE worker_id LIKE '%-analysis' " + _HEARTBEAT_ORDER,
)
_CONVERSATION_SELECT = (
    "SELECT conversation_id, head_id, branches_json, updated_at, record_json "
    "FROM assistant_conversations WHERE updated_at >= ? "
)
_CONVERSATION_FIRST_SQL = (
    f"{_CONVERSATION_SELECT}ORDER BY updated_at ASC, conversation_id ASC LIMIT ?"
)
_CONVERSATION_NEXT_SQL = (
    f"{_CONVERSATION_SELECT}AND (updated_at, conversation_id) > (?, ?) "
    "ORDER BY updated_at ASC, conversation_id ASC LIMIT ?"
)
_ACCOUNT_SCOPE_SPECS: tuple[
    tuple[str, Literal["outage", "degraded"], tuple[str, ...], bool], ...
] = (
    ("accounts", "outage", ("all", "accounts"), True),
    ("performance", "degraded", ("performance",), False),
    ("cfd", "degraded", ("cfd",), False),
)
_TOOL_PRIMARY_OBJECT_KEYS = frozenset(
    {
        "ticker",
        "tickers",
        "symbol",
        "symbols",
        "isin",
        "account",
        "profile",
        "scope",
        "decision_id",
        "conversation_id",
        "sector",
        "index",
        "benchmark",
        "entity_id",
        "source_id",
    }
)


@dataclass(frozen=True, slots=True)
class WorkerLaneHeartbeat:
    """Normalized per-lane worker heartbeat needed for stall and launch detection."""

    base_worker_id: str
    lane: str
    status: str
    pid: int | None
    started_at: datetime | None
    last_seen_at: datetime | None
    lease_seconds: int | None = None
    requires_live_lane: bool = False


@dataclass(frozen=True, slots=True)
class QueueLaneBacklog:
    """Queued and running counts with oldest queued timestamp for one worker lane."""

    lane: str
    queued: int = 0
    running: int = 0
    oldest_queued_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class RunningJobProgress:
    """Minimal progress timestamps for one currently running job."""

    lane: str
    last_progress_at: datetime
    lease_expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class WorkerSnapshot:
    """Compact read-only worker health snapshot without UI display assembly."""

    heartbeats: tuple[WorkerLaneHeartbeat, ...] = ()
    queue_lanes: tuple[QueueLaneBacklog, ...] = ()
    running_jobs: tuple[RunningJobProgress, ...] = ()


@dataclass(frozen=True, slots=True)
class AccountRefreshEvent:
    """One terminal non-cancelled refresh job observed in completion order."""

    job_id: str
    scope: str
    skip_sync: bool
    status: str
    observed_at: datetime
    created_at: datetime


@dataclass(frozen=True, slots=True)
class PersistedConversationChain:
    """Read-only snapshot of one stored MaxAI conversation branch's message entries."""

    conversation_id: str
    has_deferred_approval: bool
    entries: tuple[dict[str, Any], ...]


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.utcoffset() is None else value.astimezone(UTC)


def _iso_utc(value: datetime) -> str:
    return _as_utc(value).isoformat(timespec="microseconds")


def _cutoff_sql(since: datetime) -> str:
    return (_as_utc(since) - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S")


def _upper_sql(until: datetime) -> str:
    return (_as_utc(until) + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S")


def _check_deadline(deadline: float | None, message: str) -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise TimeoutError(message)


def _sanitize_key(raw: str, *, fallback: str = "unknown") -> str:
    cleaned = _SOURCE_ID_SANITIZE_RE.sub("_", raw.strip().lower()).strip("_")
    return cleaned[:96] if cleaned else fallback


def _sqlite_path(source: SqliteDatabase | Path) -> Path:
    return (source if isinstance(source, Path) else source.path).expanduser().resolve()


def _parse_json(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


@contextmanager
def _open_required_sqlite_tables(
    source: SqliteDatabase | Path,
    required_tables: Sequence[str],
    *,
    deadline: float | None = None,
) -> Iterator[sqlite3.Connection]:
    db_path = _sqlite_path(source)
    with open_readonly_sqlite(db_path, deadline=deadline) as connection:
        if connection is None:
            raise FileNotFoundError(f"configured sqlite database is unavailable: {db_path}")
        present = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name IN (SELECT value FROM json_each(?))",
                (json.dumps(list(required_tables)),),
            ).fetchall()
        }
        missing = set(required_tables) - present
        if missing:
            raise LookupError(f"required sqlite tables missing: {', '.join(sorted(missing))}")
        yield connection


def read_latest_jobs_by_trigger_readonly(
    trading_db: SqliteDatabase | Path,
    triggers: Sequence[str],
    *,
    now: datetime | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Read minimal latest-attempt metadata and stage start times per trigger read-only."""

    unique_triggers = tuple(dict.fromkeys(str(item) for item in triggers if item))
    if not unique_triggers:
        return {}
    fallback_now = _as_utc(now or datetime.now(UTC))
    raw_by_trigger: dict[str, dict[str, Any]] = {}
    stage_rows_by_job: dict[str, list[dict[str, Any]]] = {}

    with _open_required_sqlite_tables(
        trading_db, ("jobs", "job_stages"), deadline=deadline
    ) as connection:
        for trigger in unique_triggers:
            _check_deadline(deadline, "trigger summary read budget exceeded")
            row = connection.execute(
                "SELECT job_id, tickers_json, status, created_at, started_at, finished_at, "
                "scheduled_for FROM jobs WHERE trigger = ? ORDER BY created_at DESC LIMIT 1",
                (trigger,),
            ).fetchone()
            if row is not None:
                raw_by_trigger[trigger] = dict(row)
        if raw_by_trigger:
            job_ids = list({str(item["job_id"]) for item in raw_by_trigger.values()})
            for srow in connection.execute(
                "SELECT job_id, name, started_at FROM job_stages "
                "WHERE job_id IN (SELECT value FROM json_each(?)) ORDER BY rowid ASC",
                (json.dumps(job_ids),),
            ).fetchall():
                stage_rows_by_job.setdefault(str(srow["job_id"]), []).append(dict(srow))

    result: dict[str, Any] = {}
    for trigger in unique_triggers:
        row = raw_by_trigger.get(trigger)
        if row is None:
            result[trigger] = None
            continue
        tickers = _parse_json(row["tickers_json"], [])
        stages = tuple(
            SimpleNamespace(
                name=str(srow["name"]), started_at=parse_utc_timestamp(srow["started_at"])
            )
            for srow in stage_rows_by_job.get(str(row["job_id"]), ())
        )
        result[trigger] = SimpleNamespace(
            status=str(row["status"]),
            tickers=tickers if isinstance(tickers, list) else [],
            created_at=parse_utc_timestamp(row["created_at"]) or fallback_now,
            started_at=parse_utc_timestamp(row["started_at"]),
            finished_at=parse_utc_timestamp(row["finished_at"]),
            scheduled_for=parse_utc_timestamp(row["scheduled_for"]),
            stages=stages,
        )
    return result


def evaluate_freshness_rule(
    report: DataFreshnessReport,
    *,
    now: datetime,
) -> RuleEvaluationResult:
    """Translate MON-4 per-source freshness into staleness and partial-coverage issues."""

    now_utc = _as_utc(now)
    active: list[ObservedIssue] = []
    for source in report.sources:
        if not source.enabled or not source.failed:
            continue
        subject = f"source:{_sanitize_key(source.source_id)}"
        if source.status == "partial":
            stale_price_count = None
            if source.source_id == "performance":
                failing = [line for line in source.lines if line.failed]
                if failing and all(
                    line.stale and line.key.startswith("stale_price:") for line in failing
                ):
                    stale_price_count = len({line.key.split(":", 2)[2] for line in failing})
            active.append(
                ObservedIssue(
                    "data_source_partial", subject, "degraded", now_utc, stale_price_count
                )
            )
        elif source.status in {"stale", "never_succeeded"}:
            impact = "outage" if source.tier == "core" else "degraded"
            active.append(ObservedIssue("data_source_stale", subject, impact, now_utc))
    return RuleEvaluationResult(succeeded=True, active=tuple(active))


def _matching_runtime_entry(
    runtime_map: Mapping[str, dict[str, Any]],
    row: Mapping[str, Any],
) -> dict[str, Any] | None:
    entry = runtime_map.get(str(row["worker_id"]))
    if (
        isinstance(entry, dict)
        and entry.get("pid") == row["pid"]
        and entry.get("started_at") == row["started_at"]
    ):
        return entry
    return None


def read_worker_snapshot_readonly(
    trading_db: SqliteDatabase | Path,
    *,
    now: datetime | None = None,
    deadline: float | None = None,
) -> WorkerSnapshot:
    """Read normalized per-lane worker heartbeats, queue backlog, and running job progress."""

    db_path = _sqlite_path(trading_db)
    now_utc = _as_utc(now or datetime.now(UTC))
    hb_by_id: dict[str, dict[str, Any]] = {}

    with _open_required_sqlite_tables(
        db_path, ("worker_heartbeats", "jobs", "job_stages"), deadline=deadline
    ) as connection:
        for sql in _HEARTBEAT_LANE_QUERIES:
            _check_deadline(deadline, "worker heartbeat read budget exceeded")
            for row in connection.execute(sql, (_HEARTBEAT_LANE_LIMIT,)).fetchall():
                hb_by_id.setdefault(str(row["worker_id"]), dict(row))

        lane_rows = [
            dict(row)
            for row in connection.execute(
                "SELECT CASE WHEN trigger IN ('intraday', 'live') THEN 'live' "
                "WHEN trigger = 'system' THEN 'analysis' ELSE 'main' END AS lane, "
                "SUM(CASE WHEN status = 'queued' THEN 1 ELSE 0 END) AS queued_count, "
                "SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END) AS running_count, "
                "MIN(CASE WHEN status = 'queued' THEN created_at ELSE NULL END) AS oldest_queued_at "
                "FROM jobs WHERE status IN ('queued', 'running') GROUP BY lane"
            ).fetchall()
        ]
        running_rows = [
            dict(row)
            for row in connection.execute(
                "SELECT CASE WHEN j.trigger IN ('intraday', 'live') THEN 'live' "
                "WHEN j.trigger = 'system' THEN 'analysis' ELSE 'main' END AS lane, "
                "j.created_at, j.started_at, j.lease_expires_at, "
                "MAX(s.started_at) AS max_stage_started_at, "
                "MAX(s.finished_at) AS max_stage_finished_at "
                "FROM jobs AS j LEFT JOIN job_stages AS s ON s.job_id = j.job_id "
                "WHERE j.status = 'running' GROUP BY j.job_id ORDER BY j.created_at ASC LIMIT ?",
                (_MAX_ACTIVE_JOBS_SCAN,),
            ).fetchall()
        ]

    runtime_map = SqliteJobQueue._read_worker_telemetry_map(
        db_path.parent / "runtime" / "worker-runtime.json"
    )
    heartbeats: list[WorkerLaneHeartbeat] = []
    for row in hb_by_id.values():
        entry = _matching_runtime_entry(runtime_map, row)
        raw_wid = str(row["worker_id"])
        lane = str(entry["lane"]) if entry and entry.get("lane") else infer_worker_lane(raw_wid)
        if lane not in _CANONICAL_LANES:
            lane = "main"
        lease_raw = entry.get("lease_seconds") if entry else None
        heartbeats.append(
            WorkerLaneHeartbeat(
                base_worker_id=base_worker_id(raw_wid, lane),
                lane=lane,
                status=str(row["status"] or ""),
                pid=row["pid"] if type(row["pid"]) is int else None,
                started_at=parse_utc_timestamp(row["started_at"]),
                last_seen_at=parse_utc_timestamp(row["last_seen_at"]),
                lease_seconds=int(lease_raw) if type(lease_raw) is int and lease_raw > 0 else None,
                requires_live_lane=(
                    lane == "main" and row["worker_version"] == LIVE_LANE_WORKER_VERSION
                ),
            )
        )

    backlog_by_lane = {
        str(row["lane"]): QueueLaneBacklog(
            lane=str(row["lane"]),
            queued=int(row["queued_count"] or 0),
            running=int(row["running_count"] or 0),
            oldest_queued_at=parse_utc_timestamp(row["oldest_queued_at"]),
        )
        for row in lane_rows
    }
    running_jobs: list[RunningJobProgress] = []
    for row in running_rows:
        candidates = [
            ts
            for col in ("started_at", "max_stage_started_at", "max_stage_finished_at")
            if (ts := parse_utc_timestamp(row[col])) is not None
        ]
        running_jobs.append(
            RunningJobProgress(
                lane=str(row["lane"]),
                last_progress_at=max(
                    candidates,
                    default=parse_utc_timestamp(row["created_at"]) or now_utc,
                ),
                lease_expires_at=parse_utc_timestamp(row["lease_expires_at"]),
            )
        )
    return WorkerSnapshot(
        heartbeats=tuple(heartbeats),
        queue_lanes=tuple(
            backlog_by_lane.get(lane, QueueLaneBacklog(lane=lane)) for lane in _CANONICAL_LANES
        ),
        running_jobs=tuple(running_jobs),
    )


def evaluate_worker_rule(
    snapshot: WorkerSnapshot,
    *,
    default_lease_seconds: int,
    now: datetime,
) -> RuleEvaluationResult:
    """Detect unhealthy heartbeats, unclaimed backlog, and lease-renewing stalls."""

    now_utc = _as_utc(now)
    fallback_lease = max(60, int(default_lease_seconds))
    healthy_lease: dict[str, int] = {}
    fallback_lane_lease: dict[str, int] = {}
    healthy_lanes: set[str] = set()
    unhealthy_lanes: set[str] = set()

    for hb in snapshot.heartbeats:
        if hb.status not in _LIVE_WORKER_STATUSES:
            continue
        lane = hb.lane if hb.lane in _CANONICAL_LANES else "main"
        lease = (
            max(60, hb.lease_seconds)
            if hb.lease_seconds and hb.lease_seconds > 0
            else fallback_lease
        )
        age = worker_age_seconds(now_utc, _as_utc(hb.last_seen_at) if hb.last_seen_at else None)
        if age is not None and age <= WORKER_HEARTBEAT_MAX_AGE_SECONDS:
            healthy_lanes.add(lane)
            healthy_lease[lane] = lease
        else:
            unhealthy_lanes.add(lane)
            fallback_lane_lease.setdefault(lane, lease)
        if hb.requires_live_lane:
            unhealthy_lanes.add("live")

    lease_by_lane = {
        lane: healthy_lease.get(lane, fallback_lane_lease.get(lane, fallback_lease))
        for lane in _CANONICAL_LANES
    }
    stalled = unhealthy_lanes - healthy_lanes

    for summary in snapshot.queue_lanes:
        lane = summary.lane
        if lane not in lease_by_lane or summary.queued <= 0 or summary.oldest_queued_at is None:
            continue
        age = worker_age_seconds(now_utc, _as_utc(summary.oldest_queued_at))
        if (
            age is None
            or (lane not in healthy_lanes and age > WORKER_HEARTBEAT_MAX_AGE_SECONDS)
            or (
                lane in healthy_lanes
                and summary.running == 0
                and age > max(lease_by_lane[lane], WORKER_HEARTBEAT_MAX_AGE_SECONDS)
            )
        ):
            stalled.add(lane)

    for job in snapshot.running_jobs:
        lane = job.lane if job.lane in lease_by_lane else "main"
        age = worker_age_seconds(now_utc, _as_utc(job.last_progress_at))
        if (
            age is None
            or age > lease_by_lane[lane]
            or (job.lease_expires_at is not None and _as_utc(job.lease_expires_at) <= now_utc)
        ):
            stalled.add(lane)

    active = tuple(
        ObservedIssue(
            "worker_stalled",
            f"worker:{lane}",
            "degraded" if lane == "analysis" else "outage",
            now_utc,
        )
        for lane in _CANONICAL_LANES
        if lane in stalled
    )
    return RuleEvaluationResult(succeeded=True, active=active)


def read_account_refresh_window(
    trading_db: SqliteDatabase | Path,
    *,
    since: datetime,
    page_size: int = _ACCOUNT_PAGE_SIZE,
    deadline: float | None = None,
) -> list[AccountRefreshEvent]:
    """Read all terminal refresh jobs since ``since`` via indexed keyset pagination."""

    since_utc = _as_utc(since)
    cutoff_sql = _cutoff_sql(since_utc)
    bounded_page = max(1, min(int(page_size), 2000))
    raw_rows: list[dict[str, Any]] = []

    with _open_required_sqlite_tables(trading_db, ("jobs",), deadline=deadline) as connection:
        for scope in _ACCOUNT_REFRESH_SCOPES:
            cursor: tuple[str, str, str] | None = None
            while True:
                _check_deadline(deadline, "account refresh read budget exceeded")
                if cursor is None:
                    rows = connection.execute(
                        _ACCOUNT_WINDOW_FIRST_SQL, (scope, cutoff_sql, bounded_page)
                    ).fetchall()
                else:
                    rows = connection.execute(
                        _ACCOUNT_WINDOW_NEXT_SQL,
                        (
                            scope,
                            cutoff_sql,
                            cursor[0],
                            cursor[0],
                            cursor[1],
                            cursor[2],
                            bounded_page,
                        ),
                    ).fetchall()
                if not rows:
                    break
                raw_rows.extend(dict(row) for row in rows)
                if len(rows) < bounded_page:
                    break
                tail = rows[-1]
                cursor = (str(tail["observed_at"]), str(tail["created_at"]), str(tail["job_id"]))

    events: list[AccountRefreshEvent] = []
    for row in raw_rows:
        _check_deadline(deadline, "account refresh parse budget exceeded")
        job_id = str(row["job_id"] or "")
        observed_at = parse_utc_timestamp(row["observed_at"])
        if not job_id or observed_at is None or observed_at < since_utc:
            continue
        events.append(
            AccountRefreshEvent(
                job_id,
                str(row["scope"]),
                bool(row["skip_sync"]),
                str(row["status"]),
                observed_at,
                parse_utc_timestamp(row["created_at"]) or observed_at,
            )
        )
    events.sort(key=lambda item: (item.observed_at, item.created_at, item.job_id))
    return events


def _account_event_relevant(scope_name: str, event: AccountRefreshEvent) -> bool:
    if scope_name == "accounts":
        return event.scope in {"all", "accounts"} and not event.skip_sync
    if scope_name == "performance":
        return event.scope == "performance" or (
            event.scope in {"all", "accounts"} and event.status == "succeeded"
        )
    return event.scope == "cfd"


def missing_account_refresh_scopes(
    trading_db: SqliteDatabase | Path,
    active_issues: Sequence[DiagnosticIssue],
    events: Sequence[AccountRefreshEvent],
    *,
    window_start: datetime,
    deadline: float | None = None,
) -> tuple[str, ...]:
    """Return active account refresh scopes whose prior failure evidence cannot be observed."""

    window_utc = _as_utc(window_start)
    active = {
        issue.subject.removeprefix("refresh:"): _as_utc(issue.first_seen_at)
        for issue in active_issues
        if issue.issue_code == "account_refresh_failed" and issue.subject.startswith("refresh:")
    }
    if not active:
        return ()
    missing: list[str] = []
    pre_window: list[tuple[str, datetime, tuple[str, ...], bool]] = []
    for scope_name, _, job_scopes, require_sync in _ACCOUNT_SCOPE_SPECS:
        first_seen = active.get(scope_name)
        if first_seen is None or any(_account_event_relevant(scope_name, ev) for ev in events):
            continue
        (
            missing.append(scope_name)
            if first_seen >= window_utc
            else pre_window.append((scope_name, first_seen, job_scopes, require_sync))
        )
    if pre_window:
        upper_sql = _upper_sql(window_utc)
        with _open_required_sqlite_tables(trading_db, ("jobs",), deadline=deadline) as conn:
            for scope_name, first_seen, job_scopes, require_sync in pre_window:
                lower_sql = _cutoff_sql(first_seen)
                found = False
                for job_scope in job_scopes:
                    _check_deadline(deadline, "account refresh prior evidence budget exceeded")
                    row = conn.execute(
                        _ACCOUNT_PRIOR_EVIDENCE_SQL,
                        (job_scope, lower_sql, upper_sql, int(require_sync)),
                    ).fetchone()
                    if (
                        row
                        and (obs := parse_utc_timestamp(row["observed_at"]))
                        and obs >= first_seen
                    ):
                        found = True
                        break
                if not found:
                    missing.append(scope_name)
    return tuple(missing)


def evaluate_account_refresh_window(
    events: Sequence[AccountRefreshEvent],
    *,
    now: datetime,
    missing_scopes: Sequence[str] = (),
) -> RuleEvaluationResult:
    """Group chronological refresh jobs into contiguous failure segments per scope."""

    _ = _as_utc(now)
    ordered = sorted(events, key=lambda item: (item.observed_at, item.created_at, item.job_id))
    segments: list[IncidentSegment] = []
    leading_resolutions: dict[str, datetime] = {}

    for scope_name, impact, _, _ in _ACCOUNT_SCOPE_SPECS:
        subject = f"refresh:{scope_name}"
        saw_success = False
        leading_success_at: datetime | None = None
        current_start: AccountRefreshEvent | None = None
        current_last: AccountRefreshEvent | None = None
        current_is_leading = False

        for event in ordered:
            if not _account_event_relevant(scope_name, event):
                continue
            if event.status == "succeeded":
                if current_start is not None:
                    segments.append(
                        IncidentSegment(
                            "account_refresh_failed",
                            subject,
                            impact,
                            f"job:{current_start.job_id}:{scope_name}",
                            current_start.observed_at,
                            event.observed_at,
                            event.observed_at,
                            current_is_leading,
                        )
                    )
                    current_start = current_last = None
                elif not saw_success:
                    leading_success_at = event.observed_at
                saw_success = True
            else:
                if current_start is None:
                    current_start = event
                    current_is_leading = not saw_success
                current_last = event

        if current_start is not None and current_last is not None:
            segments.append(
                IncidentSegment(
                    "account_refresh_failed",
                    subject,
                    impact,
                    f"job:{current_start.job_id}:{scope_name}",
                    current_start.observed_at,
                    current_last.observed_at,
                    None,
                    current_is_leading,
                )
            )
        if leading_success_at is not None:
            leading_resolutions[issue_dedup_key("account_refresh_failed", subject)] = (
                leading_success_at
            )

    return RuleEvaluationResult(
        succeeded=True,
        mode="windowed",
        segments=tuple(segments),
        leading_resolutions=leading_resolutions,
        missing_subjects=tuple(missing_scopes),
    )


def read_volume_available_bytes(
    roots: Sequence[Path],
    *,
    statvfs: Callable[[Path], Any] | None = None,
) -> int | None:
    """Return minimum available bytes across the volumes hosting ``roots``, or None on failure."""

    if not roots:
        return None
    statvfs_fn = os.statvfs if statvfs is None else statvfs
    min_available: int | None = None
    for path in dict.fromkeys(root.expanduser().resolve() for root in roots):
        try:
            info = statvfs_fn(path)
        except OSError:
            return None
        frsize = int(getattr(info, "f_frsize", 0) or getattr(info, "f_bsize", 0))
        blocks = int(getattr(info, "f_blocks", 0))
        bavail = int(getattr(info, "f_bavail", -1))
        if frsize <= 0 or blocks <= 0 or bavail < 0:
            return None
        available = bavail * frsize
        min_available = available if min_available is None else min(min_available, available)
    return min_available


def evaluate_disk_space_rule(
    available_bytes: int | None,
    *,
    budget_bytes: int | None = None,
    now: datetime,
) -> RuleEvaluationResult:
    """Evaluate volume headroom against storage_budget thresholds; missing sample degrades."""

    if available_bytes is None or type(available_bytes) is not int or available_bytes < 0:
        return RuleEvaluationResult(succeeded=False)
    limit = configured_budget() if budget_bytes is None else int(budget_bytes)
    if limit <= 0:
        raise ValueError("storage budget must be positive")
    status = budget_status(max(0, limit - available_bytes), limit)
    if status in {"ok", "watch"}:
        return RuleEvaluationResult(succeeded=True, active=())
    impact = "degraded" if status == "warning" else "outage"
    return RuleEvaluationResult(
        succeeded=True,
        active=(ObservedIssue("disk_space_low", "storage:installation", impact, _as_utc(now)),),
    )


def evaluate_backup_rule(policy: BackupPolicy, *, now: datetime) -> RuleEvaluationResult:
    """Evaluate backup freshness: inert when unconfigured, immediate on first overdue."""

    if not policy.configured:
        return RuleEvaluationResult(succeeded=True, active=())
    now_utc = _as_utc(now)
    anchor = policy.last_success_at or policy.configured_at
    overdue = anchor is None or now_utc > _as_utc(anchor) + timedelta(
        seconds=max(1, int(policy.expected_interval_seconds)) + max(0, int(policy.grace_seconds))
    )
    if not overdue:
        return RuleEvaluationResult(succeeded=True, active=())
    return RuleEvaluationResult(
        succeeded=True,
        active=(ObservedIssue("backup_overdue", "backup:state", "outage", now_utc),),
    )


def read_assistant_conversations_window(
    trading_db: SqliteDatabase | Path,
    *,
    since: datetime,
    page_size: int = _CONVERSATION_PAGE_SIZE,
    entry_chunk_size: int = _ENTRY_CHUNK_SIZE,
    deadline: float | None = None,
) -> list[PersistedConversationChain]:
    """Read recent MaxAI current heads and retained branches, deduplicating shared entries."""

    since_utc = _as_utc(since)
    cutoff_sql = _cutoff_sql(since_utc)
    conv_page = max(1, min(int(page_size), 500))
    chunk_cap = max(1, min(int(entry_chunk_size), 2000))
    tips: dict[str, tuple[str, bool]] = {}
    raw_entries: dict[str, tuple[str | None, str, str]] = {}
    chain_entry_ids: list[tuple[str, bool, list[str]]] = []

    with _open_required_sqlite_tables(
        trading_db,
        ("assistant_conversations", "assistant_conversation_entries"),
        deadline=deadline,
    ) as connection:
        cursor: tuple[str, str] | None = None
        while True:
            _check_deadline(deadline, "assistant conversation read budget exceeded")
            if cursor is None:
                rows = connection.execute(
                    _CONVERSATION_FIRST_SQL, (cutoff_sql, conv_page)
                ).fetchall()
            else:
                rows = connection.execute(
                    _CONVERSATION_NEXT_SQL, (cutoff_sql, cursor[0], cursor[1], conv_page)
                ).fetchall()
            if not rows:
                break
            cursor = (str(rows[-1]["updated_at"]), str(rows[-1]["conversation_id"]))
            for row in rows:
                _check_deadline(deadline, "assistant tip parse budget exceeded")
                cid = str(row["conversation_id"] or "")
                parsed_updated = parse_utc_timestamp(row["updated_at"])
                if not cid or (parsed_updated is not None and parsed_updated < since_utc):
                    continue
                record_payload = _parse_json(row["record_json"], {})
                has_deferred = (
                    isinstance(record_payload, dict)
                    and record_payload.get("deferred_tool_requests") is not None
                )
                head_id = row["head_id"]
                if isinstance(head_id, str) and head_id:
                    prev = tips.get(head_id)
                    tips[head_id] = (
                        prev[0] if prev else cid,
                        (prev[1] if prev else False) or has_deferred,
                    )
                branch_list = _parse_json(row["branches_json"], [])
                if isinstance(branch_list, list):
                    for branch_tip in branch_list:
                        if isinstance(branch_tip, str) and branch_tip and branch_tip not in tips:
                            tips[branch_tip] = (cid, False)
            if len(rows) < conv_page:
                break

        for tip_id, (cid, has_deferred) in tips.items():
            ids_rev: list[str] = []
            seen_ids: set[str] = set()
            cur_id: str | None = tip_id
            while cur_id is not None and cur_id not in seen_ids:
                _check_deadline(deadline, "assistant entry chain read budget exceeded")
                if cur_id in raw_entries:
                    while cur_id is not None and cur_id not in seen_ids and cur_id in raw_entries:
                        seen_ids.add(cur_id)
                        ids_rev.append(cur_id)
                        cur_id = raw_entries[cur_id][0]
                    continue
                chunk = connection.execute(
                    "WITH RECURSIVE chain(entry_id, parent_id, entry_json, created_at, depth) AS ("
                    "SELECT entry_id, parent_id, entry_json, created_at, 0 "
                    "FROM assistant_conversation_entries WHERE entry_id = ? "
                    "UNION ALL "
                    "SELECT e.entry_id, e.parent_id, e.entry_json, e.created_at, chain.depth + 1 "
                    "FROM assistant_conversation_entries AS e JOIN chain ON e.entry_id = chain.parent_id "
                    "WHERE chain.depth + 1 < ?) "
                    "SELECT entry_id, parent_id, entry_json, created_at FROM chain ORDER BY depth ASC",
                    (cur_id, chunk_cap),
                ).fetchall()
                if not chunk:
                    break
                next_parent: str | None = None
                for item in chunk:
                    eid = str(item["entry_id"])
                    if eid in seen_ids:
                        next_parent = None
                        break
                    parent = item["parent_id"]
                    parent_id = str(parent) if isinstance(parent, str) and parent else None
                    raw_entries.setdefault(
                        eid, (parent_id, str(item["entry_json"]), str(item["created_at"]))
                    )
                    seen_ids.add(eid)
                    ids_rev.append(eid)
                    next_parent = parent_id
                    if parent_id is not None and parent_id in raw_entries:
                        break
                cur_id = next_parent
            ids_rev.reverse()
            if ids_rev:
                chain_entry_ids.append((cid, has_deferred, ids_rev))

    decoded_entries: dict[str, dict[str, Any]] = {}
    for entry_id, (_, entry_json, created_at) in raw_entries.items():
        _check_deadline(deadline, "assistant decode budget exceeded")
        payload = _parse_json(entry_json, None)
        if isinstance(payload, dict):
            payload.setdefault("id", entry_id)
            payload["_stored_created_at"] = created_at
            decoded_entries[entry_id] = payload

    return [
        PersistedConversationChain(cid, has_deferred, parsed)
        for cid, has_deferred, ids in chain_entry_ids
        if (parsed := tuple(decoded_entries[eid] for eid in ids if eid in decoded_entries))
    ]


def _split_conversation_turns(
    entries: Sequence[Mapping[str, Any]],
) -> list[list[Mapping[str, Any]]]:
    turns: list[list[Mapping[str, Any]]] = []
    current: list[Mapping[str, Any]] = []
    current_run_id: str | None = None
    for entry in entries:
        message = entry.get("message")
        if not isinstance(message, Mapping):
            continue
        run_id_raw = message.get("run_id")
        run_id = str(run_id_raw) if isinstance(run_id_raw, str) and run_id_raw else None
        parts = message.get("parts")
        has_user_prompt = (
            message.get("kind") == "request"
            and isinstance(parts, Sequence)
            and any(
                isinstance(part, Mapping) and part.get("part_kind") == "user-prompt"
                for part in parts
            )
        )
        starts_new_turn = (
            not current
            or (run_id is not None and current_run_id is not None and run_id != current_run_id)
            or (has_user_prompt and (run_id is None or run_id != current_run_id))
        )
        if starts_new_turn:
            if current:
                turns.append(current)
            current, current_run_id = [entry], run_id
        else:
            current.append(entry)
            if current_run_id is None and run_id is not None:
                current_run_id = run_id
    if current:
        turns.append(current)
    return turns


@dataclass(frozen=True, slots=True)
class _ToolCallRecord:
    tool_call_id: str
    tool_name: str
    call_entry_index: int
    target_key: str | None
    primary_objects: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _PendingToolFailure:
    tool_name: str
    tool_call_id: str | None
    failure_entry_index: int
    is_retry_prompt: bool
    target_key: str | None
    primary_objects: dict[str, Any]


def _normalize_value(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip().lower()
    if isinstance(value, Mapping):
        return {str(k).strip().lower(): _normalize_value(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_normalize_value(item) for item in value]
    return value


def _normalize_tool_args(raw_args: Any) -> tuple[str | None, dict[str, Any]]:
    if raw_args is None:
        return None, {}
    parsed = raw_args
    if isinstance(raw_args, str):
        stripped = raw_args.strip()
        if not stripped:
            return None, {}
        parsed = _parse_json(stripped, None)
        if parsed is None:
            return stripped, {}
    if isinstance(parsed, Mapping):
        if len(parsed) == 1 and isinstance(parsed.get("args"), Mapping):
            parsed = parsed["args"]
        normalized = _normalize_value(parsed)
        primary = {
            key: normalized[key]
            for key in _TOOL_PRIMARY_OBJECT_KEYS
            if key in normalized and normalized[key] not in (None, "", [])
        }
        return json.dumps(normalized, separators=(",", ":"), sort_keys=True), primary
    return json.dumps(_normalize_value(parsed), separators=(",", ":"), sort_keys=True), {}


def _has_conflicting_primary_object(
    failed_objects: Mapping[str, Any],
    success_objects: Mapping[str, Any],
) -> bool:
    return any(
        failed_objects[key] != success_objects[key]
        for key in failed_objects.keys() & success_objects.keys()
    )


def _entry_timestamp(entry: Mapping[str, Any], fallback: datetime) -> datetime:
    message = entry.get("message")
    if isinstance(message, Mapping) and (parsed := parse_utc_timestamp(message.get("timestamp"))):
        return parsed
    return parse_utc_timestamp(entry.get("_stored_created_at")) or fallback


def _turn_identity(
    entries: Sequence[Mapping[str, Any]],
    *,
    conversation_id: str,
    fallback_now: datetime,
) -> tuple[str, bool]:
    for entry in reversed(entries):
        message = entry.get("message")
        if isinstance(message, Mapping):
            run_id_raw = message.get("run_id")
            if isinstance(run_id_raw, str) and run_id_raw.strip():
                return f"run:{run_id_raw.strip()}", True
    last_entry_id = str(entries[-1].get("id") or "").strip()
    if last_entry_id:
        return f"entry:{last_entry_id}", True
    return (
        f"anon:{conversation_id}:{len(entries)}:{_entry_timestamp(entries[0], fallback_now).isoformat()}",
        False,
    )


def _seq(value: Any) -> Sequence[Any]:
    return value if isinstance(value, Sequence) and not isinstance(value, (str, bytes)) else ()


def _analyze_turn(
    *,
    turn_key: str,
    entries: Sequence[Mapping[str, Any]],
    is_head_turn: bool,
    has_deferred_approval: bool,
    fallback_now: datetime,
    cutoff: datetime | None,
) -> PointInTimeEvent | None:
    if not entries:
        return None
    timestamps: list[datetime] = []
    calls_by_id: dict[str, _ToolCallRecord] = {}
    unrecovered: list[_PendingToolFailure] = []
    had_tool_failure = had_retry_feedback = had_model_retry = False
    first_failure_ts: datetime | None = None

    def note_failure(ts: datetime) -> None:
        nonlocal first_failure_ts
        if first_failure_ts is None or ts < first_failure_ts:
            first_failure_ts = ts

    def add_pending(
        entry_index: int,
        tool_name: str,
        call_id: str | None,
        call_rec: _ToolCallRecord | None,
        is_retry_prompt: bool,
        ts: datetime,
    ) -> None:
        nonlocal had_tool_failure
        had_tool_failure = True
        unrecovered.append(
            _PendingToolFailure(
                tool_name,
                call_id,
                entry_index,
                is_retry_prompt,
                call_rec.target_key if call_rec else None,
                call_rec.primary_objects if call_rec else {},
            )
        )
        note_failure(ts)

    def recover_matching(
        tool_name: str,
        call_id: str | None,
        entry_index: int,
        call_rec: _ToolCallRecord | None,
    ) -> None:
        target = call_rec.target_key if call_rec else None
        primary = call_rec.primary_objects if call_rec else {}
        exact: list[int] = []
        corrective: list[int] = []
        for idx, pending in enumerate(unrecovered):
            if pending.tool_name != tool_name:
                continue
            same_id = bool(call_id and pending.tool_call_id == call_id)
            after = same_id or (
                (call_rec.call_entry_index if call_rec else entry_index)
                > pending.failure_entry_index
            )
            if not after:
                continue
            if same_id or (
                pending.target_key is not None
                and target is not None
                and pending.target_key == target
            ):
                exact.append(idx)
            elif (pending.target_key is None and target is None) or (
                pending.is_retry_prompt
                and not _has_conflicting_primary_object(pending.primary_objects, primary)
            ):
                corrective.append(idx)
        for idx in reversed(exact) if exact else corrective[:1]:
            unrecovered.pop(idx)

    for entry_index, entry in enumerate(entries):
        msg_ts = _entry_timestamp(entry, fallback_now)
        timestamps.append(msg_ts)
        message = entry.get("message")
        if not isinstance(message, Mapping):
            continue
        if _seq(message.get("failed_attempts")):
            had_model_retry = True
            note_failure(msg_ts)
        for part in _seq(message.get("parts")):
            if not isinstance(part, Mapping):
                continue
            part_kind = str(part.get("part_kind") or "")
            part_ts = parse_utc_timestamp(part.get("timestamp")) or msg_ts
            call_id_raw = part.get("tool_call_id")
            call_id = (
                call_id_raw.strip()
                if isinstance(call_id_raw, str) and call_id_raw.strip()
                else None
            )
            if part_kind == "tool-call" and call_id:
                tool_name = str(part.get("tool_name") or "unknown").strip() or "unknown"
                target_key, primary = _normalize_tool_args(part.get("args"))
                calls_by_id[call_id] = _ToolCallRecord(
                    call_id, tool_name, entry_index, target_key, primary
                )
            elif part_kind == "tool-return":
                outcome = str(part.get("outcome") or "success").strip().lower()
                tool_name = str(part.get("tool_name") or "unknown").strip() or "unknown"
                call_rec = calls_by_id.get(call_id) if call_id else None
                if outcome in _FAILED_TOOL_OUTCOMES:
                    add_pending(
                        entry_index, tool_name, call_id, call_rec, outcome == "retried", part_ts
                    )
                elif outcome == "success":
                    recover_matching(tool_name, call_id, entry_index, call_rec)
            elif part_kind == "retry-prompt":
                tool_name = str(part.get("tool_name") or "__output__").strip() or "__output__"
                call_rec = calls_by_id.get(call_id) if call_id else None
                add_pending(entry_index, tool_name, call_id, call_rec, True, part_ts)
            elif part_kind == "retry-feedback":
                had_retry_feedback = True
                note_failure(part_ts)

    final_message = entries[-1].get("message")
    if not isinstance(final_message, Mapping):
        return None
    final_kind = str(final_message.get("kind") or "")
    final_state = str(final_message.get("state") or "complete").strip().lower()
    final_finish_raw = final_message.get("finish_reason")
    final_finish = str(final_finish_raw).strip().lower() if final_finish_raw is not None else None
    has_text = any(
        isinstance(p, Mapping)
        and p.get("part_kind") == "text"
        and bool(str(p.get("content") or "").strip())
        for p in _seq(final_message.get("parts"))
    )
    turn_failed = (
        final_kind != "response"
        or final_state in {"incomplete", "interrupted"}
        or final_finish == "error"
        or (
            not has_text
            and not (is_head_turn and has_deferred_approval)
            and final_finish not in {None, "stop"}
            and (had_tool_failure or had_model_retry or final_finish == "tool_call")
        )
    )
    end_ts = max(timestamps)
    if cutoff is not None and end_ts < cutoff:
        return None
    fp = sha256(turn_key.encode()).hexdigest()[:24]
    if turn_failed:
        return PointInTimeEvent(
            "assistant_turn_failed", "assistant:chat", "outage", f"turn:{fp}", end_ts, end_ts
        )
    if had_tool_failure and unrecovered:
        return PointInTimeEvent(
            "assistant_tool_partial_failure",
            "assistant:chat",
            "degraded",
            f"partial:{fp}",
            end_ts,
            end_ts,
        )
    if had_tool_failure or had_retry_feedback or had_model_retry:
        start = min(first_failure_ts or min(timestamps), end_ts)
        return PointInTimeEvent(
            "assistant_turn_recovered", "assistant:chat", "minor", fp, start, end_ts
        )
    return None


def _has_terminal_evidence(
    entries: Sequence[Mapping[str, Any]],
    *,
    is_head_turn: bool,
    has_deferred_approval: bool,
) -> bool:
    if not entries or not isinstance(msg := entries[-1].get("message"), Mapping):
        return False
    if (
        str(msg.get("kind") or "") == "response"
        or str(msg.get("state") or "complete").strip().lower() in {"incomplete", "interrupted"}
        or (is_head_turn and has_deferred_approval)
        or len(entries) > 1
        or bool(_seq(msg.get("failed_attempts")))
    ):
        return True
    return any(
        isinstance(p, Mapping)
        and str(p.get("part_kind") or "") in {"tool-return", "retry-prompt", "retry-feedback"}
        for p in _seq(msg.get("parts"))
    )


def read_model_limit_events(
    source: SqliteDatabase | Path, since: datetime, deadline: float
) -> tuple[PointInTimeEvent, ...]:
    with _open_required_sqlite_tables(source, ("model_limit_events",), deadline=deadline) as db:
        events = []
        for period, timestamp in db.execute(
            "SELECT period, occurred_at FROM model_limit_events WHERE occurred_at >= ?",
            (since.isoformat(),),
        ):
            at = datetime.fromisoformat(timestamp)
            subject = "model:daily" if len(period) == 10 else "model:monthly"
            events.append(
                PointInTimeEvent("model_spend_limit", subject, "degraded", period, at, at)
            )
        return tuple(events)


def evaluate_assistant_rule(
    chains: Sequence[PersistedConversationChain],
    *,
    now: datetime,
    window_start: datetime | None = None,
) -> RuleEvaluationResult:
    """Emit deterministic point-in-time events for saved MaxAI failures and recoveries."""

    now_utc = _as_utc(now)
    cutoff = _as_utc(window_start) if window_start is not None else None
    point_in_time: list[PointInTimeEvent] = []
    seen_turns: set[str] = set()
    candidates: list[tuple[tuple[str, ...], str, bool, list[Mapping[str, Any]], bool, bool]] = []

    for chain in chains:
        turns = _split_conversation_turns(chain.entries)
        for index, turn_entries in enumerate(turns):
            is_head = index == len(turns) - 1
            if not _has_terminal_evidence(
                turn_entries,
                is_head_turn=is_head,
                has_deferred_approval=chain.has_deferred_approval,
            ):
                continue
            raw_ids = tuple(
                eid for entry in turn_entries if (eid := str(entry.get("id") or "").strip())
            )
            entry_ids = raw_ids if len(raw_ids) == len(turn_entries) else ()
            turn_key, is_stable = _turn_identity(
                turn_entries, conversation_id=chain.conversation_id, fallback_now=now_utc
            )
            candidates.append(
                (entry_ids, turn_key, is_stable, turn_entries, is_head, chain.has_deferred_approval)
            )

    strict_prefixes = {
        ids[:k] for ids, *_ in candidates if len(ids) > 1 for k in range(1, len(ids))
    }

    for entry_ids, turn_key, is_stable, turn_entries, is_head, has_deferred in sorted(
        candidates,
        key=lambda c: (
            not (
                isinstance(m := c[3][-1].get("message"), Mapping)
                and str(m.get("kind") or "") == "response"
            ),
            -len(c[3]),
            not c[5],
        ),
    ):
        if entry_ids and entry_ids in strict_prefixes:
            continue
        if is_stable and turn_key in seen_turns:
            continue
        if is_stable:
            seen_turns.add(turn_key)
        event = _analyze_turn(
            turn_key=turn_key,
            entries=turn_entries,
            is_head_turn=is_head,
            has_deferred_approval=has_deferred,
            fallback_now=now_utc,
            cutoff=cutoff,
        )
        if event is not None:
            point_in_time.append(event)

    point_in_time.sort(key=lambda evt: (evt.resolved_at, evt.issue_code, evt.fingerprint))
    return RuleEvaluationResult(succeeded=True, point_in_time=tuple(point_in_time))


def evaluate_service_restarts_rule(
    store: Any,
    *,
    now: datetime,
    services: Sequence[str] = ("api", "worker"),
    window_seconds: int = SERVICE_RESTART_WINDOW_SECONDS,
    threshold: int = SERVICE_RESTART_THRESHOLD,
    deadline: float | None = None,
) -> RuleEvaluationResult:
    """Derive active and ended restart-loop intervals from persisted service start timestamps."""

    now_utc = _as_utc(now)
    window = timedelta(seconds=max(1, window_seconds))
    min_count = max(2, int(threshold))
    lookback = max(_SERVICE_RESTART_LOOKBACK_SECONDS, max(1, window_seconds))
    segments: list[IncidentSegment] = []
    leading_resolutions: dict[str, datetime] = {}

    for service_name in services:
        clean_service = _sanitize_key(service_name)
        subject = f"service:{clean_service}"
        starts = store.recent_service_starts(
            service_name, now=now_utc, window_seconds=lookback, deadline=deadline
        )
        merged: list[list[datetime]] = []
        for idx in range(min_count - 1, len(starts)):
            burst_start = _as_utc(starts[idx])
            window_origin = _as_utc(starts[idx - (min_count - 1)])
            if burst_start - window_origin > window:
                continue
            burst_end = window_origin + window
            if merged and burst_start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], burst_end)
            else:
                merged.append([burst_start, burst_end])

        if not merged:
            leading_resolutions[issue_dedup_key("service_restart_loop", subject)] = now_utc
            continue
        for idx, (seg_start, seg_end) in enumerate(merged):
            segments.append(
                IncidentSegment(
                    "service_restart_loop",
                    subject,
                    "outage",
                    f"restart:{clean_service}:{_iso_utc(seg_start)}",
                    seg_start,
                    min(now_utc, seg_end),
                    None if now_utc <= seg_end else seg_end,
                    is_leading=(idx == 0),
                )
            )

    return RuleEvaluationResult(
        succeeded=True,
        mode="windowed",
        segments=tuple(segments),
        leading_resolutions=leading_resolutions,
    )


def _process_alive(pid: int) -> bool:
    if pid <= 0 or pid > _MAX_WEB_PID:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


def _parse_iso_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            return None
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def classify_sqlite_runtime_status(
    info: sqlite_version.SqliteRuntimeInfo | None,
) -> RuntimeSafetyStatus:
    """Map evaluated SQLite runtime identity onto the tri-state admin safety model."""

    if info is None:
        return "unknown"
    if info.allowed and info.status in {"ok", "backport"}:
        return "ok"
    if info.status == "affected":
        return "degraded"
    return "unknown"


def read_host_guard_status_readonly(
    data_root: Path,
    *,
    now: datetime | None = None,
) -> RuntimeSafetyStatus:
    """Read live web Host guard enforcement status from web-runtime.json without locks."""

    now_utc = _as_utc(now or datetime.now(UTC))
    path = data_root.expanduser().resolve() / "runtime" / _WEB_RUNTIME_FILENAME
    try:
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return "unknown"
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            file_stat = os.fstat(stream.fileno())
            if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_size > _MAX_WEB_RUNTIME_BYTES:
                return "unknown"
            raw = stream.read(_MAX_WEB_RUNTIME_BYTES + 1)
        if len(raw) > _MAX_WEB_RUNTIME_BYTES:
            return "unknown"
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, TypeError, RecursionError):
        return "unknown"
    if not isinstance(payload, dict) or payload.get("schema") != 1:
        return "unknown"
    if payload.get("status") != "running":
        return "unknown"
    pid = payload.get("pid")
    if type(pid) is not int or pid <= 0 or pid > _MAX_WEB_PID:
        return "unknown"
    host = payload.get("host")
    if isinstance(host, str) and host.strip() == socket.gethostname() and not _process_alive(pid):
        return "unknown"
    last_seen = _parse_iso_utc(payload.get("last_seen_at"))
    if last_seen is None:
        return "unknown"
    age_seconds = (now_utc - last_seen).total_seconds()
    if age_seconds < -CLOCK_SKEW_TOLERANCE_SECONDS or age_seconds > _WEB_HEARTBEAT_MAX_AGE_SECONDS:
        return "unknown"
    guard = payload.get("host_guard")
    if guard == "ok":
        return "ok"
    if guard == "degraded":
        return "degraded"
    return "unknown"


def read_worker_sqlite_status_readonly(
    data_root: Path,
    *,
    now: datetime | None = None,
    deadline: float | None = None,
) -> RuntimeSafetyStatus:
    """Read live worker SQLite safety status read-only without product queue locks."""

    now_utc = _as_utc(now or datetime.now(UTC))
    resolved_root = data_root.expanduser().resolve()
    trading_db = resolved_root / "trading_max.db"
    try:
        with open_readonly_sqlite(trading_db, busy_timeout_ms=200, deadline=deadline) as conn:
            if conn is None:
                return "unknown"
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'worker_heartbeats'"
            ).fetchone()
            if has_table is None:
                return "unknown"
            rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT worker_id, status, started_at, last_seen_at, pid "
                    "FROM worker_heartbeats "
                    "WHERE status IN ('starting', 'idle', 'running') "
                    "ORDER BY last_seen_at DESC, worker_id ASC LIMIT ?",
                    (_WORKER_SQLITE_HEARTBEAT_LIMIT,),
                ).fetchall()
            ]
    except (sqlite3.Error, OSError, TimeoutError, ValueError):
        return "unknown"

    live_rows: list[dict[str, Any]] = []
    saw_unknown = False
    for row in rows:
        last_seen = _parse_iso_utc(row["last_seen_at"])
        if last_seen is None:
            saw_unknown = True
            continue
        age_seconds = worker_age_seconds(now_utc, last_seen)
        if age_seconds is not None and age_seconds <= WORKER_HEARTBEAT_MAX_AGE_SECONDS:
            live_rows.append(row)
    if not live_rows:
        return "unknown"

    try:
        workers = SqliteJobQueue._read_worker_sqlite_map(
            resolved_root / "runtime" / "worker-sqlite.json"
        )
    except (OSError, UnicodeDecodeError, ValueError, TypeError, RecursionError):
        return "unknown"

    for row in live_rows:
        entry = workers.get(str(row["worker_id"]))
        if not SqliteJobQueue._matches_worker_identity(
            entry, row["worker_id"], row["pid"], row["started_at"]
        ):
            saw_unknown = True
            continue
        validated = SqliteJobQueue._validate_sqlite_entry(entry)
        if validated is None:
            saw_unknown = True
            continue
        try:
            info = sqlite_version.evaluate_sqlite_version(
                validated["version"], validated["source_id"]
            )
        except (ValueError, TypeError):
            saw_unknown = True
            continue
        verdict = classify_sqlite_runtime_status(info)
        if verdict == "degraded":
            return "degraded"
        if verdict == "unknown":
            saw_unknown = True
    return "unknown" if saw_unknown else "ok"


def read_runtime_safety(
    data_root: Path,
    *,
    now: datetime | None = None,
    deadline: float | None = None,
    api_sqlite_info: sqlite_version.SqliteRuntimeInfo | None = None,
) -> RuntimeSafetyChecks:
    """Assemble tri-state runtime safety indicators without raising or blocking."""

    now_utc = _as_utc(now or datetime.now(UTC))
    try:
        resolved_api_info = (
            api_sqlite_info
            if api_sqlite_info is not None
            else sqlite_version.get_sqlite_runtime_info()
        )
        api_status = classify_sqlite_runtime_status(resolved_api_info)
    except Exception:
        api_status = "unknown"
    return RuntimeSafetyChecks(
        host_guard=read_host_guard_status_readonly(data_root, now=now_utc),
        api_sqlite=api_status,
        worker_sqlite=read_worker_sqlite_status_readonly(data_root, now=now_utc, deadline=deadline),
    )


__all__ = [
    "DEFAULT_RECENT_WINDOW_HOURS",
    "SERVICE_RESTART_THRESHOLD",
    "SERVICE_RESTART_WINDOW_SECONDS",
    "WORKER_HEARTBEAT_MAX_AGE_SECONDS",
    "AccountRefreshEvent",
    "PersistedConversationChain",
    "QueueLaneBacklog",
    "RunningJobProgress",
    "WorkerLaneHeartbeat",
    "WorkerSnapshot",
    "classify_sqlite_runtime_status",
    "evaluate_account_refresh_window",
    "evaluate_assistant_rule",
    "evaluate_backup_rule",
    "evaluate_disk_space_rule",
    "evaluate_freshness_rule",
    "evaluate_service_restarts_rule",
    "evaluate_worker_rule",
    "missing_account_refresh_scopes",
    "read_account_refresh_window",
    "read_assistant_conversations_window",
    "read_host_guard_status_readonly",
    "read_latest_jobs_by_trigger_readonly",
    "read_runtime_safety",
    "read_volume_available_bytes",
    "read_worker_snapshot_readonly",
    "read_worker_sqlite_status_readonly",
]
