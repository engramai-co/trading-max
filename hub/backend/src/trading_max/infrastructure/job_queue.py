"""Durable job queue backed by the same SQLite database as application state."""

from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, get_args

from trading_max.domain.contracts import (
    JobRecord,
    JobScope,
    JobStageRecord,
    JobStatus,
    StageStatus,
)
from trading_max.domain.freshness import CLOCK_SKEW_TOLERANCE_SECONDS

from .build_info import RuntimeBuildInfo, get_runtime_build_info
from .durable_files import atomic_bytes
from .redaction import (
    format_task_diagnostic,
    redact_diagnostic_payload,
    sanitize_cancel_reason,
)
from .sqlite import SqliteDatabase
from .sqlite_version import (
    SqliteRuntimeInfo,
    evaluate_sqlite_version,
    get_sqlite_runtime_info,
)

LOGGER = logging.getLogger(__name__)
LIVE_LANE_WORKER_VERSION = "durable-worker-lanes-v1"
_WORKER_SQLITE_FILENAME = "worker-sqlite.json"
_WORKER_RUNTIME_FILENAME = "worker-runtime.json"
_MAX_WORKER_SQLITE_BYTES = 64 * 1024
_WORKER_HEARTBEAT_MAX_AGE_SECONDS = 120
_MAX_TELEMETRY_VERSION_CHARS = 64
_MAX_TELEMETRY_SOURCE_ID_CHARS = 512
_MAX_TELEMETRY_TRIGGERS = 16
_LANE_ORDER = {"main": 0, "live": 1, "analysis": 2}
_CANONICAL_LANES = ("main", "live", "analysis")
_LIVE_WORKER_STATUSES = frozenset({"starting", "idle", "running"})
_TELEMETRY_ERRORS = (OSError, ValueError, TypeError, RecursionError, OverflowError)


@dataclass(frozen=True, slots=True)
class AccountEvidence:
    observed_at: datetime
    artifact_id: str


class QueueConflict(RuntimeError):
    """The requested queue transition is not valid for the current owner."""


def infer_worker_lane(worker_id: str, triggers: Sequence[str] | None = None) -> str:
    if worker_id.endswith("-live"):
        return "live"
    if worker_id.endswith("-analysis"):
        return "analysis"
    if triggers is not None:
        trigger_set = set(triggers)
        if trigger_set and trigger_set.issubset({"intraday", "live"}):
            return "live"
        if trigger_set == {"system"}:
            return "analysis"
    return "main"


def base_worker_id(worker_id: str, lane: str | None = None) -> str:
    resolved_lane = lane or infer_worker_lane(worker_id)
    if resolved_lane == "live" and worker_id.endswith("-live"):
        return worker_id[: -len("-live")]
    if resolved_lane == "analysis" and worker_id.endswith("-analysis"):
        return worker_id[: -len("-analysis")]
    return worker_id


def worker_age_seconds(now: datetime, timestamp: datetime | None) -> float | None:
    if timestamp is None:
        return None
    age = (now - timestamp).total_seconds()
    return None if age < -CLOCK_SKEW_TOLERANCE_SECONDS else max(0.0, age)


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _parse_telemetry_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            return None
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


FailureKind = Literal["rate_limit", "network", "reconciliation"]
_NETWORK_MARKERS = (
    "connecterror",
    "connecttimeout",
    "readtimeout",
    "connection reset",
    "server disconnected",
    "timed out",
)


def _sanitize_stored_error_message(
    error_code: str | None,
    raw_message: str | None,
    *,
    cancelled: bool = False,
    max_length: int | None = None,
) -> str | None:
    if not raw_message:
        return None
    if cancelled or error_code in {"job.cancelled", "job.cancel_requested"}:
        cleaned = sanitize_cancel_reason(raw_message)
    else:
        cleaned = format_task_diagnostic(error_code or None, raw_message)
    if max_length is not None:
        cleaned = cleaned[:max_length]
    return cleaned or None


def failure_kind(message: str | None) -> FailureKind | None:
    """Classify a stage failure message into a cause the reader can act on.

    One error code covers several causes: a broker snapshot fails the same way
    whether the network is down or the broker is rate limiting.
    """

    text = (message or "").lower()
    if "http 429" in text or "toomanyrequests" in text or "rate limit" in text:
        return "rate_limit"
    if any(marker in text for marker in _NETWORK_MARKERS):
        return "network"
    if "reconciliation failed" in text:
        return "reconciliation"
    return None


@dataclass(frozen=True, slots=True)
class ClaimedJob:
    record: JobRecord
    worker_id: str


@dataclass(frozen=True, slots=True)
class RefreshFailureStreak:
    scope: Literal["accounts", "performance"]
    consecutive_failures: int
    failing_since: datetime


