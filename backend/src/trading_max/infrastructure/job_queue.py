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

from .durable_files import atomic_bytes
from .sqlite import SqliteDatabase
from .sqlite_version import (
    SqliteRuntimeInfo,
    evaluate_sqlite_version,
    get_sqlite_runtime_info,
)

LOGGER = logging.getLogger(__name__)
LIVE_LANE_WORKER_VERSION = "durable-worker-lanes-v1"
_WORKER_SQLITE_FILENAME = "worker-sqlite.json"
_MAX_WORKER_SQLITE_BYTES = 64 * 1024
_WORKER_HEARTBEAT_MAX_AGE_SECONDS = 120
_MAX_TELEMETRY_VERSION_CHARS = 64
_MAX_TELEMETRY_SOURCE_ID_CHARS = 512
_LIVE_WORKER_STATUSES = frozenset({"starting", "idle", "running"})
_TELEMETRY_ERRORS = (OSError, ValueError, TypeError, RecursionError)


@dataclass(frozen=True, slots=True)
class AccountEvidence:
    observed_at: datetime
    artifact_id: str


class QueueConflict(RuntimeError):
    """The requested queue transition is not valid for the current owner."""


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


FailureKind = Literal["rate_limit", "network", "reconciliation"]
_NETWORK_MARKERS = (
    "connecterror",
    "connecttimeout",
    "readtimeout",
    "connection reset",
    "server disconnected",
    "timed out",
)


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
        with self.database.transaction(immediate=True) as connection:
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
        return record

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
                f"SELECT * FROM jobs WHERE trigger IN ({placeholders}) "  # noqa: S608 -- placeholders only; values are bound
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
                f"SELECT * FROM jobs WHERE trigger IN ({placeholders}) "  # noqa: S608 -- placeholders only; values are bound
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
            cause["last_message"] = (row["error_message"] or "")[:240] or None
            # A repeat of the cause restarts its recovery count.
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

    def _worker_sqlite_path(self) -> Path:
        return self.database.path.parent / "runtime" / _WORKER_SQLITE_FILENAME

    @staticmethod
    def _read_worker_sqlite_map(path: Path) -> dict[str, dict[str, Any]]:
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

    @staticmethod
    def _serialize_worker_sqlite_map(workers: Mapping[str, Mapping[str, Any]]) -> bytes:
        return json.dumps(
            {"schema": 1, "workers": workers},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    @classmethod
    def _encode_worker_sqlite_map(
        cls,
        workers: dict[str, dict[str, Any]],
        priority_order: Sequence[str],
        *,
        max_bytes: int = _MAX_WORKER_SQLITE_BYTES,
    ) -> bytes:
        encoded = cls._serialize_worker_sqlite_map(workers)
        if len(encoded) <= max_bytes:
            return encoded
        lo = 0
        hi = len(priority_order)
        best = cls._serialize_worker_sqlite_map({})
        while lo <= hi:
            mid = (lo + hi) // 2
            subset = {wid: workers[wid] for wid in priority_order[:mid] if wid in workers}
            candidate = cls._serialize_worker_sqlite_map(subset)
            if len(candidate) <= max_bytes:
                best = candidate
                lo = mid + 1
            else:
                hi = mid - 1
        return best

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
        path = self._worker_sqlite_path()
        try:
            if path.parent.is_symlink() or path.is_symlink():
                raise ValueError("worker sqlite state path must not be a symlink")
            try:
                existing = self._read_worker_sqlite_map(path)
            except _TELEMETRY_ERRORS:
                existing = {}

            active_by_id: dict[str, Any] = {}
            for row in live_rows:
                if row["status"] not in _LIVE_WORKER_STATUSES:
                    continue
                last_seen = _parse(row["last_seen_at"])
                if last_seen is None:
                    continue
                age_seconds = max(0.0, (reference_time - last_seen).total_seconds())
                if age_seconds > _WORKER_HEARTBEAT_MAX_AGE_SECONDS:
                    continue
                active_by_id[row["worker_id"]] = row

            workers: dict[str, dict[str, Any]] = {}
            for wid, row in active_by_id.items():
                if wid == worker_id:
                    continue
                entry = existing.get(wid)
                if not isinstance(entry, dict):
                    continue
                version = entry.get("version")
                source_id = entry.get("source_id")
                if (
                    entry.get("worker_id") != wid
                    or type(entry.get("pid")) is not int
                    or entry.get("pid") != row["pid"]
                    or entry.get("started_at") != row["started_at"]
                    or not isinstance(version, str)
                    or not isinstance(source_id, str)
                    or len(version) > _MAX_TELEMETRY_VERSION_CHARS
                    or len(source_id) > _MAX_TELEMETRY_SOURCE_ID_CHARS
                ):
                    continue
                workers[wid] = {
                    "worker_id": wid,
                    "pid": entry["pid"],
                    "started_at": entry["started_at"],
                    "version": version,
                    "source_id": source_id,
                }

            workers[worker_id] = {
                "worker_id": worker_id,
                "pid": pid,
                "started_at": started_at,
                "version": info.version,
                "source_id": info.source_id,
            }
            primary_worker_id = next(iter(active_by_id), None)
            priority_order: list[str] = []
            if primary_worker_id and primary_worker_id in workers:
                priority_order.append(primary_worker_id)
            if worker_id in workers and worker_id not in priority_order:
                priority_order.append(worker_id)
            for wid in active_by_id:
                if wid in workers and wid not in priority_order:
                    priority_order.append(wid)

            encoded = self._encode_worker_sqlite_map(workers, priority_order)
            atomic_bytes(path, encoded)
        except _TELEMETRY_ERRORS:
            # Process telemetry must never stop or block worker startup.
            LOGGER.warning("failed to record worker sqlite identity", exc_info=True)

    def _read_worker_sqlite_status(self, row: Any) -> dict[str, object] | None:
        path = self._worker_sqlite_path()
        try:
            workers = self._read_worker_sqlite_map(path)
            entry = workers.get(row["worker_id"])
            if not isinstance(entry, dict):
                return None
            pid = row["pid"]
            started_at = row["started_at"]
            if (
                entry.get("worker_id") != row["worker_id"]
                or pid is None
                or type(entry.get("pid")) is not int
                or entry.get("pid") != pid
                or not isinstance(started_at, str)
                or not started_at
                or entry.get("started_at") != started_at
            ):
                return None
            version = entry.get("version")
            source_id = entry.get("source_id")
            if (
                not isinstance(version, str)
                or not isinstance(source_id, str)
                or len(version) > _MAX_TELEMETRY_VERSION_CHARS
                or len(source_id) > _MAX_TELEMETRY_SOURCE_ID_CHARS
            ):
                return None
            return evaluate_sqlite_version(version, source_id).to_dict()
        except _TELEMETRY_ERRORS:
            return None

    def register_worker(
        self,
        worker_id: str,
        *,
        worker_version: str,
        pid: int | None = None,
        host: str | None = None,
        sqlite_info: SqliteRuntimeInfo | None = None,
    ) -> None:
        """Register a worker process without exposing any credentials."""

        instant = _now()
        now = _iso(instant)
        info = sqlite_info or get_sqlite_runtime_info()
        resolved_pid = pid if pid is not None else os.getpid()
        resolved_host = host or socket.gethostname()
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
            # A process may fail before registration is visible. Shutdown must
            # remain best-effort and must never mask the original error.
            return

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
            last_seen = _parse(heartbeat["last_seen_at"])
            return max(0.0, (now - last_seen).total_seconds()) if last_seen is not None else None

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
            "started_at": _parse(row["started_at"]),
            "last_seen_at": _parse(row["last_seen_at"]),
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

    def cancel(self, job_id: str, *, reason: str = "cancelled by operator") -> JobRecord:
        """Cancel a queued job or request cancellation at the next stage boundary."""

        now = _iso(_now())
        with self.database.transaction(immediate=True) as connection:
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
                        reason,
                        job_id,
                    ),
                )
            elif row["status"] in {JobStatus.QUEUED, JobStatus.RUNNING}:
                connection.execute(
                    "UPDATE jobs SET cancel_requested = 1, error_code = ?, "
                    "error_message = ? WHERE job_id = ?",
                    ("job.cancel_requested", reason, job_id),
                )
            connection.execute(
                "INSERT INTO job_events(job_id, created_at, event_type, payload_json) "
                "VALUES (?, ?, ?, ?)",
                (
                    job_id,
                    now,
                    "cancel_requested",
                    json.dumps({"reason": reason}),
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

    def request_research_follow_up(
        self,
        job_id: str,
        *,
        tickers: list[str],
    ) -> None:
        """Persist a coalesced research refresh request on an active job."""

        with self.database.transaction(immediate=True) as connection:
            row = connection.execute(
                "SELECT status, tickers_json FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"job not found: {job_id}")
            if row["status"] not in {JobStatus.QUEUED, JobStatus.RUNNING}:
                raise QueueConflict(f"job is no longer active: {job_id}")
            merged_tickers = list(dict.fromkeys([*json.loads(row["tickers_json"]), *tickers]))
            connection.execute(
                "UPDATE jobs SET follow_up_research = 1, tickers_json = ? WHERE job_id = ?",
                (json.dumps(merged_tickers), job_id),
            )
            connection.execute(
                "INSERT INTO job_events(job_id, created_at, event_type, payload_json) "
                "VALUES (?, ?, ?, ?)",
                (
                    job_id,
                    _iso(_now()),
                    "follow_up_requested",
                    json.dumps({"scope": "research", "tickers": tickers}),
                ),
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

    def consume_follow_up(self, job_id: str) -> list[str] | None:
        """Atomically consume a coalesced follow-up request after completion."""

        with self.database.transaction(immediate=True) as connection:
            row = connection.execute(
                "SELECT follow_up_research, tickers_json FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None or not row["follow_up_research"]:
                return None
            connection.execute(
                "UPDATE jobs SET follow_up_research = 0 WHERE job_id = ?",
                (job_id,),
            )
            return json.loads(row["tickers_json"])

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
            # Finalize abandoned cancellations unless the job has a
            # publication to check. A new claimant resolves those against
            # the snapshot store before honoring cancellation.
            abandoned = connection.execute(
                "SELECT job_id, error_message FROM jobs WHERE status = 'running' "
                "AND cancel_requested = 1 AND snapshot_run_id IS NULL AND lease_expires_at < ? "
                "AND NOT EXISTS (SELECT 1 FROM job_stages WHERE job_id = jobs.job_id "
                "AND name = 'snapshot.publish' AND status IN ('running', 'succeeded'))",
                (_iso(now),),
            ).fetchall()
            for cancelled in abandoned:
                reason = cancelled["error_message"] or "job cancelled after worker lease expired"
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
    ) -> JobRecord:
        return self._finish(
            job_id,
            worker_id,
            status=JobStatus.SUCCEEDED,
            snapshot_run_id=snapshot_run_id,
            account_evidence=account_evidence,
        )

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
        current = self.get(job_id)
        if current.cancel_requested:
            return self._finish(
                job_id,
                worker_id,
                status=JobStatus.INTERRUPTED,
                error_code="job.cancelled",
                error_message=current.error_message or "job cancelled",
            )
        if retryable and current.attempts < max_attempts:
            with self.database.transaction(immediate=True) as connection:
                self._assert_owner(connection, job_id, worker_id)
                connection.execute(
                    "UPDATE jobs SET status = 'queued', lease_expires_at = NULL, "
                    "worker_id = NULL, error_code = ?, error_message = ?, "
                    "finished_at = NULL WHERE job_id = ?",
                    (error_code, error_message, job_id),
                )
            return self.get(job_id)
        return self._finish(
            job_id,
            worker_id,
            status=JobStatus.FAILED,
            error_code=error_code,
            error_message=error_message,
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
                        error_message,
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
        with self.database.transaction(immediate=True) as connection:
            now = _now()
            self._assert_owner(
                connection,
                job_id,
                worker_id,
                lease_at=now if status == JobStatus.SUCCEEDED else None,
            )
            connection.execute(
                "UPDATE jobs SET status = ?, finished_at = ?, lease_expires_at = NULL, "
                "worker_id = NULL, snapshot_run_id = ?, error_code = ?, error_message = ?, "
                "cancel_requested = 0 WHERE job_id = ?",
                (
                    status,
                    _iso(now),
                    values.get("snapshot_run_id"),
                    values.get("error_code"),
                    values.get("error_message"),
                    job_id,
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
            if status == JobStatus.FAILED:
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
            error_message=row["error_message"],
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
                    error_message=stage["error_message"],
                    artifact_ids=json.loads(stage["artifact_ids_json"]),
                    idempotency_key=stage["idempotency_key"],
                )
                for stage in stages
            ],
        )