class SqliteJobQueue:
    """A lease-based queue safe for separate API and worker processes."""

    def __init__(self, database: SqliteDatabase) -> None:
        self.database = database

    def enqueue(
        self,
        scope: JobScope,
        *,
        trigger: Literal[
            "on_demand",
            "nightly",
            "intraday",
            "live",
            "performance",
            "research",
            "reconciliation",
            "system",
        ] = "on_demand",
        skip_sync: bool = False,
        tickers: list[str] | None = None,
        stages: Sequence[tuple[str, str] | tuple[str, str, str]] = (),
        scheduled_for: datetime | None = None,
        log_path: str | None = None,
        job_id: str | None = None,
        account_checks: Mapping[str, AccountEvidence] | None = None,
    ) -> JobRecord:
        created = _now()
        record = JobRecord(
            job_id=job_id or secrets.token_hex(16),
            scope=scope,
            trigger=trigger,
            skip_sync=skip_sync,
            tickers=list(dict.fromkeys(tickers or [])),
            created_at=created,
            scheduled_for=scheduled_for,
            log_path=log_path,
            stages=[
                JobStageRecord(
                    name=stage[0],
                    version=stage[1],
                    label=stage[2] if len(stage) == 3 else stage[0],
                )
                for stage in stages
            ],
        )
        with self.database.durable_write() as connection:
            if account_checks:
                active = connection.execute(
                    "SELECT 1 FROM jobs WHERE scope IN ('all', 'accounts') AND skip_sync = 0 "
                    "AND status IN ('queued', 'running') LIMIT 1"
                ).fetchone()
                if active:
                    raise QueueConflict("account check is no longer ready")
                for code, evidence in account_checks.items():
                    result = connection.execute(
                        "UPDATE pending_account_check SET request_job_id = ?, "
                        "request_attempts = request_attempts + 1, retry_after = NULL "
                        "WHERE account_code = ? AND observed_at = ? AND artifact_id = ? "
                        "AND (request_job_id IS NULL OR retry_after <= ?)",
                        (
                            record.job_id,
                            code,
                            _iso(evidence.observed_at),
                            evidence.artifact_id,
                            _iso(created),
                        ),
                    )
                    if not result.rowcount:
                        raise QueueConflict("account check is no longer ready")
            self._insert_job(connection, record)
        return record

    @staticmethod
    def _insert_job(connection: Any, record: JobRecord) -> None:
        try:
            connection.execute(
                "INSERT INTO jobs(job_id, scope, trigger, skip_sync, tickers_json, "
                "status, attempts, created_at, scheduled_for, log_path) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.job_id,
                    record.scope,
                    record.trigger,
                    int(record.skip_sync),
                    json.dumps(record.tickers),
                    record.status,
                    record.attempts,
                    _iso(record.created_at),
                    _iso(record.scheduled_for) if record.scheduled_for else None,
                    record.log_path,
                ),
            )
            connection.executemany(
                "INSERT INTO job_stages(job_id, name, version, label, status) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        record.job_id,
                        stage.name,
                        stage.version,
                        stage.label,
                        stage.status,
                    )
                    for stage in record.stages
                ],
            )
        except Exception as exc:
            if "UNIQUE constraint failed: jobs.job_id" in str(exc):
                raise QueueConflict(f"job already exists: {record.job_id}") from exc
            raise

    def get(self, job_id: str) -> JobRecord:
        with self.database.read() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"job not found: {job_id}")
            return self._record(row, connection)

    def list(self, limit: int = 20, *, include_system: bool = True) -> list[JobRecord]:
        with self.database.read() as connection:
            rows = connection.execute(
                "SELECT * FROM jobs WHERE (? = 1 OR trigger != 'system') "
                "ORDER BY created_at DESC LIMIT ?",
                (int(include_system), max(1, min(limit, 5_000))),
            ).fetchall()
            return [self._record(row, connection) for row in rows]

    def latest_terminal_jobs(self) -> list[JobRecord]:
        """Read the last completed refresh of each scope, independent of history pagination."""

        with self.database.transaction() as connection:
            rows = [
                connection.execute(
                    "SELECT * FROM jobs WHERE scope = ? AND trigger != 'system' "
                    "AND status IN ('succeeded', 'failed', 'interrupted') "
                    "AND cancel_requested = 0 AND error_code IS NOT 'job.cancelled' "
                    "ORDER BY COALESCE(finished_at, started_at, created_at) DESC, "
                    "created_at DESC, job_id DESC LIMIT 1",
                    (scope,),
                ).fetchone()
                for scope in get_args(JobScope)
            ]
            return [self._record(row, connection) for row in rows if row is not None]

    def latest_refreshes(self) -> tuple[JobRecord | None, JobRecord | None]:
        """Read the two refresh-state anchors without materializing job history."""

        with self.database.read() as connection:
            full_row = connection.execute(
                "SELECT * FROM jobs WHERE scope IN ('all', 'accounts', 'performance') "
                "AND trigger IN ('on_demand', 'nightly', 'performance', 'reconciliation') "
                "ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            intraday_row = connection.execute(
                "SELECT * FROM jobs WHERE trigger IN ('intraday', 'live') "
                "ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            return (
                self._record(full_row, connection) if full_row is not None else None,
                self._record(intraday_row, connection) if intraday_row is not None else None,
            )

    def refresh_failure_streaks(self) -> list[RefreshFailureStreak]:
        """Read persisted failures without loading logs, stages or live-job history.

        Live valuations and performance calculations cannot repair a failed full
        account sync. A successful full refresh does also repair performance.
        Pending retries and operator cancellations neither clear nor add failures.
        """

        scopes: tuple[Literal["accounts", "performance"], ...] = ("accounts", "performance")
        counts = dict.fromkeys(scopes, 0)
        since: dict[str, datetime] = {}
        resolved: set[str] = set()
        with self.database.read() as connection:
            rows = connection.execute(
                "SELECT scope, skip_sync, status, "
                "COALESCE(finished_at, started_at, created_at) AS observed_at "
                "FROM jobs WHERE scope IN ('all', 'accounts', 'performance') "
                "AND status IN ('succeeded', 'failed', 'interrupted') "
                "AND trigger != 'system' AND cancel_requested = 0 "
                "ORDER BY created_at DESC, rowid DESC"
            )
            for row in rows:
                succeeded = row["status"] == "succeeded"
                full = row["scope"] in {"all", "accounts"}
                for scope in scopes:
                    relevant = (
                        full and not row["skip_sync"]
                        if scope == "accounts"
                        else row["scope"] == "performance" or (full and succeeded)
                    )
                    if scope in resolved or not relevant:
                        continue
                    if succeeded:
                        resolved.add(scope)
                    else:
                        counts[scope] += 1
                        since[scope] = datetime.fromisoformat(row["observed_at"])
                if len(resolved) == len(scopes):
                    break
        return [
            RefreshFailureStreak(scope, counts[scope], since[scope])
            for scope in scopes
            if counts[scope]
        ]

    def active_records(self) -> list[JobRecord]:
        """Read admission candidates without loading completed job history."""

        with self.database.read() as connection:
            rows = connection.execute(
                "SELECT * FROM jobs WHERE status IN ('queued', 'running') ORDER BY created_at DESC"
            ).fetchall()
            return [self._record(row, connection) for row in rows]

    def latest_for_triggers(self, triggers: Sequence[str]) -> JobRecord | None:
        if not triggers:
            return None
        placeholders = ",".join("?" for _ in triggers)
        with self.database.read() as connection:
            row = connection.execute(
                f"SELECT * FROM jobs WHERE trigger IN ({placeholders}) "  # noqa: S608
                "ORDER BY created_at DESC LIMIT 1",
                tuple(triggers),
            ).fetchone()
            return self._record(row, connection) if row is not None else None

    def scheduled_attempt(
        self, triggers: Sequence[str], scheduled_for: datetime
    ) -> JobRecord | None:
        """Find a slot directly, including legacy jobs without scheduled_for."""

        if not triggers:
            return None
        placeholders = ",".join("?" for _ in triggers)
        with self.database.read() as connection:
            row = connection.execute(
                f"SELECT * FROM jobs WHERE trigger IN ({placeholders}) "  # noqa: S608
                "AND COALESCE(scheduled_for, created_at) = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (*triggers, _iso(scheduled_for)),
            ).fetchone()
            return self._record(row, connection) if row is not None else None

    def trigger_summary(
        self,
        trigger: str,
    ) -> tuple[JobRecord | None, dict[str, int]]:
        """Return one trigger's latest job and exact status counts in one read."""

        if trigger not in {
            "on_demand",
            "nightly",
            "intraday",
            "live",
            "performance",
            "research",
            "reconciliation",
            "system",
        }:
            raise ValueError(f"invalid job trigger: {trigger}")
        with self.database.read() as connection:
            latest_row = connection.execute(
                "SELECT * FROM jobs WHERE trigger = ? ORDER BY created_at DESC LIMIT 1",
                (trigger,),
            ).fetchone()
            counts = {
                row["status"]: int(row["count"])
                for row in connection.execute(
                    "SELECT status, COUNT(*) AS count FROM jobs WHERE trigger = ? GROUP BY status",
                    (trigger,),
                ).fetchall()
            }
            return (
                self._record(latest_row, connection) if latest_row is not None else None,
                counts,
            )

    def active_job_id(self) -> str | None:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT job_id FROM jobs WHERE status IN ('queued', 'running') "
                "AND trigger != 'system' ORDER BY CASE WHEN trigger IN "
                "('on_demand', 'nightly', 'performance', 'research', 'reconciliation') "
                "THEN 0 ELSE 1 END, created_at LIMIT 1"
            ).fetchone()
            return row["job_id"] if row is not None else None

    def outcomes(self, since: datetime) -> dict[str, Any]:
        """Summarize visible jobs that finished since a moment, grouped by failure cause.

        Cancellations requested by the operator are counted separately; they are
        not failures of the service. Messages are the latest of each cause only.
        Each cause also counts the successful updates of its scope after it last
        failed, so a reader can tell a recovered failure from an ongoing one.
        Jobs are read in the order they finished, not the order they were
        created: overlapping jobs can finish out of order, and both the window
        and the recovery count follow the reported times.
        """

        start = _iso(since)
        totals = {"succeeded": 0, "failed": 0, "interrupted": 0, "cancelled": 0}
        by_scope: dict[str, dict[str, int]] = {}
        causes: dict[tuple[str, str, str | None], dict[str, Any]] = {}
        with self.database.read() as connection:
            rows = connection.execute(
                "SELECT scope, status, cancel_requested, error_code, error_message, "
                "COALESCE(finished_at, started_at, created_at) AS observed_at "
                "FROM jobs WHERE trigger != 'system' "
                "AND status IN ('succeeded', 'failed', 'interrupted') "
                "AND COALESCE(finished_at, started_at, created_at) >= ? "
                "ORDER BY observed_at, created_at, job_id",
                (start,),
            ).fetchall()
        for row in rows:
            cancelled = bool(row["cancel_requested"]) or row["error_code"] == "job.cancelled"
            outcome = "cancelled" if cancelled else row["status"]
            totals[outcome] += 1
            scope_totals = by_scope.setdefault(
                row["scope"], {"succeeded": 0, "failed": 0, "interrupted": 0, "cancelled": 0}
            )
            scope_totals[outcome] += 1
            if outcome == "succeeded":
                for cause in causes.values():
                    if cause["scope"] == row["scope"]:
                        cause["succeeded_after"] += 1
                        cause["last_success_at"] = _parse(row["observed_at"])
                continue
            if outcome not in {"failed", "interrupted"}:
                continue
            code = row["error_code"] or ("job.interrupted" if outcome == "interrupted" else "")
            kind = failure_kind(row["error_message"])
            cause = causes.setdefault(
                (code, row["scope"], kind),
                {"error_code": code or None, "scope": row["scope"], "kind": kind, "count": 0},
            )
            cause["count"] += 1
            cause["last_at"] = _parse(row["observed_at"])
            cause["last_message"] = _sanitize_stored_error_message(
                code, row["error_message"], max_length=240
            )
            cause["succeeded_after"] = 0
            cause["last_success_at"] = None
        return {
            "since": since,
            "totals": totals,
            "scopes": by_scope,
            "causes": sorted(
                causes.values(), key=lambda item: (-item["count"], item["error_code"] or "")
            ),
        }

    def queue_health(self) -> dict[str, Any]:
        """Return small, read-only queue metrics for readiness probes."""

        with self.database.read() as connection:
            counts = {
                row["status"]: int(row["count"])
                for row in connection.execute(
                    "SELECT status, COUNT(*) AS count FROM jobs GROUP BY status"
                ).fetchall()
            }
            latest = connection.execute(
                "SELECT MAX(finished_at) AS finished_at FROM jobs WHERE status = 'succeeded'"
            ).fetchone()
        return {
            "queued": counts.get("queued", 0),
            "running": counts.get("running", 0),
            "succeeded": counts.get("succeeded", 0),
            "failed": counts.get("failed", 0),
            "interrupted": counts.get("interrupted", 0),
            "last_success_at": _parse(latest["finished_at"] if latest else None),
        }

    def queue_lane_health(self) -> list[dict[str, Any]]:
        """Return queued/running counts and oldest queued job age per worker lane."""

        now = _now()
        by_lane: dict[str, dict[str, Any]] = {}
        with self.database.read() as connection:
            rows = connection.execute(
                "SELECT "
                "CASE "
                "WHEN trigger IN ('intraday', 'live') THEN 'live' "
                "WHEN trigger = 'system' THEN 'analysis' "
                "ELSE 'main' "
                "END AS lane, "
                "SUM(CASE WHEN status = 'queued' THEN 1 ELSE 0 END) AS queued_count, "
                "SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END) AS running_count, "
                "MIN(CASE WHEN status = 'queued' THEN created_at ELSE NULL END) AS oldest_queued_at "
                "FROM jobs "
                "WHERE status IN ('queued', 'running') "
                "GROUP BY lane"
            ).fetchall()
        for row in rows:
            oldest_at = _parse_telemetry_utc(row["oldest_queued_at"])
            age_seconds = (
                max(0.0, (now - oldest_at).total_seconds()) if oldest_at is not None else None
            )
            by_lane[row["lane"]] = {
                "lane": row["lane"],
                "queued": int(row["queued_count"] or 0),
                "running": int(row["running_count"] or 0),
                "oldest_queued_at": oldest_at,
                "oldest_queued_age_seconds": age_seconds,
            }
        return [
            by_lane.get(
                lane,
                {
                    "lane": lane,
                    "queued": 0,
                    "running": 0,
                    "oldest_queued_at": None,
                    "oldest_queued_age_seconds": None,
                },
            )
            for lane in _CANONICAL_LANES
        ]

    @staticmethod
    def _infer_worker_lane(worker_id: str, triggers: Sequence[str] | None = None) -> str:
        return infer_worker_lane(worker_id, triggers)

    @staticmethod
    def _base_worker_id(worker_id: str, lane: str) -> str:
        return base_worker_id(worker_id, lane)

    def _worker_sqlite_path(self) -> Path:
        return self.database.path.parent / "runtime" / _WORKER_SQLITE_FILENAME

    def _worker_runtime_path(self) -> Path:
        return self.database.path.parent / "runtime" / _WORKER_RUNTIME_FILENAME

    @staticmethod
    def _read_worker_telemetry_map(path: Path) -> dict[str, dict[str, Any]]:
        try:
            if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
                return {}
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            flags |= getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(path, flags), "rb") as stream:
                file_stat = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(file_stat.st_mode)
                    or file_stat.st_size > _MAX_WORKER_SQLITE_BYTES
                ):
                    return {}
                raw = stream.read(_MAX_WORKER_SQLITE_BYTES + 1)
            if len(raw) > _MAX_WORKER_SQLITE_BYTES:
                return {}
            payload = json.loads(raw.decode("utf-8"))
        except _TELEMETRY_ERRORS:
            return {}
        if not isinstance(payload, dict) or payload.get("schema") != 1:
            return {}
        workers = payload.get("workers")
        if not isinstance(workers, dict):
            return {}
        return {
            worker_id: entry
            for worker_id, entry in workers.items()
            if isinstance(worker_id, str) and isinstance(entry, dict)
        }

    @classmethod
    def _read_worker_sqlite_map(cls, path: Path) -> dict[str, dict[str, Any]]:
        return cls._read_worker_telemetry_map(path)

    @staticmethod
    def _serialize_worker_telemetry_map(workers: Mapping[str, Mapping[str, Any]]) -> bytes:
        return json.dumps(
            {"schema": 1, "workers": workers},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    @classmethod
    def _encode_worker_telemetry_map(
        cls,
        workers: dict[str, dict[str, Any]],
        priority_order: Sequence[str],
        *,
        max_bytes: int = _MAX_WORKER_SQLITE_BYTES,
    ) -> bytes:
        encoded = cls._serialize_worker_telemetry_map(workers)
        if len(encoded) <= max_bytes:
            return encoded
        lo = 0
        hi = len(priority_order)
        best = cls._serialize_worker_telemetry_map({})
        while lo <= hi:
            mid = (lo + hi) // 2
            subset = {wid: workers[wid] for wid in priority_order[:mid] if wid in workers}
            candidate = cls._serialize_worker_telemetry_map(subset)
            if len(candidate) <= max_bytes:
                best = candidate
                lo = mid + 1
            else:
                hi = mid - 1
        return best

    @classmethod
    def _encode_worker_sqlite_map(
        cls,
        workers: dict[str, dict[str, Any]],
        priority_order: Sequence[str],
        *,
        max_bytes: int = _MAX_WORKER_SQLITE_BYTES,
    ) -> bytes:
        return cls._encode_worker_telemetry_map(workers, priority_order, max_bytes=max_bytes)

    @staticmethod
    def _matches_worker_identity(entry: Any, wid: str, pid: Any, started_at: Any) -> bool:
        return (
            isinstance(entry, dict)
            and entry.get("worker_id") == wid
            and pid is not None
            and type(entry.get("pid")) is int
            and entry.get("pid") == pid
            and isinstance(started_at, str)
            and bool(started_at)
            and entry.get("started_at") == started_at
        )

    @staticmethod
    def _validate_sqlite_entry(entry: dict[str, Any]) -> dict[str, Any] | None:
        version = entry.get("version")
        source_id = entry.get("source_id")
        if (
            not isinstance(version, str)
            or not isinstance(source_id, str)
            or len(version) > _MAX_TELEMETRY_VERSION_CHARS
            or len(source_id) > _MAX_TELEMETRY_SOURCE_ID_CHARS
        ):
            return None
        return {
            "worker_id": entry["worker_id"],
            "pid": entry["pid"],
            "started_at": entry["started_at"],
            "version": version,
            "source_id": source_id,
        }

    @staticmethod
    def _validate_runtime_entry(entry: dict[str, Any]) -> dict[str, Any] | None:
        version = entry.get("version")
        git_commit = entry.get("git_commit")
        build_time = entry.get("build_time")
        lane = entry.get("lane")
        lease_seconds = entry.get("lease_seconds")
        triggers = entry.get("triggers")
        if version is not None and (
            not isinstance(version, str) or len(version) > _MAX_TELEMETRY_VERSION_CHARS
        ):
            return None
        if git_commit is not None and (
            not isinstance(git_commit, str) or len(git_commit) > _MAX_TELEMETRY_VERSION_CHARS
        ):
            return None
        if build_time is not None and (
            not isinstance(build_time, str) or len(build_time) > _MAX_TELEMETRY_VERSION_CHARS
        ):
            return None
        if lane is not None and (
            not isinstance(lane, str) or len(lane) > _MAX_TELEMETRY_VERSION_CHARS
        ):
            return None
        if lease_seconds is not None and (type(lease_seconds) is not int or lease_seconds <= 0):
            return None
        cleaned_triggers: list[str] | None = None
        if triggers is not None:
            if not isinstance(triggers, list) or len(triggers) > _MAX_TELEMETRY_TRIGGERS:
                return None
            if not all(
                isinstance(item, str) and 0 < len(item) <= _MAX_TELEMETRY_VERSION_CHARS
                for item in triggers
            ):
                return None
            cleaned_triggers = list(triggers)
        return {
            "worker_id": entry["worker_id"],
            "pid": entry["pid"],
            "started_at": entry["started_at"],
            "version": version,
            "git_commit": git_commit,
            "build_time": build_time,
            "lane": lane,
            "lease_seconds": lease_seconds,
            "triggers": cleaned_triggers,
        }

    def _update_worker_telemetry_file(
        self,
        *,
        path: Path,
        worker_id: str,
        current_entry: dict[str, Any],
        kept_rows: Sequence[Any],
        validator: Any,
        label: str,
    ) -> None:
        try:
            if path.parent.is_symlink() or path.is_symlink():
                raise ValueError(f"worker {label} state path must not be a symlink")
            try:
                existing = self._read_worker_telemetry_map(path)
            except _TELEMETRY_ERRORS:
                existing = {}

            rows_by_id = {row["worker_id"]: row for row in kept_rows}
            workers: dict[str, dict[str, Any]] = {}
            for wid, row in rows_by_id.items():
                if wid == worker_id:
                    continue
                entry = existing.get(wid)
                if not self._matches_worker_identity(entry, wid, row["pid"], row["started_at"]):
                    continue
                validated = validator(entry)
                if validated is not None:
                    workers[wid] = validated

            workers[worker_id] = current_entry
            primary_worker_id = next(iter(rows_by_id), None)
            priority_order: list[str] = []
            if primary_worker_id and primary_worker_id in workers:
                priority_order.append(primary_worker_id)
            if worker_id in workers and worker_id not in priority_order:
                priority_order.append(worker_id)
            for wid in rows_by_id:
                if wid in workers and wid not in priority_order:
                    priority_order.append(wid)

            encoded = self._encode_worker_telemetry_map(workers, priority_order)
            atomic_bytes(path, encoded)
        except _TELEMETRY_ERRORS:
            LOGGER.warning("failed to record worker %s identity", label, exc_info=True)

    def _record_worker_sqlite_state(
        self,
        *,
        worker_id: str,
        pid: int,
        started_at: str,
        info: SqliteRuntimeInfo,
        live_rows: Sequence[Any],
        reference_time: datetime,
    ) -> None:
        try:
            fresh_rows = []
            for row in live_rows:
                if row["status"] not in _LIVE_WORKER_STATUSES:
                    continue
                try:
                    last_seen = _parse(row["last_seen_at"])
                    if last_seen is None:
                        continue
                    if last_seen.utcoffset() is None:
                        raise ValueError("worker telemetry timestamp missing timezone")
                    last_seen = last_seen.astimezone(UTC)
                    age_seconds = worker_age_seconds(reference_time, last_seen)
                except _TELEMETRY_ERRORS:
                    LOGGER.warning(
                        "ignoring invalid worker heartbeat timestamp for %s",
                        row["worker_id"],
                        exc_info=True,
                    )
                    continue
                if age_seconds is not None and age_seconds <= _WORKER_HEARTBEAT_MAX_AGE_SECONDS:
                    fresh_rows.append(row)

            self._update_worker_telemetry_file(
                path=self._worker_sqlite_path(),
                worker_id=worker_id,
                current_entry={
                    "worker_id": worker_id,
                    "pid": pid,
                    "started_at": started_at,
                    "version": info.version,
                    "source_id": info.source_id,
                },
                kept_rows=fresh_rows,
                validator=self._validate_sqlite_entry,
                label="sqlite",
            )
        except _TELEMETRY_ERRORS:
            LOGGER.warning("failed to record worker sqlite identity", exc_info=True)

    def _record_worker_runtime_state(
        self,
        *,
        worker_id: str,
        pid: int,
        started_at: str,
        build_info: RuntimeBuildInfo,
        lease_seconds: int | None,
        lane: str,
        triggers: Sequence[str] | None,
        live_rows: Sequence[Any],
    ) -> None:
        self._update_worker_telemetry_file(
            path=self._worker_runtime_path(),
            worker_id=worker_id,
            current_entry={
                "worker_id": worker_id,
                "pid": pid,
                "started_at": started_at,
                "version": build_info.version,
                "git_commit": build_info.git_commit,
                "build_time": build_info.build_time,
                "lane": lane,
                "lease_seconds": lease_seconds,
                "triggers": list(triggers) if triggers is not None else None,
            },
            kept_rows=live_rows,
            validator=self._validate_runtime_entry,
            label="runtime",
        )

    def _read_worker_sqlite_status(self, row: Any) -> dict[str, object] | None:
        path = self._worker_sqlite_path()
        try:
            workers = self._read_worker_telemetry_map(path)
            entry = workers.get(row["worker_id"])
            if not self._matches_worker_identity(
                entry, row["worker_id"], row["pid"], row["started_at"]
            ):
                return None
            validated = self._validate_sqlite_entry(entry)
            if validated is None:
                return None
            return evaluate_sqlite_version(validated["version"], validated["source_id"]).to_dict()
        except _TELEMETRY_ERRORS:
            return None

    def _read_worker_runtime_map(self) -> dict[str, dict[str, Any]]:
        try:
            return self._read_worker_telemetry_map(self._worker_runtime_path())
        except _TELEMETRY_ERRORS:
            return {}

    def _matching_runtime_entry(
        self, runtime_map: Mapping[str, dict[str, Any]], row: Any
    ) -> dict[str, Any] | None:
        entry = runtime_map.get(row["worker_id"])
        if not self._matches_worker_identity(
            entry, row["worker_id"], row["pid"], row["started_at"]
        ):
            return None
        return self._validate_runtime_entry(entry)

    def register_worker(
        self,
        worker_id: str,
        *,
        worker_version: str,
        pid: int | None = None,
        host: str | None = None,
        sqlite_info: SqliteRuntimeInfo | None = None,
        lease_seconds: int | None = None,
        lane: str | None = None,
        triggers: Sequence[str] | None = None,
        build_info: RuntimeBuildInfo | None = None,
        started_at: datetime | None = None,
    ) -> None:
        """Register a worker process without exposing any credentials."""

        if started_at is None:
            instant = _now()
        elif started_at.utcoffset() is None:
            instant = started_at.replace(tzinfo=UTC)
        else:
            instant = started_at.astimezone(UTC)
        now = _iso(instant)
        info = sqlite_info or get_sqlite_runtime_info()
        resolved_build_info = build_info or get_runtime_build_info()
        resolved_pid = pid if pid is not None else os.getpid()
        resolved_host = host or socket.gethostname()
        resolved_lane = lane or self._infer_worker_lane(worker_id, triggers)
        with self.database.transaction(immediate=True) as connection:
            previous = connection.execute(
                "SELECT started_at FROM worker_heartbeats WHERE worker_id = ?",
                (worker_id,),
            ).fetchone()
            if previous is not None and previous["started_at"] == now:
                now = _iso(instant + timedelta(microseconds=1))
            connection.execute(
                "INSERT INTO worker_heartbeats "
                "(worker_id, status, started_at, last_seen_at, "
                "worker_version, pid, host) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(worker_id) DO UPDATE SET status = excluded.status, "
                "started_at = excluded.started_at, last_seen_at = excluded.last_seen_at, "
                "current_job_id = NULL, worker_version = excluded.worker_version, "
                "pid = excluded.pid, host = excluded.host",
                (
                    worker_id,
                    "starting",
                    now,
                    now,
                    worker_version,
                    resolved_pid,
                    resolved_host,
                ),
            )
            live_rows = connection.execute(
                "SELECT worker_id, status, started_at, last_seen_at, pid "
                "FROM worker_heartbeats "
                "WHERE status IN ('starting', 'idle', 'running') "
                "ORDER BY CASE WHEN worker_id LIKE '%-analysis' OR worker_id LIKE '%-live' "
                "THEN 1 ELSE 0 END, "
                "last_seen_at DESC, worker_id ASC"
            ).fetchall()
            self._record_worker_sqlite_state(
                worker_id=worker_id,
                pid=resolved_pid,
                started_at=now,
                info=info,
                live_rows=live_rows,
                reference_time=instant,
            )
            self._record_worker_runtime_state(
                worker_id=worker_id,
                pid=resolved_pid,
                started_at=now,
                build_info=resolved_build_info,
                lease_seconds=lease_seconds,
                lane=resolved_lane,
                triggers=triggers,
                live_rows=live_rows,
            )

    def heartbeat_worker(
        self,
        worker_id: str,
        *,
        status: str,
        current_job_id: str | None = None,
    ) -> None:
        if status not in {"starting", "idle", "running", "stopping", "stopped"}:
            raise ValueError(f"invalid worker status: {status}")
        with self.database.transaction(immediate=True) as connection:
            result = connection.execute(
                "UPDATE worker_heartbeats SET status = ?, last_seen_at = ?, "
                "current_job_id = ? WHERE worker_id = ?",
                (status, _iso(_now()), current_job_id, worker_id),
            )
            if result.rowcount != 1:
                raise QueueConflict(f"worker is not registered: {worker_id}")

    def unregister_worker(self, worker_id: str) -> None:
        try:
            self.heartbeat_worker(worker_id, status="stopped")
        except QueueConflict:
            return

    def _build_worker_groups(
        self,
        rows: Sequence[Any],
        *,
        max_age_seconds: int = _WORKER_HEARTBEAT_MAX_AGE_SECONDS,
    ) -> list[dict[str, Any]]:
        if not rows:
            return []
        now = _now()
        runtime_map = self._read_worker_runtime_map()

        def row_age(heartbeat: Any) -> float | None:
            last_seen = _parse_telemetry_utc(heartbeat["last_seen_at"])
            return worker_age_seconds(now, last_seen)

        def row_is_healthy(heartbeat: Any) -> bool:
            if heartbeat is None or heartbeat["status"] not in _LIVE_WORKER_STATUSES:
                return False
            seconds = row_age(heartbeat)
            return seconds is not None and seconds <= max_age_seconds

        grouped: dict[tuple[str, Any, Any], list[tuple[Any, dict[str, Any] | None, str]]] = {}
        group_order: list[tuple[str, Any, Any]] = []
        for row in rows:
            entry = self._matching_runtime_entry(runtime_map, row)
            lane = (
                entry["lane"]
                if entry and entry.get("lane")
                else self._infer_worker_lane(row["worker_id"])
            )
            base_id = self._base_worker_id(row["worker_id"], lane)
            key = (base_id, row["pid"], row["host"])
            if key not in grouped:
                grouped[key] = []
                group_order.append(key)
            grouped[key].append((row, entry, lane))

        workers: list[dict[str, Any]] = []
        for key in group_order:
            items = grouped[key]
            items.sort(key=lambda item: (_LANE_ORDER.get(item[2], 99), item[0]["worker_id"]))
            primary_row, primary_entry, _ = items[0]
            fallback_entry = primary_entry or next(
                (entry for _, entry, _ in items if entry is not None),
                None,
            )
            lanes: list[dict[str, Any]] = []
            for lane_row, lane_entry, lane_name in items:
                lanes.append(
                    {
                        "lane": lane_name,
                        "worker_id": lane_row["worker_id"],
                        "status": lane_row["status"],
                        "healthy": row_is_healthy(lane_row),
                        "started_at": _parse_telemetry_utc(lane_row["started_at"]),
                        "last_seen_at": _parse_telemetry_utc(lane_row["last_seen_at"]),
                        "age_seconds": row_age(lane_row),
                        "current_job_id": lane_row["current_job_id"],
                        "lease_seconds": (lane_entry.get("lease_seconds") if lane_entry else None),
                        "triggers": lane_entry.get("triggers") if lane_entry else None,
                    }
                )
            primary_healthy = row_is_healthy(primary_row)
            sqlite_status = (
                self._read_worker_sqlite_status(primary_row) if primary_healthy else None
            )
            result: dict[str, Any] = {
                "worker_id": primary_row["worker_id"],
                "status": primary_row["status"],
                "started_at": _parse_telemetry_utc(primary_row["started_at"]),
                "last_seen_at": _parse_telemetry_utc(primary_row["last_seen_at"]),
                "current_job_id": primary_row["current_job_id"],
                "worker_version": primary_row["worker_version"],
                "pid": primary_row["pid"],
                "host": primary_row["host"],
                "age_seconds": row_age(primary_row),
                "healthy": primary_healthy,
                "sqlite": sqlite_status,
                "version": fallback_entry.get("version") if fallback_entry else None,
                "git_commit": fallback_entry.get("git_commit") if fallback_entry else None,
                "build_time": fallback_entry.get("build_time") if fallback_entry else None,
                "lease_seconds": (fallback_entry.get("lease_seconds") if fallback_entry else None),
                "lanes": lanes,
            }
            if primary_row["worker_version"] == LIVE_LANE_WORKER_VERSION:
                live_lane = next((item for item in lanes if item["lane"] == "live"), None)
                result["live_status"] = live_lane["status"] if live_lane is not None else "missing"
                result["live_healthy"] = bool(live_lane["healthy"]) if live_lane else False
                result["healthy"] = bool(result["healthy"] and result["live_healthy"])
            workers.append(result)
        return workers

    def worker_health(
        self, *, max_age_seconds: int = _WORKER_HEARTBEAT_MAX_AGE_SECONDS
    ) -> dict[str, Any] | None:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT * FROM worker_heartbeats "
                "ORDER BY CASE WHEN worker_id LIKE '%-analysis' OR worker_id LIKE '%-live' "
                "THEN 1 ELSE 0 END, "
                "last_seen_at DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            live = None
            if row["worker_version"] == LIVE_LANE_WORKER_VERSION:
                live = connection.execute(
                    "SELECT status, last_seen_at FROM worker_heartbeats "
                    "WHERE worker_id = ? AND pid = ? AND host = ?",
                    (f"{row['worker_id']}-live", row["pid"], row["host"]),
                ).fetchone()

        now = _now()

        def age(heartbeat: Any) -> float | None:
            last_seen = _parse_telemetry_utc(heartbeat["last_seen_at"])
            return worker_age_seconds(now, last_seen)

        def healthy(heartbeat: Any) -> bool:
            if heartbeat is None or heartbeat["status"] not in _LIVE_WORKER_STATUSES:
                return False
            seconds = age(heartbeat)
            return seconds is not None and seconds <= max_age_seconds

        row_healthy = healthy(row)
        sqlite_status = self._read_worker_sqlite_status(row) if row_healthy else None
        result = {
            "worker_id": row["worker_id"],
            "status": row["status"],
            "started_at": _parse_telemetry_utc(row["started_at"]),
            "last_seen_at": _parse_telemetry_utc(row["last_seen_at"]),
            "current_job_id": row["current_job_id"],
            "worker_version": row["worker_version"],
            "pid": row["pid"],
            "host": row["host"],
            "age_seconds": age(row),
            "healthy": row_healthy,
            "sqlite": sqlite_status,
        }
        if row["worker_version"] == LIVE_LANE_WORKER_VERSION:
            result["live_status"] = live["status"] if live is not None else "missing"
            result["live_healthy"] = healthy(live)
            result["healthy"] = result["healthy"] and result["live_healthy"]
        return result

    def workers_health(
        self, *, max_age_seconds: int = _WORKER_HEARTBEAT_MAX_AGE_SECONDS
    ) -> list[dict[str, Any]]:
        """Return active worker groups with per-lane heartbeat and build metadata."""

        with self.database.read() as connection:
            rows = connection.execute(
                "SELECT * FROM worker_heartbeats "
                "ORDER BY CASE WHEN status = 'stopped' THEN 1 ELSE 0 END, "
                "CASE WHEN worker_id LIKE '%-analysis' OR worker_id LIKE '%-live' "
                "THEN 1 ELSE 0 END, "
                "last_seen_at DESC, worker_id ASC"
            ).fetchall()
        groups = self._build_worker_groups(rows, max_age_seconds=max_age_seconds)
        if not groups:
            return []

        def group_sort_key(group: dict[str, Any]) -> tuple[int, int, float, str]:
            stopped_rank = 1 if group.get("status") == "stopped" else 0
            last_seen = group.get("last_seen_at")
            if isinstance(last_seen, datetime):
                return (
                    stopped_rank,
                    0,
                    -last_seen.timestamp(),
                    str(group.get("worker_id") or ""),
                )
            return (stopped_rank, 1, 0.0, str(group.get("worker_id") or ""))

        groups = sorted(groups, key=group_sort_key)
        non_stopped = [group for group in groups if group.get("status") != "stopped"]
        return non_stopped if non_stopped else groups[:1]

    def cancel(self, job_id: str, *, reason: str = "cancelled by operator") -> JobRecord:
        """Cancel a queued job or request cancellation at the next stage boundary."""

        now = _iso(_now())
        safe_reason = sanitize_cancel_reason(reason)
        event_payload = redact_diagnostic_payload({"reason": safe_reason})
        with self.database.durable_write() as connection:
            row = connection.execute(
                "SELECT status, snapshot_run_id FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"job not found: {job_id}")
            if row["status"] == JobStatus.QUEUED and row["snapshot_run_id"] is None:
                connection.execute(
                    "UPDATE jobs SET status = ?, finished_at = ?, "
                    "error_code = ?, error_message = ?, cancel_requested = 0 "
                    "WHERE job_id = ?",
                    (
                        JobStatus.INTERRUPTED,
                        now,
                        "job.cancelled",
                        safe_reason,
                        job_id,
                    ),
                )
            elif row["status"] in {JobStatus.QUEUED, JobStatus.RUNNING}:
                connection.execute(
                    "UPDATE jobs SET cancel_requested = 1, error_code = ?, "
                    "error_message = ? WHERE job_id = ?",
                    ("job.cancel_requested", safe_reason, job_id),
                )
            connection.execute(
                "INSERT INTO job_events(job_id, created_at, event_type, payload_json) "
                "VALUES (?, ?, ?, ?)",
                (
                    job_id,
                    now,
                    "cancel_requested",
                    json.dumps(event_payload),
                ),
            )
        return self.get(job_id)

    def cancellation_requested(self, job_id: str, worker_id: str) -> bool:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT cancel_requested, status, worker_id FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None or row["status"] != JobStatus.RUNNING:
                return True
            return bool(row["cancel_requested"] and row["worker_id"] == worker_id)

    def cancel_running(self, job_id: str, worker_id: str) -> JobRecord:
        return self._finish(
            job_id,
            worker_id,
            status=JobStatus.INTERRUPTED,
            error_code="job.cancelled",
            error_message="job cancelled at a stage boundary",
        )

    def enqueue_watchlist_research(
        self,
        *,
        ticker: str | None,
        stages: Sequence[tuple[str, str, str]],
        logs_root: Path,
    ) -> JobRecord | None:
        with self.database.durable_write() as connection:
            active = connection.execute(
                "SELECT job_id FROM jobs WHERE status IN ('queued', 'running') "
                "AND trigger NOT IN ('intraday', 'live', 'system') ORDER BY created_at LIMIT 1"
            ).fetchone()
            if active is not None:
                if ticker is not None:
                    connection.execute(
                        "INSERT INTO job_events(job_id, created_at, event_type, payload_json) "
                        "VALUES (?, ?, 'follow_up_requested', ?)",
                        (
                            active["job_id"],
                            _iso(_now()),
                            json.dumps({"scope": "research", "tickers": [ticker]}),
                        ),
                    )
                    connection.execute(
                        "UPDATE jobs SET follow_up_research = 1 WHERE job_id = ?",
                        (active["job_id"],),
                    )
                return None
            requests = connection.execute(
                "SELECT job_id, payload_json FROM job_events WHERE event_type = 'follow_up_requested' "
                "AND job_id IN (SELECT job_id FROM jobs WHERE follow_up_research = 1 "
                "AND status IN ('succeeded', 'failed', 'interrupted')) ORDER BY event_id"
            ).fetchall()
            tickers = [t for row in requests for t in json.loads(row["payload_json"])["tickers"]]
            if ticker is not None:
                tickers.append(ticker)
            if not tickers:
                return None
            job_id = secrets.token_hex(16)
            record = JobRecord(
                job_id=job_id,
                scope="research",
                skip_sync=True,
                tickers=list(dict.fromkeys(tickers)),
                log_path=str(logs_root / "jobs" / f"{job_id}.log"),
                stages=[
                    JobStageRecord(name=name, version=version, label=label)
                    for name, version, label in stages
                ],
            )
            self._insert_job(connection, record)
            connection.executemany(
                "UPDATE jobs SET follow_up_research = 0 WHERE job_id = ?",
                [(source,) for source in {row["job_id"] for row in requests}],
            )
            return record

    def has_research_follow_up(self) -> bool:
        with self.database.read() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM jobs WHERE follow_up_research = 1 "
                    "AND status IN ('succeeded', 'failed', 'interrupted') LIMIT 1"
                ).fetchone()
                is not None
            )

    def pending_account_checks(self) -> dict[str, AccountEvidence]:
        """Read verified observations eligible to request reconciliation now."""
        with self.database.read() as connection:
            rows = connection.execute(
                "SELECT account_code, observed_at, artifact_id FROM pending_account_check "
                "WHERE request_job_id IS NULL OR retry_after <= ?",
                (_iso(_now()),),
            ).fetchall()
            return {
                row["account_code"]: AccountEvidence(
                    datetime.fromisoformat(row["observed_at"]), row["artifact_id"]
                )
                for row in rows
            }

    def claim(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 300,
        allowed_triggers: Sequence[str] | None = None,
    ) -> ClaimedJob | None:
        now = _now()
        expires = now + timedelta(seconds=lease_seconds)
        trigger_filter = tuple(dict.fromkeys(allowed_triggers or ()))
        invalid_triggers = set(trigger_filter) - {
            "on_demand",
            "nightly",
            "intraday",
            "live",
            "performance",
            "research",
            "reconciliation",
            "system",
        }
        if invalid_triggers:
            raise ValueError(f"invalid job triggers: {sorted(invalid_triggers)}")
        if allowed_triggers is not None and not trigger_filter:
            return None
        restrict_triggers = int(allowed_triggers is not None)
        enabled = set(trigger_filter)
        parameters: tuple[object, ...] = (
            _iso(now),
            restrict_triggers,
            *(
                int(trigger in enabled)
                for trigger in (
                    "on_demand",
                    "nightly",
                    "intraday",
                    "live",
                    "performance",
                    "research",
                    "reconciliation",
                    "system",
                )
            ),
        )
        with self.database.transaction(immediate=True) as connection:
            abandoned = connection.execute(
                "SELECT job_id, error_message FROM jobs WHERE status = 'running' "
                "AND cancel_requested = 1 AND snapshot_run_id IS NULL AND lease_expires_at < ? "
                "AND NOT EXISTS (SELECT 1 FROM job_stages WHERE job_id = jobs.job_id "
                "AND name = 'snapshot.publish' AND status IN ('running', 'succeeded'))",
                (_iso(now),),
            ).fetchall()
            for cancelled in abandoned:
                reason = sanitize_cancel_reason(
                    cancelled["error_message"],
                    default="job cancelled after worker lease expired",
                )
                connection.execute(
                    "UPDATE jobs SET status = 'interrupted', finished_at = ?, "
                    "lease_expires_at = NULL, worker_id = NULL, cancel_requested = 0, "
                    "error_code = 'job.cancelled', error_message = ? WHERE job_id = ?",
                    (_iso(now), reason, cancelled["job_id"]),
                )
                connection.execute(
                    "UPDATE job_stages SET status = 'interrupted', finished_at = ?, "
                    "error_code = 'job.cancelled', error_message = ? "
                    "WHERE job_id = ? AND status = 'running'",
                    (_iso(now), reason, cancelled["job_id"]),
                )
                connection.execute(
                    "INSERT INTO job_events(job_id, created_at, event_type, payload_json) "
                    "VALUES (?, ?, 'cancelled', ?)",
                    (
                        cancelled["job_id"],
                        _iso(now),
                        json.dumps({"reason": reason, "lease_expired": True}),
                    ),
                )
            row = connection.execute(
                "SELECT * FROM jobs WHERE (status = 'queued' OR "
                "(status = 'running' AND lease_expires_at < ?)) "
                "AND (cancel_requested = 0 OR snapshot_run_id IS NOT NULL OR EXISTS ("
                "SELECT 1 FROM job_stages WHERE job_id = jobs.job_id "
                "AND name = 'snapshot.publish' AND status IN ('running', 'succeeded'))) "
                "AND (? = 0 "
                "OR (trigger = 'on_demand' AND ? = 1) "
                "OR (trigger = 'nightly' AND ? = 1) "
                "OR (trigger = 'intraday' AND ? = 1) "
                "OR (trigger = 'live' AND ? = 1) "
                "OR (trigger = 'performance' AND ? = 1) "
                "OR (trigger = 'research' AND ? = 1) "
                "OR (trigger = 'reconciliation' AND ? = 1) "
                "OR (trigger = 'system' AND ? = 1)) "
                "ORDER BY CASE "
                "WHEN trigger IN ('on_demand', 'nightly', 'reconciliation') THEN 0 "
                "WHEN trigger IN ('intraday', 'live') THEN 1 "
                "WHEN trigger IN ('performance', 'research') THEN 2 "
                "ELSE 3 END, created_at LIMIT 1",
                parameters,
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE jobs SET status = ?, attempts = attempts + 1, "
                "started_at = COALESCE(started_at, ?), lease_expires_at = ?, "
                "worker_id = ?, error_code = NULL, error_message = NULL "
                "WHERE job_id = ?",
                (
                    JobStatus.RUNNING,
                    _iso(now),
                    _iso(expires),
                    worker_id,
                    row["job_id"],
                ),
            )
            connection.execute(
                "INSERT INTO job_events(job_id, created_at, event_type, payload_json) "
                "VALUES (?, ?, ?, ?)",
                (row["job_id"], _iso(now), "claimed", json.dumps({"worker_id": worker_id})),
            )
            claimed = connection.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)
            ).fetchone()
        if claimed is None:
            raise QueueConflict("job disappeared while claiming it")
        with self.database.read() as connection:
            return ClaimedJob(self._record(claimed, connection), worker_id)

    def heartbeat(self, job_id: str, worker_id: str, *, lease_seconds: int = 300) -> None:
        expires = _now() + timedelta(seconds=lease_seconds)
        with self.database.transaction(immediate=True) as connection:
            result = connection.execute(
                "UPDATE jobs SET lease_expires_at = ? WHERE job_id = ? "
                "AND status = 'running' AND worker_id = ?",
                (_iso(expires), job_id, worker_id),
            )
            if result.rowcount != 1:
                raise QueueConflict(f"worker does not own running job: {job_id}")

    def release(self, job_id: str, worker_id: str) -> None:
        """Release a job on graceful shutdown, keeping completed stages for resume."""
        with self.database.transaction(immediate=True) as connection:
            self._assert_owner(connection, job_id, worker_id)
            released = connection.execute(
                "UPDATE jobs SET status = 'queued', lease_expires_at = NULL, worker_id = NULL "
                "WHERE job_id = ? AND cancel_requested = 0",
                (job_id,),
            ).rowcount
            if released:
                connection.execute(
                    "UPDATE job_stages SET status = 'queued' "
                    "WHERE job_id = ? AND status = 'running'",
                    (job_id,),
                )
        if not released:
            self.cancel_running(job_id, worker_id)

    def prepare_publication(self, job_id: str, worker_id: str, run_id: str) -> bool:
        """Record the intended run before the publisher can replace latest.json."""
        with self.database.durable_write() as connection:
            self._assert_owner(connection, job_id, worker_id, lease_at=_now())
            result = connection.execute(
                "UPDATE jobs SET snapshot_run_id = ? WHERE job_id = ? AND cancel_requested = 0",
                (run_id, job_id),
            )
            return bool(result.rowcount)

    def complete(
        self,
        job_id: str,
        worker_id: str,
        *,
        snapshot_run_id: str,
        account_evidence: Mapping[str, AccountEvidence] | None = None,
        synced_accounts: Mapping[str, str] | None = None,
    ) -> JobRecord:
        return self._finish(
            job_id,
            worker_id,
            status=JobStatus.SUCCEEDED,
            snapshot_run_id=snapshot_run_id,
            account_evidence=account_evidence,
            synced_accounts=synced_accounts,
        )

    def synced_account_fingerprints(
        self,
        job_id: str,
        snapshot_run_id: str,
    ) -> dict[str, str] | None:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT account_fingerprints_json FROM job_sync_accounts "
                "WHERE job_id = ? AND snapshot_run_id = ?",
                (job_id, snapshot_run_id),
            ).fetchone()
        if row is None:
            return None
        try:
            parsed = json.loads(row["account_fingerprints_json"])
        except (TypeError, ValueError):
            return None
        if (
            not isinstance(parsed, dict)
            or not parsed
            or any(
                not isinstance(profile, str)
                or not profile
                or not isinstance(fingerprint, str)
                or not fingerprint
                for profile, fingerprint in parsed.items()
            )
        ):
            return None
        return dict(sorted(parsed.items()))

    def fail(
        self,
        job_id: str,
        worker_id: str,
        *,
        error_code: str,
        error_message: str,
        return_code: int | None = None,
        retryable: bool = False,
        max_attempts: int = 3,
    ) -> JobRecord:
        safe_error_message = format_task_diagnostic(error_code, error_message)
        current = self.get(job_id)
        if current.cancel_requested:
            return self._finish(
                job_id,
                worker_id,
                status=JobStatus.INTERRUPTED,
                error_code="job.cancelled",
                error_message=sanitize_cancel_reason(
                    current.error_message, default="job cancelled"
                ),
            )
        if retryable and current.attempts < max_attempts:
            with self.database.transaction(immediate=True) as connection:
                self._assert_owner(connection, job_id, worker_id)
                connection.execute(
                    "UPDATE jobs SET status = 'queued', lease_expires_at = NULL, "
                    "worker_id = NULL, error_code = ?, error_message = ?, "
                    "finished_at = NULL WHERE job_id = ?",
                    (error_code, safe_error_message, job_id),
                )
            return self.get(job_id)
        return self._finish(
            job_id,
            worker_id,
            status=JobStatus.FAILED,
            error_code=error_code,
            error_message=safe_error_message,
            return_code=return_code,
        )

    def set_stage(
        self,
        job_id: str,
        worker_id: str,
        stage_name: str,
        status: StageStatus,
        *,
        error_code: str | None = None,
        error_message: str | None = None,
        return_code: int | None = None,
        artifact_ids: list[str] | None = None,
        idempotency_key: str | None = None,
        snapshot_run_id: str | None = None,
    ) -> None:
        now = _iso(_now())
        with self.database.transaction(immediate=True) as connection:
            self._assert_owner(connection, job_id, worker_id)
            if status == StageStatus.RUNNING:
                connection.execute(
                    "UPDATE job_stages SET status = ?, attempt = attempt + 1, "
                    "started_at = COALESCE(started_at, ?), "
                    "idempotency_key = COALESCE(?, idempotency_key) "
                    "WHERE job_id = ? AND name = ?",
                    (status, now, idempotency_key, job_id, stage_name),
                )
            else:
                safe_stage_error = (
                    format_task_diagnostic(error_code, error_message)
                    if error_message is not None
                    else None
                )
                connection.execute(
                    "UPDATE job_stages SET status = ?, finished_at = ?, "
                    "error_code = ?, error_message = ?, return_code = ?, "
                    "artifact_ids_json = ?, "
                    "idempotency_key = COALESCE(?, idempotency_key) "
                    "WHERE job_id = ? AND name = ?",
                    (
                        status,
                        now,
                        error_code,
                        safe_stage_error,
                        return_code,
                        json.dumps(artifact_ids or []),
                        idempotency_key,
                        job_id,
                        stage_name,
                    ),
                )

            if snapshot_run_id is not None:
                connection.execute(
                    "UPDATE jobs SET snapshot_run_id = ? WHERE job_id = ?",
                    (snapshot_run_id, job_id),
                )

    def cached_stage_artifacts(
        self,
        *,
        idempotency_key: str,
        stage_name: str,
        stage_version: str,
    ) -> list[str] | None:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT artifact_ids_json FROM stage_cache "
                "WHERE idempotency_key = ? AND stage_name = ? AND stage_version = ?",
                (idempotency_key, stage_name, stage_version),
            ).fetchone()
            if row is None:
                return None
            return list(json.loads(row["artifact_ids_json"]))

    def cache_stage_result(
        self,
        *,
        idempotency_key: str,
        stage_name: str,
        stage_version: str,
        artifact_ids: list[str],
    ) -> None:
        now = _iso(_now())
        with self.database.transaction(immediate=True) as connection:
            connection.execute(
                "INSERT INTO stage_cache("
                "idempotency_key, stage_name, stage_version, artifact_ids_json, "
                "created_at, last_used_at"
                ") VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(idempotency_key) DO UPDATE SET "
                "stage_name = excluded.stage_name, "
                "stage_version = excluded.stage_version, "
                "artifact_ids_json = excluded.artifact_ids_json, "
                "last_used_at = excluded.last_used_at",
                (
                    idempotency_key,
                    stage_name,
                    stage_version,
                    json.dumps(artifact_ids),
                    now,
                    now,
                ),
            )

    def _finish(self, job_id: str, worker_id: str, **values: Any) -> JobRecord:
        status = values["status"]
        with self.database.durable_write() as connection:
            now = _now()
            self._assert_owner(
                connection,
                job_id,
                worker_id,
                lease_at=now if status == JobStatus.SUCCEEDED else None,
            )
            error_code = values.get("error_code")
            raw_error_message = values.get("error_message")
            if raw_error_message is None:
                safe_finish_message = None
            elif error_code in {"job.cancelled", "job.cancel_requested"}:
                safe_finish_message = sanitize_cancel_reason(
                    raw_error_message, default="job cancelled"
                )
            else:
                safe_finish_message = format_task_diagnostic(error_code, raw_error_message)
            connection.execute(
                "UPDATE jobs SET status = ?, finished_at = ?, lease_expires_at = NULL, "
                "worker_id = NULL, snapshot_run_id = ?, error_code = ?, error_message = ?, "
                "cancel_requested = 0 WHERE job_id = ?",
                (
                    status,
                    _iso(now),
                    values.get("snapshot_run_id"),
                    error_code,
                    safe_finish_message,
                    job_id,
                ),
            )
            snapshot_run_id = values.get("snapshot_run_id")
            synced_accounts = values.get("synced_accounts")
            if (
                status == JobStatus.SUCCEEDED
                and isinstance(snapshot_run_id, str)
                and snapshot_run_id
                and isinstance(synced_accounts, Mapping)
                and synced_accounts
            ):
                normalized_accounts = {
                    str(profile): str(fingerprint)
                    for profile, fingerprint in sorted(synced_accounts.items())
                    if isinstance(profile, str)
                    and profile
                    and isinstance(fingerprint, str)
                    and fingerprint
                }
                if normalized_accounts:
                    connection.execute(
                        "INSERT INTO job_sync_accounts("
                        "job_id, snapshot_run_id, account_fingerprints_json, recorded_at"
                        ") VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(job_id) DO UPDATE SET "
                        "snapshot_run_id = excluded.snapshot_run_id, "
                        "account_fingerprints_json = excluded.account_fingerprints_json, "
                        "recorded_at = excluded.recorded_at",
                        (
                            job_id,
                            snapshot_run_id,
                            json.dumps(
                                normalized_accounts,
                                sort_keys=True,
                                separators=(",", ":"),
                            ),
                            _iso(now),
                        ),
                    )
            if evidence := values.get("account_evidence"):
                job = connection.execute(
                    "SELECT trigger, scope, skip_sync, started_at FROM jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if job["trigger"] in {"live", "intraday"}:
                    connection.executemany(
                        "INSERT INTO pending_account_check(account_code, observed_at, artifact_id) "
                        "VALUES (?, ?, ?) ON CONFLICT(account_code) DO UPDATE SET "
                        "observed_at = excluded.observed_at, artifact_id = excluded.artifact_id, "
                        "request_job_id = NULL, request_attempts = 0, retry_after = NULL "
                        "WHERE excluded.observed_at > pending_account_check.observed_at "
                        "OR (excluded.observed_at = pending_account_check.observed_at "
                        "AND excluded.artifact_id != pending_account_check.artifact_id)",
                        [
                            (code, _iso(item.observed_at), item.artifact_id)
                            for code, item in evidence.items()
                        ],
                    )
                elif job["scope"] in {"all", "accounts"} and not job["skip_sync"]:
                    connection.executemany(
                        "DELETE FROM pending_account_check WHERE account_code = ? "
                        "AND observed_at < ? AND observed_at <= ?",
                        [
                            (code, job["started_at"], _iso(item.observed_at))
                            for code, item in evidence.items()
                        ],
                    )
            if status in {JobStatus.FAILED, JobStatus.SUCCEEDED}:
                requests = connection.execute(
                    "SELECT account_code, request_attempts FROM pending_account_check "
                    "WHERE request_job_id = ?",
                    (job_id,),
                ).fetchall()
                for request in requests:
                    delay = min(900, 30 * 2 ** min(request["request_attempts"] - 1, 5))
                    connection.execute(
                        "UPDATE pending_account_check SET retry_after = ? WHERE account_code = ?",
                        (_iso(now + timedelta(seconds=delay)), request["account_code"]),
                    )
        return self.get(job_id)

    @staticmethod
    def _assert_owner(
        connection: Any, job_id: str, worker_id: str, *, lease_at: datetime | None = None
    ) -> None:
        row = connection.execute(
            "SELECT status, worker_id, lease_expires_at FROM jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        if row is None or row["status"] != JobStatus.RUNNING or row["worker_id"] != worker_id:
            raise QueueConflict(f"worker does not own running job: {job_id}")
        if lease_at is not None and row["lease_expires_at"] < _iso(lease_at):
            raise QueueConflict(f"worker lease expired for job: {job_id}")

    def _record(self, row: Any, connection: Any) -> JobRecord:
        stages = connection.execute(
            "SELECT * FROM job_stages WHERE job_id = ? ORDER BY rowid",
            (row["job_id"],),
        ).fetchall()
        return JobRecord(
            job_id=row["job_id"],
            scope=row["scope"],
            trigger=row["trigger"],
            skip_sync=bool(row["skip_sync"]),
            tickers=json.loads(row["tickers_json"]),
            status=row["status"],
            attempts=row["attempts"],
            created_at=_parse(row["created_at"]),
            scheduled_for=_parse(row["scheduled_for"]),
            started_at=_parse(row["started_at"]),
            finished_at=_parse(row["finished_at"]),
            lease_expires_at=_parse(row["lease_expires_at"]),
            log_path=row["log_path"],
            cancel_requested=bool(row["cancel_requested"]),
            snapshot_run_id=row["snapshot_run_id"],
            error_code=row["error_code"],
            error_message=_sanitize_stored_error_message(
                row["error_code"],
                row["error_message"],
                cancelled=bool(row["cancel_requested"])
                or row["error_code"] in {"job.cancelled", "job.cancel_requested"},
            ),
            stages=[
                JobStageRecord(
                    name=stage["name"],
                    version=stage["version"],
                    label=stage["label"],
                    status=stage["status"],
                    attempt=stage["attempt"],
                    started_at=_parse(stage["started_at"]),
                    finished_at=_parse(stage["finished_at"]),
                    return_code=stage["return_code"],
                    error_code=stage["error_code"],
                    error_message=_sanitize_stored_error_message(
                        stage["error_code"],
                        stage["error_message"],
                        cancelled=stage["error_code"] in {"job.cancelled", "job.cancel_requested"},
                    ),
                    artifact_ids=json.loads(stage["artifact_ids_json"]),
                    idempotency_key=stage["idempotency_key"],
                )
                for stage in stages
            ],
        )
