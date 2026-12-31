"""Periodic Hub-side diagnostic rule evaluator isolated from product traffic."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from trading_max.diagnostics import (
    DEFAULT_RECENT_WINDOW_HOURS,
    RESOLVED_ISSUE_RETENTION_DAYS,
    AdminIssuesResponse,
    AdminStateResponse,
    BackupPolicy,
    CursorExpiredError,
    CursorInvalidError,
    DiagnosticImpact,
    DiagnosticIssue,
    DiagnosticIssueCode,
    DiagnosticsStore,
    DiagnosticsUnavailableError,
    IssuedAdminCredential,
    ObservedIssue,
    PointInTimeEvent,
    RuleEvaluationResult,
    RuntimeSafetyChecks,
    diagnostics_db_path,
    encode_cursor,
    evaluate_account_refresh_window,
    evaluate_assistant_rule,
    evaluate_backup_rule,
    evaluate_disk_space_rule,
    evaluate_freshness_rule,
    evaluate_service_restarts_rule,
    evaluate_worker_rule,
    missing_account_refresh_scopes,
    open_readonly_sqlite,
    read_account_refresh_window,
    read_assistant_conversations_window,
    read_latest_jobs_by_trigger_readonly,
    read_runtime_safety,
    read_volume_available_bytes,
    read_worker_snapshot_readonly,
    worker_start_instance_key,
)
from trading_max.diagnostics.contracts import SettingsChange, SettingsChangeCode
from trading_max.diagnostics.rules import read_model_limit_events
from trading_max.diagnostics.store import (
    ensure_schema_migrated_on_connection,
    expected_diagnostics_migrations,
    read_issues_on_connection,
    read_state_on_connection,
    readonly_snapshot,
    verify_credential_on_connection,
)
from trading_max.domain.freshness import DataFreshnessReport, parse_utc_timestamp
from trading_max.infrastructure import SnapshotIntegrityError, SqliteDatabase, derive_error_code
from trading_max.research.venues import watchlist_claims
from trading_max.storage_budget import bound_filing_cache

from .assistant_settings import ASSISTANT_CONSENT_REVISION
from .config import APP_ROOT
from .freshness import evaluate_runtime_freshness
from .research import ResearchLedger
from .sector_models import SectorBoard
from .storage_observation import InstallationSampler

LOGGER = logging.getLogger(__name__)
DEFAULT_DIAGNOSTICS_INTERVAL_SECONDS = 30.0
MAX_DIAGNOSTICS_INTERVAL_SECONDS = 60.0
MAX_ROUND_TIMEOUT_SECONDS = 45.0
DEFAULT_RULE_TIMEOUT_SECONDS = 5.0
_RULE_COUNT = 7
_MAX_RECORDED_WORKER_START_KEYS = 256
_STORE_FAILURE_ERRORS = (sqlite3.Error, OSError, FileNotFoundError, ValueError, TimeoutError)
_STORE_ERRORS = (DiagnosticsUnavailableError, *_STORE_FAILURE_ERRORS)
_KEYLESS_PROVIDERS = frozenset({"yahoo"})
_OPTIONAL_KEY_PROVIDERS = frozenset({"sec_edgar", "companies_house"})
_UNSET = object()


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.utcoffset() is None else value.astimezone(UTC)


def _acquire_bounded(
    lock: Any,
    deadline: float | None,
    *,
    try_when_expired: bool = False,
) -> bool:
    if deadline is None:
        return bool(lock.acquire())
    remaining = deadline - time.monotonic()
    if remaining > 0:
        return bool(lock.acquire(timeout=remaining))
    return bool(lock.acquire(blocking=False)) if try_when_expired else False


def _budget_exhausted(deadline: float, monotonic: Callable[[], float] | None = None) -> bool:
    return int(max(0.0, (deadline - (monotonic or time.monotonic)()) * 1000.0)) <= 0


def _load_json_dict(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _retained_broker_profiles(data_root: Path | None) -> tuple[str, ...]:
    if data_root is None or not data_root.is_dir():
        return ()
    roots = (data_root / "trading212", data_root / "raw" / "trading212")
    return tuple(
        profile
        for profile in ("invest", "isa")
        if any(
            (root / profile / "snapshots").is_dir()
            and any((root / profile / "snapshots").glob("snapshot_*.json"))
            for root in roots
        )
    )


def _read_preferences_readonly(preferences: Any, *, deadline: float | None = None) -> Any:
    database = getattr(preferences, "database", None)
    db_path = getattr(database, "path", None)
    if not isinstance(db_path, Path):
        return preferences
    with open_readonly_sqlite(db_path, deadline=deadline) as connection:
        if connection is None:
            raise FileNotFoundError(f"configured preferences sqlite database missing: {db_path}")
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name IN ('integration_settings', 'automation_preferences', "
                "'settings_audit', 'assistant_preferences', 'user_profile')"
            ).fetchall()
        }
        integrations: list[Any] = []
        if "integration_settings" in tables:
            for row in connection.execute(
                "SELECT integration_id, provider, profile, enabled, credential_fingerprint, "
                "updated_at FROM integration_settings ORDER BY provider, profile"
            ).fetchall():
                provider = str(row["provider"])
                has_cred = bool(row["credential_fingerprint"])
                keyless = provider in _KEYLESS_PROVIDERS
                integrations.append(
                    SimpleNamespace(
                        integration_id=str(row["integration_id"]),
                        provider=provider,
                        profile=str(row["profile"]),
                        enabled=bool(row["enabled"]),
                        configured=has_cred or keyless,
                        needs_secret=not (provider in _OPTIONAL_KEY_PROVIDERS or keyless)
                        and not has_cred,
                        updated_at=parse_utc_timestamp(row["updated_at"]),
                    )
                )
        automation_updated_at: datetime | None = None
        if "automation_preferences" in tables:
            auto_row = (
                connection.execute(
                    "SELECT updated_at FROM automation_preferences WHERE preference_id = 'local' LIMIT 1"
                ).fetchone()
                or connection.execute(
                    "SELECT updated_at FROM automation_preferences LIMIT 1"
                ).fetchone()
            )
            if auto_row is not None:
                automation_updated_at = parse_utc_timestamp(auto_row["updated_at"])
        assistant_enabled = False
        if "assistant_preferences" in tables:
            sql = (
                "SELECT a.enabled AND a.accepted_consent_revision = ? AS assistant_enabled "
                "FROM user_profile p LEFT JOIN assistant_preferences a "
                "ON a.preference_id = p.profile_id WHERE p.profile_id = 'local'"
                if "user_profile" in tables
                else "SELECT enabled AND accepted_consent_revision = ? AS assistant_enabled "
                "FROM assistant_preferences WHERE preference_id = 'local' LIMIT 1"
            )
            asst_row = connection.execute(sql, (ASSISTANT_CONSENT_REVISION,)).fetchone()
            assistant_enabled = (
                bool(asst_row["assistant_enabled"]) if asst_row is not None else False
            )
        has_broker_history = "settings_audit" in tables and (
            connection.execute(
                "SELECT 1 FROM settings_audit WHERE integration_id LIKE 'trading212:%' LIMIT 1"
            ).fetchone()
            is not None
        )
    return SimpleNamespace(
        list_integrations=lambda: list(integrations),
        get_automation_preferences=lambda: SimpleNamespace(updated_at=automation_updated_at),
        get_assistant_preferences=lambda: SimpleNamespace(enabled=assistant_enabled),
        get_profile=lambda: SimpleNamespace(assistant_enabled=assistant_enabled),
        has_broker_settings_history=lambda: has_broker_history,
    )


class _PathWatchlistView:
    """Lock-free watchlist path view that reuses MON-4 path reads without product locks."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def listing_exchanges(self) -> dict[str, tuple[Any, ...]]:
        items = _load_json_dict(self.path).get("items")
        if not isinstance(items, list):
            return {}
        return {
            (ticker := str(entry["ticker"]).strip().upper()): watchlist_claims(
                ticker,
                str(entry.get("exchange") or ""),
                str(entry.get("bloombergTicker") or entry.get("bloomberg_ticker") or ""),
                entry.get("exchangeSource") or entry.get("exchange_source"),
            )
            for entry in items
            if isinstance(entry, dict) and entry.get("ticker")
        }


class _ReadOnlyArtifactView:
    """Lock-free snapshot view over atomically published manifests and content-addressed files."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self.data_root = store.data_root
        self.immutable_artifacts = store.immutable_artifacts
        self.immutable_snapshots = store.immutable_snapshots
        self._manifests: dict[str, Any] = {}

    def latest_manifest(self) -> Any:
        try:
            latest = self.immutable_snapshots.latest(verify_artifacts=False)
        except (FileNotFoundError, SnapshotIntegrityError):
            return None
        if latest is None:
            return None
        manifest = self._store._api_manifest(latest.manifest)
        self._manifests[manifest.run_id] = manifest
        return manifest

    def load_manifest(self, run_id: str) -> Any:
        if run_id in self._manifests:
            return self._manifests[run_id]
        manifest = self._store._api_manifest(
            self.immutable_snapshots.load(run_id, verify_artifacts=False).manifest
        )
        self._manifests[run_id] = manifest
        return manifest

    def artifact_stamp(self, info: Any) -> tuple[Any, ...]:
        return self._store.artifact_stamp(info)

    def read_json(self, run_id: str, key: str) -> dict[str, Any]:
        manifest = self.load_manifest(run_id)
        artifact = next((item for item in manifest.artifacts if item.key == key), None)
        if artifact is None:
            raise FileNotFoundError(f"artifact not found: {key}")
        if artifact.media_type != "application/json":
            raise TypeError(f"artifact is not JSON: {key}")
        return self.immutable_artifacts.get_json(self._store.artifact_id(artifact)).payload


class _ReadOnlyAlertMonitorView:
    """Lock-free view of atomically persisted alert monitor state and watchlist inputs."""

    def __init__(self, monitor: Any, *, ro_store: Any) -> None:
        self._inner = monitor
        self._status_path: Path = monitor.live_store.path
        research = getattr(monitor, "research", None)
        wl_path = getattr(getattr(research, "watchlist", None), "path", None)
        if isinstance(wl_path, Path) and isinstance(research, ResearchLedger):
            self.research: Any = ResearchLedger(ro_store, _PathWatchlistView(wl_path), None)
        elif isinstance(wl_path, Path):
            self.research = SimpleNamespace(watchlist=_PathWatchlistView(wl_path))
        else:
            self.research = research

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def status(self) -> dict[str, Any]:
        state = _load_json_dict(self._status_path) or {
            "schemaVersion": 2,
            "quotes": {},
            "alerts": {},
            "tickerStates": {},
        }
        state.setdefault("enabled", bool(getattr(self._inner, "enabled", False)))
        state.setdefault("heldIntervalSeconds", getattr(self._inner, "held_interval_seconds", 300))
        state.setdefault(
            "watchlistIntervalSeconds", getattr(self._inner, "watchlist_interval_seconds", 900)
        )
        state.setdefault("maxRetries", getattr(self._inner, "max_retries", 2))
        state.setdefault(
            "phase", "disabled" if not getattr(self._inner, "enabled", False) else "starting"
        )
        return state


class _ReadOnlySectorMonitorView:
    """Lock-free view over atomically persisted sector monitor status and boards."""

    def __init__(self, monitor: Any) -> None:
        self._inner = monitor
        self._status_path: Path = monitor.status_path
        raw_boards = getattr(monitor, "boards", None)
        self.boards = (
            SimpleNamespace(load=lambda market: self._load_board(raw_boards, market))
            if raw_boards is not None
            else None
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @staticmethod
    def _load_board(boards: Any, market: str) -> SectorBoard | None:
        try:
            return SectorBoard.model_validate_json(boards.path(market).read_bytes())
        except (OSError, ValueError):
            return None

    def market_entries(self) -> dict[str, dict[str, Any]]:
        raw = _load_json_dict(self._status_path).get("markets")
        if not isinstance(raw, dict):
            return {}
        return {str(key): dict(value) for key, value in raw.items() if isinstance(value, dict)}


def _scheduler_triggers(
    scheduler: Any, *, nightly: bool = False, reconciliation_only: bool = False
) -> tuple[str, ...]:
    if nightly:
        return (
            ("nightly", "reconciliation")
            if reconciliation_only
            else ("nightly", "research", "reconciliation")
        )
    raw = getattr(scheduler, "triggers", None)
    if isinstance(raw, tuple) and raw:
        return tuple(str(t) for t in raw if t)
    return (str(single),) if (single := getattr(scheduler, "trigger", "")) else ()


class _ReadOnlySchedulerProxy:
    """Read-only proxy over a scheduler that serves latest_attempt without product queue locks."""

    def __init__(
        self,
        inner: Any,
        latest_by_trigger: Mapping[str, Any],
        *,
        nightly: bool = False,
    ) -> None:
        self._inner = inner
        self._latest_by_trigger = latest_by_trigger
        self._nightly = nightly

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def latest_attempt(self, *, reconciliation_only: bool = False) -> Any:
        triggers = _scheduler_triggers(
            self._inner, nightly=self._nightly, reconciliation_only=reconciliation_only
        )
        candidates = [
            job for trigger in triggers if (job := self._latest_by_trigger.get(trigger)) is not None
        ]
        return max(candidates, key=lambda record: record.created_at) if candidates else None


def _scheduler_queue_db(scheduler: Any) -> SqliteDatabase | None:
    database = getattr(getattr(getattr(scheduler, "jobs", None), "queue", None), "database", None)
    return database if isinstance(database, SqliteDatabase) else None


def _expected_broker_profiles_nonsecret(
    preferences: Any,
    *,
    deployment_mode: str,
    data_root: Path | None,
    has_snapshot: bool,
) -> tuple[str, ...] | None:
    integrations = [
        item
        for item in preferences.list_integrations()
        if getattr(item, "provider", None) == "trading212"
    ]
    configured = [item for item in integrations if bool(getattr(item, "configured", False))]
    if configured:
        return tuple(
            sorted(
                str(item.profile)
                for item in configured
                if bool(getattr(item, "enabled", False))
                and not bool(getattr(item, "needs_secret", False))
            )
        )
    if deployment_mode != "local_workstation":
        return ("invest", "isa")
    history = getattr(preferences, "has_broker_settings_history", None)
    if integrations or (callable(history) and history()):
        return ()
    return _retained_broker_profiles(data_root) or (None if has_snapshot else ())


class ManagedDiagnosticsStore:
    """Lazy, fault-isolated lifecycle wrapper around DiagnosticsStore for the Hub API."""

    def __init__(
        self,
        data_root: Path,
        *,
        migrations_dir: Path | None = None,
    ) -> None:
        self.data_root = data_root.expanduser().resolve()
        self.path = diagnostics_db_path(self.data_root)
        self.migrations_dir = migrations_dir
        self._open_lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._store: DiagnosticsStore | None = None
        self._degraded = False
        self._failure_since: datetime | None = None

    @property
    def degraded(self) -> bool:
        with self._state_lock:
            return self._degraded

    @property
    def failure_since(self) -> datetime | None:
        return self.failure_since_bounded()

    def failure_since_bounded(self, *, deadline: float | None = None) -> datetime | None:
        if not _acquire_bounded(self._state_lock, deadline, try_when_expired=True):
            return None
        try:
            return self._failure_since
        finally:
            self._state_lock.release()

    def _record_degraded(
        self,
        exc: Exception | None,
        *,
        now: datetime | None = None,
    ) -> None:
        with self._state_lock:
            if self._failure_since is None:
                self._failure_since = _as_utc(now or datetime.now(UTC))
            self._degraded = True
        if exc is not None:
            LOGGER.warning(
                "diagnostics store unavailable",
                extra={
                    "component": "diagnostics",
                    "source": "diagnostics_store",
                    "error_code": derive_error_code(exc),
                    "error_type": type(exc).__name__,
                },
            )

    def _close_open_store_locked(self, *, close_deadline: float | None = None) -> None:
        if self._store is not None:
            with suppress(Exception):
                self._store.close(
                    deadline=close_deadline
                    if close_deadline is not None
                    else time.monotonic() + 0.5
                )
            self._store = None

    def mark_broken(
        self,
        exc: Exception,
        *,
        now: datetime | None = None,
        close_deadline: float | None = None,
    ) -> None:
        self._record_degraded(exc, now=now)
        if not _acquire_bounded(self._open_lock, close_deadline):
            return
        try:
            self._close_open_store_locked(close_deadline=close_deadline)
        finally:
            self._open_lock.release()

    def ensure_open(
        self,
        *,
        now: datetime | None = None,
        deadline: float | None = None,
    ) -> DiagnosticsStore:
        if not _acquire_bounded(self._open_lock, deadline):
            self._record_degraded(None, now=now)
            raise DiagnosticsUnavailableError("diagnostics database is unavailable")
        try:
            if self._store is not None and not self.degraded:
                return self._store
            self._close_open_store_locked(close_deadline=deadline)
            try:
                store = DiagnosticsStore(
                    self.data_root, migrations_dir=self.migrations_dir, deadline=deadline
                )
            except _STORE_FAILURE_ERRORS as exc:
                self._record_degraded(exc, now=now)
                raise DiagnosticsUnavailableError("diagnostics database is unavailable") from exc
            self._store = store
            with self._state_lock:
                self._degraded = False
            return store
        finally:
            self._open_lock.release()

    def peek_recovered_outage(self, *, now: datetime) -> tuple[datetime, PointInTimeEvent] | None:
        with self._state_lock:
            if self._failure_since is None or self._degraded:
                return None
            since = self._failure_since
        return since, PointInTimeEvent(
            "diagnostics_store_unavailable",
            "store:diagnostics",
            "outage",
            f"store_outage:{since.isoformat(timespec='microseconds')}",
            since,
            max(since, _as_utc(now)),
        )

    def acknowledge_recovered_outage(self, since: datetime) -> None:
        with self._state_lock:
            if self._failure_since == since and not self._degraded:
                self._failure_since = None

    def _readonly_query(
        self,
        reader: Callable[[sqlite3.Connection], Any],
        *,
        deadline: float | None = None,
        missing_result: Any = _UNSET,
    ) -> Any:
        if self.degraded:
            raise DiagnosticsUnavailableError("diagnostics database is unavailable")
        try:
            expected = expected_diagnostics_migrations(self.migrations_dir)
            if self.path.exists() and not self.path.is_file():
                raise IsADirectoryError("diagnostics database path is not a regular file")
            with open_readonly_sqlite(self.path, deadline=deadline) as connection:
                if connection is None:
                    if missing_result is not _UNSET:
                        return missing_result
                    raise DiagnosticsUnavailableError("diagnostics database is unavailable")
                with readonly_snapshot(connection):
                    ensure_schema_migrated_on_connection(connection, expected)
                    return reader(connection)
        except (CursorInvalidError, CursorExpiredError, DiagnosticsUnavailableError):
            raise
        except _STORE_FAILURE_ERRORS as exc:
            self.mark_broken(exc, close_deadline=deadline)
            raise DiagnosticsUnavailableError("diagnostics database is unavailable") from exc

    def _run_open(
        self,
        fn: Callable[[DiagnosticsStore], Any],
        *,
        now: datetime | None = None,
        deadline: float | None = None,
    ) -> Any:
        store = self.ensure_open(now=now, deadline=deadline)
        try:
            return fn(store)
        except _STORE_FAILURE_ERRORS as exc:
            self.mark_broken(exc, now=now, close_deadline=deadline)
            raise DiagnosticsUnavailableError("diagnostics database is unavailable") from exc

    def verify_credential(self, token: str) -> Literal["valid", "revoked", "invalid"]:
        return self._readonly_query(
            lambda conn: verify_credential_on_connection(conn, token),
            missing_result="invalid",
        )

    def read_state(self, *, deadline: float | None = None) -> AdminStateResponse:
        state = self._readonly_query(read_state_on_connection, deadline=deadline)
        return state.model_copy(
            update={"runtime_safety": read_runtime_safety(self.data_root, deadline=deadline)}
        )

    def read_issues(self, *, cursor: str | None = None, limit: int = 100) -> AdminIssuesResponse:
        return self._readonly_query(
            lambda conn: read_issues_on_connection(conn, cursor=cursor, limit=limit)
        )

    def issue_credential(
        self, *, label: str = "", replace: bool = False, now: datetime | None = None
    ) -> IssuedAdminCredential:
        return self.ensure_open(now=now).issue_credential(label=label, replace=replace, now=now)

    def revoke_credential(
        self, credential_id: str, *, now: datetime | None = None
    ) -> Literal["revoked", "already_revoked", "not_found"]:
        return self.ensure_open(now=now).revoke_credential(credential_id, now=now)

    def record_service_starts(
        self,
        entries: Sequence[
            tuple[Literal["api", "worker"], datetime, int | None, str | None, str | None]
        ],
        *,
        now: datetime | None = None,
        deadline: float | None = None,
    ) -> None:
        self._run_open(
            lambda store: store.record_service_starts(entries, deadline=deadline),
            now=now,
            deadline=deadline,
        )

    def record_service_start(
        self,
        service_name: Literal["api", "worker"],
        *,
        started_at: datetime | None = None,
        pid: int | None = None,
        instance_key: str | None = None,
        worker_id: str | None = None,
        deadline: float | None = None,
    ) -> None:
        self.record_service_starts(
            [(service_name, started_at or datetime.now(UTC), pid, instance_key, worker_id)],
            now=started_at,
            deadline=deadline,
        )

    def recent_service_starts(
        self,
        service_name: str,
        *,
        now: datetime,
        window_seconds: int = 600,
        deadline: float | None = None,
    ) -> list[datetime]:
        if deadline is not None and _budget_exhausted(deadline):
            raise TimeoutError("diagnostic rule timed out")
        return self._run_open(
            lambda store: store.recent_service_starts(
                service_name, now=now, window_seconds=window_seconds, deadline=deadline
            ),
            now=now,
            deadline=deadline,
        )

    def active_issues_for_rule(
        self,
        rule_name: str,
        *,
        now: datetime | None = None,
        deadline: float | None = None,
    ) -> list[DiagnosticIssue]:
        return self._run_open(
            lambda store: store.active_issues_for_rule(rule_name, deadline=deadline),
            now=now,
            deadline=deadline,
        )

    def reconcile_rules(
        self,
        *,
        rule_results: Mapping[str, RuleEvaluationResult],
        now: datetime,
        backup_configured: bool = False,
        retention_days: int = RESOLVED_ISSUE_RETENTION_DAYS,
        gap_window: timedelta | None = None,
        deadline: float | None = None,
    ) -> datetime:
        return self._run_open(
            lambda store: store.reconcile_rules(
                rule_results=rule_results,
                now=now,
                backup_configured=backup_configured,
                retention_days=retention_days,
                gap_window=gap_window,
                deadline=deadline,
            ),
            now=now,
            deadline=deadline,
        )

    def close(self, *, deadline: float | None = None) -> bool:
        if not _acquire_bounded(self._open_lock, deadline):
            return False
        try:
            store = self._store
            self._store = None
            return True if store is None else store.close(deadline=deadline)
        finally:
            self._open_lock.release()


class DiagnosticsMonitor:
    """Evaluate Hub diagnostic rules periodically with strict per-rule and round budgets."""

    def __init__(
        self,
        diagnostics_store: DiagnosticsStore | ManagedDiagnosticsStore,
        *,
        settings: Any,
        store: Any,
        jobs: Any,
        assistant_database: SqliteDatabase | None = None,
        intraday_scheduler: Any = None,
        performance_scheduler: Any = None,
        scheduler: Any = None,
        alert_monitor: Any = None,
        sector_monitor: Any = None,
        watchlist: Any = None,
        preferences: Any = None,
        service_root: Path | None = None,
        enabled: bool = True,
        interval_seconds: float = DEFAULT_DIAGNOSTICS_INTERVAL_SECONDS,
        round_timeout_seconds: float | None = None,
        rule_timeout_seconds: float | None = None,
        recent_window_hours: int = DEFAULT_RECENT_WINDOW_HOURS,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
        backup_policy_provider: Callable[[], BackupPolicy] | None = None,
        freshness_evaluator: Callable[[datetime], DataFreshnessReport] | None = None,
        statvfs: Callable[[Path], Any] | None = None,
        rule_overrides: Mapping[str, Callable[[datetime], Any]] | None = None,
    ) -> None:
        self.diagnostics_store = diagnostics_store
        self.settings = settings
        self.store = store
        self.jobs = jobs
        self.assistant_database = assistant_database
        self.intraday_scheduler = intraday_scheduler
        self.performance_scheduler = performance_scheduler
        self.scheduler = scheduler
        self.alert_monitor = alert_monitor
        self.sector_monitor = sector_monitor
        self.watchlist = watchlist
        self.preferences = preferences
        self.service_root = service_root
        self.installation = InstallationSampler(Path(settings.data_root), APP_ROOT)
        self.enabled = enabled
        self.interval_seconds = max(
            1.0, min(float(interval_seconds), MAX_DIAGNOSTICS_INTERVAL_SECONDS)
        )
        self.round_timeout_seconds = (
            max(0.05, float(round_timeout_seconds))
            if round_timeout_seconds is not None
            else min(max(0.2, self.interval_seconds * 0.8), MAX_ROUND_TIMEOUT_SECONDS)
        )
        self._use_default_timeouts = rule_timeout_seconds is None
        self._startup_timeout_seconds = (
            MAX_ROUND_TIMEOUT_SECONDS
            if self.interval_seconds == DEFAULT_DIAGNOSTICS_INTERVAL_SECONDS
            and round_timeout_seconds is None
            and self._use_default_timeouts
            else self.round_timeout_seconds
        )
        self.rule_timeout_seconds = (
            max(0.0, float(rule_timeout_seconds))
            if rule_timeout_seconds is not None
            else min(
                DEFAULT_RULE_TIMEOUT_SECONDS,
                max(0.05, self.round_timeout_seconds / float(_RULE_COUNT)),
            )
        )
        self.recent_window_hours = max(1, int(recent_window_hours))
        self._clock = clock or (lambda: datetime.now(UTC))
        self._monotonic = monotonic or time.monotonic
        self.backup_policy_provider = backup_policy_provider or (
            lambda: BackupPolicy(configured=False)
        )
        self.freshness_evaluator = freshness_evaluator
        self.statvfs = statvfs
        self.rule_overrides: dict[str, Callable[[datetime], Any]] = dict(rule_overrides or {})
        self._eval_lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._stop = threading.Event()
        self._initial_round = threading.Event()
        self._cond = threading.Condition()
        self._inflight_lock = threading.Lock()
        self._inflight_rules: dict[str, threading.Thread] = {}
        self._thread: threading.Thread | None = None
        self._start_recorder_thread: threading.Thread | None = None
        self._pending_api_start: tuple[datetime, int] | None = None
        self._pending_worker_starts: dict[str, tuple[str, int | None, datetime]] = {}
        self._recorded_worker_start_keys: set[str] = set()
        self._changes_lock = threading.Lock()
        self._pending_changes: deque[SettingsChange] = deque()
        self._pending_round_timeouts: deque[PointInTimeEvent] = deque(maxlen=64)
        self._last_backup_configured = False
        self._verified_capture_at: datetime | None = None

    def enqueue_change(self, code: SettingsChangeCode) -> None:
        with self._changes_lock:
            if len(self._pending_changes) >= 512:
                raise BufferError
            self._pending_changes.append(SettingsChange(code=code, at=datetime.now(UTC)))

    def schedule_api_start(self, *, started_at: datetime | None = None) -> None:
        """Queue API startup recording without blocking API lifespan on diagnostics.db."""

        instant = _as_utc(started_at or self._clock())
        pid = os.getpid()
        with self._start_lock:
            self._pending_api_start = (instant, pid)
            if self._start_recorder_thread is not None and self._start_recorder_thread.is_alive():
                return
            thread = threading.Thread(
                target=self._flush_api_start_background,
                name="trading-max-diag-api-start",
                daemon=True,
            )
            self._start_recorder_thread = thread
        thread.start()

    def _flush_api_start_background(self) -> None:
        deadline = self._monotonic() + self.round_timeout_seconds
        try:
            while True:
                with self._start_lock:
                    pending = self._pending_api_start
                    if pending is None:
                        if self._start_recorder_thread is threading.current_thread():
                            self._start_recorder_thread = None
                        return
                self._flush_pending_starts(
                    now=pending[0],
                    deadline=deadline,
                    include_workers=False,
                )
        except Exception as exc:
            LOGGER.warning(
                "failed to record api service start in diagnostics store",
                extra={
                    "component": "diagnostics",
                    "error_code": derive_error_code(exc),
                    "error_type": type(exc).__name__,
                },
            )
            with self._start_lock:
                if self._start_recorder_thread is threading.current_thread():
                    self._start_recorder_thread = None

    def _enqueue_worker_starts(
        self, observed_starts: Sequence[tuple[str, int | None, datetime]]
    ) -> None:
        with self._start_lock:
            for base_id, pid, started_at in observed_starts:
                key = worker_start_instance_key(worker_id=base_id, pid=pid, started_at=started_at)
                if key not in self._recorded_worker_start_keys:
                    self._pending_worker_starts[key] = (base_id, pid, started_at)

    def _flush_pending_starts(
        self,
        *,
        now: datetime,
        deadline: float | None = None,
        include_workers: bool = True,
    ) -> bool:
        with self._start_lock:
            pending_api = self._pending_api_start
            pending_workers = dict(self._pending_worker_starts) if include_workers else {}
        if pending_api is None and not pending_workers:
            return False
        batch: list[
            tuple[Literal["api", "worker"], datetime, int | None, str | None, str | None]
        ] = [("api", pending_api[0], pending_api[1], None, None)] if pending_api is not None else []
        batch.extend(
            ("worker", started_at, pid, key, base_id)
            for key, (base_id, pid, started_at) in pending_workers.items()
        )
        if isinstance(self.diagnostics_store, ManagedDiagnosticsStore):
            self.diagnostics_store.record_service_starts(batch, now=now, deadline=deadline)
        else:
            self.diagnostics_store.record_service_starts(batch, deadline=deadline)
        with self._start_lock:
            if pending_api is not None and self._pending_api_start == pending_api:
                self._pending_api_start = None
            for key in pending_workers:
                self._pending_worker_starts.pop(key, None)
                self._recorded_worker_start_keys.add(key)
            if len(self._recorded_worker_start_keys) > _MAX_RECORDED_WORKER_START_KEYS:
                self._recorded_worker_start_keys.clear()
        return True

    def _disk_roots(self) -> tuple[Path, ...]:
        roots: list[Path] = [Path(self.settings.data_root)]
        if self.service_root is not None:
            roots.append(self.service_root)
        elif env_service := (os.environ.get("TRADING_MAX_SERVICE_ROOT") or "").strip():
            roots.append(Path(env_service))
        elif APP_ROOT is not None:
            roots.append(APP_ROOT)
        return tuple(roots)

    def _wrap_schedulers_readonly(
        self, *, now: datetime, deadline: float | None
    ) -> tuple[Any, Any, Any]:
        specs: tuple[tuple[Any, bool], ...] = (
            (self.intraday_scheduler, False),
            (self.performance_scheduler, False),
            (self.scheduler, True),
        )
        triggers_by_db: dict[Path, set[str]] = {}
        db_for_scheduler: list[Path | None] = []
        for sched, is_nightly in specs:
            queue_db = _scheduler_queue_db(sched) if sched is not None else None
            if queue_db is None:
                db_for_scheduler.append(None)
                continue
            db_path = queue_db.path.expanduser().resolve()
            db_for_scheduler.append(db_path)
            triggers_by_db.setdefault(db_path, set()).update(
                _scheduler_triggers(sched, nightly=is_nightly)
            )

        latest_by_db = {
            db_path: read_latest_jobs_by_trigger_readonly(
                db_path, sorted(triggers), now=now, deadline=deadline
            )
            for db_path, triggers in triggers_by_db.items()
        }
        wrapped = [
            _ReadOnlySchedulerProxy(sched, latest_by_db[db_path], nightly=is_nightly)
            if sched is not None and db_path is not None
            else sched
            for (sched, is_nightly), db_path in zip(specs, db_for_scheduler, strict=True)
        ]
        return wrapped[0], wrapped[1], wrapped[2]

    def _run_freshness_rule(
        self, now: datetime, *, deadline: float | None = None
    ) -> RuleEvaluationResult:
        if self.freshness_evaluator is not None:
            return evaluate_freshness_rule(self.freshness_evaluator(now), now=now)
        ro_store = (
            _ReadOnlyArtifactView(self.store)
            if getattr(self.store, "immutable_snapshots", None) is not None
            and getattr(self.store, "immutable_artifacts", None) is not None
            else self.store
        )
        wl_path = getattr(self.watchlist, "path", None)
        ro_watchlist = _PathWatchlistView(wl_path) if isinstance(wl_path, Path) else self.watchlist
        live_store = getattr(self.alert_monitor, "live_store", None)
        ro_alert = (
            _ReadOnlyAlertMonitorView(self.alert_monitor, ro_store=ro_store)
            if isinstance(getattr(live_store, "path", None), Path)
            else self.alert_monitor
        )
        ro_sector = (
            _ReadOnlySectorMonitorView(self.sector_monitor)
            if isinstance(getattr(self.sector_monitor, "status_path", None), Path)
            else self.sector_monitor
        )
        latest = ro_store.latest_manifest()
        research_fallback = getattr(self.settings, "research_enabled", None)
        any_sched_enabled = any(
            (
                bool(
                    getattr(
                        self.intraday_scheduler,
                        "enabled",
                        getattr(self.settings, "intraday_enabled", False),
                    )
                ),
                bool(
                    getattr(
                        self.performance_scheduler,
                        "enabled",
                        getattr(self.settings, "performance_enabled", False),
                    )
                ),
                bool(
                    getattr(
                        self.scheduler,
                        "enabled",
                        research_fallback
                        if research_fallback is not None
                        else getattr(self.settings, "nightly_enabled", False),
                    )
                ),
            )
        )
        ro_preferences = (
            _read_preferences_readonly(self.preferences, deadline=deadline)
            if self.preferences is not None
            else None
        )
        ro_intraday, ro_performance, ro_scheduler = self._wrap_schedulers_readonly(
            now=now, deadline=deadline
        )
        profiles = (
            _expected_broker_profiles_nonsecret(
                ro_preferences,
                deployment_mode=getattr(self.settings, "deployment_mode", "local_workstation"),
                data_root=getattr(self.settings, "data_root", None),
                has_snapshot=latest is not None,
            )
            if any_sched_enabled and ro_preferences is not None
            else None
        )
        report = evaluate_runtime_freshness(
            store=ro_store,
            latest=latest,
            settings=self.settings,
            intraday_scheduler=ro_intraday,
            performance_scheduler=ro_performance,
            scheduler=ro_scheduler,
            alert_monitor=ro_alert,
            sector_monitor=ro_sector,
            watchlist=ro_watchlist,
            preferences=ro_preferences,
            broker_profiles=profiles,
            now=now,
            redact_private=False,
        )
        return evaluate_freshness_rule(report, now=now)

    def _collect_worker_observation(
        self, now: datetime, *, deadline: float | None = None
    ) -> tuple[RuleEvaluationResult, list[tuple[str, int | None, datetime]]]:
        trading_db = getattr(getattr(self.jobs, "queue", None), "database", None)
        if not isinstance(trading_db, SqliteDatabase):
            return RuleEvaluationResult(succeeded=False), []
        snapshot = read_worker_snapshot_readonly(trading_db, now=now, deadline=deadline)
        cutoff = _as_utc(now) - timedelta(days=7)
        seen_keys: set[str] = set()
        observed_starts: list[tuple[str, int | None, datetime]] = []
        for hb in snapshot.heartbeats:
            if hb.started_at is None or _as_utc(hb.started_at) < cutoff:
                continue
            key = worker_start_instance_key(
                worker_id=hb.base_worker_id, pid=hb.pid, started_at=hb.started_at
            )
            if key not in seen_keys:
                seen_keys.add(key)
                observed_starts.append((hb.base_worker_id, hb.pid, hb.started_at))
        result = evaluate_worker_rule(
            snapshot,
            default_lease_seconds=int(getattr(self.settings, "worker_lease_seconds", 300)),
            now=now,
        )
        return result, observed_starts

    def _rule_deadline(self, deadline: float | None) -> float | None:
        if deadline is not None:
            return deadline
        return (
            None
            if self.rule_timeout_seconds <= 0.0
            else self._monotonic() + self.rule_timeout_seconds
        )

    def _run_account_refresh_rule(
        self,
        now: datetime,
        *,
        active_issues: Sequence[DiagnosticIssue] = (),
        deadline: float | None = None,
    ) -> RuleEvaluationResult:
        trading_db = getattr(getattr(self.jobs, "queue", None), "database", None)
        if not isinstance(trading_db, SqliteDatabase):
            return RuleEvaluationResult(succeeded=False)
        if (effective_deadline := self._rule_deadline(deadline)) is None:
            return RuleEvaluationResult(succeeded=False)
        window_start = _as_utc(now) - timedelta(hours=self.recent_window_hours)
        try:
            events = read_account_refresh_window(
                trading_db, since=window_start, deadline=effective_deadline
            )
            missing_scopes = missing_account_refresh_scopes(
                trading_db,
                active_issues,
                events,
                window_start=window_start,
                deadline=effective_deadline,
            )
        except TimeoutError:
            return RuleEvaluationResult(succeeded=False)
        return evaluate_account_refresh_window(events, now=now, missing_scopes=missing_scopes)

    def _run_filing_cache_rule(self, now: datetime, deadline: float) -> RuleEvaluationResult:
        over = bound_filing_cache(Path(self.settings.data_root), deadline=deadline)
        return RuleEvaluationResult(
            succeeded=True,
            active=(ObservedIssue("disk_space_low", "storage:filings", "minor", now),)
            if over
            else (),
        )

    def _run_disk_space_rule(self, now: datetime) -> RuleEvaluationResult:
        return evaluate_disk_space_rule(
            read_volume_available_bytes(self._disk_roots(), statvfs=self.statvfs), now=now
        )

    def _run_backup_rule(self, now: datetime) -> tuple[RuleEvaluationResult, bool, datetime | None]:
        policy = self.backup_policy_provider()
        captured = self._verified_capture_at if policy.configured else None
        if policy.configured and policy.verified_capture_at and policy.last_success_at:
            candidate = _as_utc(policy.verified_capture_at)
            if candidate <= _as_utc(policy.last_success_at) <= now:
                captured = candidate
        return evaluate_backup_rule(policy, now=now), policy.configured, captured

    def recovery_point_age_seconds(self, state: AdminStateResponse) -> int | None:
        captured = self._verified_capture_at
        if not state.backup_configured or captured is None or state.evaluated_at is None:
            return None
        elapsed = state.evaluated_at - captured
        return int(elapsed.total_seconds()) if elapsed >= timedelta(0) else None

    def _run_assistant_rule(
        self, now: datetime, *, deadline: float | None = None
    ) -> RuleEvaluationResult:
        if self.assistant_database is None:
            return RuleEvaluationResult(succeeded=True)
        if (effective_deadline := self._rule_deadline(deadline)) is None:
            return RuleEvaluationResult(succeeded=False)
        window_start = _as_utc(now) - timedelta(hours=self.recent_window_hours)
        try:
            chains = read_assistant_conversations_window(
                self.assistant_database, since=window_start, deadline=effective_deadline
            )
        except TimeoutError:
            return RuleEvaluationResult(succeeded=False)
        result = evaluate_assistant_rule(chains, now=now, window_start=window_start)
        events = read_model_limit_events(self.assistant_database, window_start, effective_deadline)
        return replace(result, point_in_time=result.point_in_time + events)

    def _run_service_restarts_rule(
        self, now: datetime, *, deadline: float | None = None
    ) -> RuleEvaluationResult:
        return evaluate_service_restarts_rule(self.diagnostics_store, now=now, deadline=deadline)

    def _run_batch_bounded(
        self,
        tasks: Mapping[str, Callable[[float], Any]],
        *,
        round_deadline: float,
        respect_stop: bool,
    ) -> dict[str, tuple[Any, BaseException | None, bool]] | None:
        now_mono = self._monotonic()
        effective_budget = min(self.rule_timeout_seconds, round_deadline - now_mono)
        outcomes: dict[str, tuple[Any, BaseException | None, bool]] = {}
        if effective_budget <= 0.0:
            return {
                name: (None, TimeoutError("diagnostic budget exhausted"), True) for name in tasks
            }

        deadline = now_mono + effective_budget
        pending: dict[str, dict[str, Any]] = {}
        for rule_name, fn in tasks.items():
            with self._inflight_lock:
                existing = self._inflight_rules.get(rule_name)
                if existing is not None and existing.is_alive():
                    outcomes[rule_name] = (
                        None,
                        TimeoutError("diagnostic rule still in flight"),
                        True,
                    )
                    continue
                self._inflight_rules.pop(rule_name, None)

            limit = deadline
            if rule_name == "data_freshness" and self._use_default_timeouts:
                limit = max(limit, round_deadline - self.rule_timeout_seconds)
            state: dict[str, Any] = {"done": False, "value": None, "error": None, "limit": limit}
            pending[rule_name] = state

            def runner(
                name: str = rule_name,
                target: Callable[[float], Any] = fn,
                box: dict[str, Any] = state,
            ) -> None:
                try:
                    box["value"] = target(box["limit"])
                except BaseException as exc:
                    box["error"] = exc
                finally:
                    with self._inflight_lock:
                        if self._inflight_rules.get(name) is threading.current_thread():
                            self._inflight_rules.pop(name, None)
                    with self._cond:
                        box["done"] = True
                        box["late"] = self._monotonic() > box["limit"]
                        self._cond.notify_all()

            thread = threading.Thread(
                target=runner, name=f"trading-max-diag-{rule_name}", daemon=True
            )
            with self._inflight_lock:
                self._inflight_rules[rule_name] = thread
            thread.start()

        with self._cond:
            while any(not box["done"] for box in pending.values()):
                if respect_stop and self._stop.is_set():
                    return None
                last_limit = max(box["limit"] for box in pending.values() if not box["done"])
                if (remaining := last_limit - self._monotonic()) <= 0:
                    break
                self._cond.wait(timeout=remaining)

        for rule_name, box in pending.items():
            if box.get("late", True):
                outcomes[rule_name] = (None, TimeoutError("diagnostic rule timed out"), True)
            else:
                outcomes[rule_name] = (
                    None if box["error"] is not None else box["value"],
                    box["error"],
                    False,
                )
        return outcomes

    def _degraded_snapshot(
        self,
        now: datetime,
        *,
        deadline: float | None = None,
        issue_code: DiagnosticIssueCode = "diagnostics_store_unavailable",
        subject: str = "store:diagnostics",
        impact: DiagnosticImpact = "outage",
        first_seen_at: datetime | None = None,
    ) -> AdminStateResponse:
        since = (
            first_seen_at
            or (
                self.diagnostics_store.failure_since_bounded(deadline=deadline)
                if isinstance(self.diagnostics_store, ManagedDiagnosticsStore)
                else None
            )
            or now
        )
        runtime_safety = (
            read_runtime_safety(self.diagnostics_store.data_root, now=now, deadline=deadline)
            if hasattr(self.diagnostics_store, "data_root")
            else RuntimeSafetyChecks()
        )
        return AdminStateResponse(
            evaluated_at=now,
            evaluation_status="degraded",
            backup_configured=self._last_backup_configured,
            retention_days=RESOLVED_ISSUE_RETENTION_DAYS,
            cursor=encode_cursor("0" * 32, 0),
            active_issues=[
                DiagnosticIssue(
                    event_id="evt_" + "0" * 24,
                    issue_code=issue_code,
                    subject=subject,
                    impact=impact,
                    status="active",
                    first_seen_at=since,
                    last_confirmed_at=now,
                    resolved_at=None,
                )
            ],
            runtime_safety=runtime_safety,
        )

    def _handle_store_error(
        self, exc: Exception, *, now: datetime, deadline: float
    ) -> AdminStateResponse:
        if not isinstance(exc, DiagnosticsUnavailableError) and isinstance(
            self.diagnostics_store, ManagedDiagnosticsStore
        ):
            self.diagnostics_store.mark_broken(exc, now=now, close_deadline=deadline)
        return self._degraded_snapshot(now, deadline=deadline)

    def evaluate_once(
        self, *, now: datetime | None = None, respect_stop: bool = False
    ) -> AdminStateResponse | None:
        """Run every diagnostic rule within per-rule and round budgets and persist atomically."""

        with self._eval_lock:
            with self._changes_lock:
                changes = tuple(self._pending_changes)
            now_utc = _as_utc(now or self._clock())
            cold_start = respect_stop and not self._initial_round.is_set()
            budget = self._startup_timeout_seconds if cold_start else self.round_timeout_seconds
            round_deadline = self._monotonic() + budget
            if respect_stop and self._stop.is_set():
                return None

            def round_timeout(stage: Literal["rules", "write", "readback"]) -> AdminStateResponse:
                subject = f"round:{stage}"
                LOGGER.warning(
                    "diagnostics round budget exhausted",
                    extra={
                        "component": "diagnostics",
                        "source": subject,
                        "stage": stage,
                        "error_code": "diagnostics.round_timeout",
                    },
                )
                self._pending_round_timeouts.append(
                    PointInTimeEvent(
                        "diagnostics_round_timeout",
                        subject,
                        "degraded",
                        f"round_timeout:{stage}:{now_utc.isoformat(timespec='microseconds')}",
                        now_utc,
                        now_utc,
                    )
                )
                return self._degraded_snapshot(
                    now_utc,
                    deadline=round_deadline,
                    issue_code="diagnostics_round_timeout",
                    subject=subject,
                    impact="degraded",
                    first_seen_at=now_utc,
                )

            recovery_info: tuple[datetime, PointInTimeEvent] | None = None
            try:
                if isinstance(self.diagnostics_store, ManagedDiagnosticsStore):
                    self.diagnostics_store.ensure_open(now=now_utc, deadline=round_deadline)
                    recovery_info = self.diagnostics_store.peek_recovered_outage(now=now_utc)
                    if recovery_info is not None:
                        with self._start_lock:
                            self._recorded_worker_start_keys.clear()
                    if _budget_exhausted(round_deadline, self._monotonic):
                        return round_timeout("rules")
                    active_refresh = self.diagnostics_store.active_issues_for_rule(
                        "account_refresh", now=now_utc, deadline=round_deadline
                    )
                else:
                    active_refresh = self.diagnostics_store.active_issues_for_rule(
                        "account_refresh", deadline=round_deadline
                    )
            except _STORE_ERRORS as exc:
                return self._handle_store_error(exc, now=now_utc, deadline=round_deadline)

            if _budget_exhausted(round_deadline, self._monotonic):
                return round_timeout("rules")

            rule_results: dict[str, RuleEvaluationResult] = {}

            def unwrap(
                rule_name: str, outcome: tuple[Any, BaseException | None, bool]
            ) -> tuple[bool, Any]:
                value, error, timed_out = outcome
                if not timed_out and error is None and value is not None:
                    return True, value
                exc = error or TimeoutError("diagnostic rule timed out")
                err_code = (
                    "diagnostics.rule_timeout"
                    if timed_out
                    else derive_error_code(exc)
                    if isinstance(exc, Exception)
                    else "diagnostics.rule_failed"
                )
                LOGGER.warning(
                    "diagnostic rule evaluation failed",
                    extra={
                        "component": "diagnostics",
                        "source": rule_name,
                        "error_code": err_code,
                        "error_type": type(exc).__name__,
                    },
                )
                rule_results[rule_name] = RuleEvaluationResult(succeeded=False)
                return False, None

            def task(rule_name: str, default_fn: Callable[[float], Any]) -> Callable[[float], Any]:
                override = self.rule_overrides.get(rule_name)
                return (
                    (lambda _dl, fn=override: fn(now_utc)) if override is not None else default_fn
                )

            raw_tasks: dict[str, Callable[[float], Any]] = {
                "data_freshness": lambda dl: self._run_freshness_rule(now_utc, deadline=dl),
                "worker": lambda dl: self._collect_worker_observation(now_utc, deadline=dl),
                "account_refresh": lambda dl: self._run_account_refresh_rule(
                    now_utc, active_issues=active_refresh, deadline=dl
                ),
                "filing_cache": lambda dl: self._run_filing_cache_rule(now_utc, dl),
                "disk_space": lambda _dl: self._run_disk_space_rule(now_utc),
                "backup": lambda _dl: self._run_backup_rule(now_utc),
                "assistant": lambda dl: self._run_assistant_rule(now_utc, deadline=dl),
            }
            outcomes = self._run_batch_bounded(
                {name: task(name, fn) for name, fn in raw_tasks.items()},
                round_deadline=round_deadline,
                respect_stop=respect_stop,
            )
            if outcomes is None:
                return None

            for rule_name in (
                "data_freshness",
                "account_refresh",
                "disk_space",
                "assistant",
                "filing_cache",
            ):
                ok, value = unwrap(rule_name, outcomes[rule_name])
                if ok:
                    rule_results[rule_name] = value

            ok_worker, worker_out = unwrap("worker", outcomes["worker"])
            if ok_worker:
                rule_results["worker"], observed_starts = worker_out
                self._enqueue_worker_starts(observed_starts)

            ok_backup, backup_out = unwrap("backup", outcomes["backup"])
            if ok_backup:
                rule_results["backup"], self._last_backup_configured, captured = backup_out

            if _budget_exhausted(round_deadline, self._monotonic):
                return round_timeout("rules")

            try:
                flushed_starts = self._flush_pending_starts(now=now_utc, deadline=round_deadline)
            except _STORE_ERRORS as exc:
                return self._handle_store_error(exc, now=now_utc, deadline=round_deadline)
            if flushed_starts and _budget_exhausted(round_deadline, self._monotonic):
                return round_timeout("write")

            restart_outcomes = self._run_batch_bounded(
                {
                    "service_restarts": task(
                        "service_restarts",
                        lambda dl: self._run_service_restarts_rule(now_utc, deadline=dl),
                    )
                },
                round_deadline=round_deadline,
                respect_stop=respect_stop,
            )
            if restart_outcomes is None:
                return None
            ok_restarts, restart_out = unwrap(
                "service_restarts", restart_outcomes["service_restarts"]
            )
            if ok_restarts:
                rule_results["service_restarts"] = restart_out
            if isinstance(self.diagnostics_store, ManagedDiagnosticsStore) and (
                self.diagnostics_store.degraded
            ):
                return self._degraded_snapshot(now_utc, deadline=round_deadline)

            if recovery_info is not None:
                rule_results["diagnostics_store"] = RuleEvaluationResult(
                    succeeded=True, point_in_time=(recovery_info[1],)
                )
            if changes:
                rule_results["settings"] = RuleEvaluationResult(
                    point_in_time=tuple(
                        PointInTimeEvent(
                            change.code,
                            "settings:change",
                            "minor",
                            change.at.isoformat(),
                            change.at,
                            change.at,
                        )
                        for change in changes
                    )
                )
            if self._pending_round_timeouts:
                rule_results["diagnostics_round"] = RuleEvaluationResult(
                    succeeded=True, point_in_time=tuple(self._pending_round_timeouts)
                )
            if respect_stop and self._stop.is_set():
                return None
            if _budget_exhausted(round_deadline, self._monotonic):
                return round_timeout(
                    "rules" if restart_outcomes["service_restarts"][2] else "write"
                )
            try:
                committed_at = self.diagnostics_store.reconcile_rules(
                    rule_results=rule_results,
                    now=now_utc,
                    backup_configured=self._last_backup_configured,
                    gap_window=timedelta(hours=self.recent_window_hours),
                    deadline=round_deadline,
                )
            except _STORE_ERRORS as exc:
                return self._handle_store_error(exc, now=now_utc, deadline=round_deadline)
            if committed_at == now_utc:
                if ok_backup:
                    self._verified_capture_at = captured
                if recovery_info is not None and isinstance(
                    self.diagnostics_store, ManagedDiagnosticsStore
                ):
                    self.diagnostics_store.acknowledge_recovered_outage(recovery_info[0])
                with self._changes_lock:
                    for _ in changes:
                        self._pending_changes.popleft()
                self._pending_round_timeouts.clear()
            if respect_stop and self._stop.is_set():
                return None
            if _budget_exhausted(round_deadline, self._monotonic):
                return round_timeout("readback")
            try:
                return self.diagnostics_store.read_state(deadline=round_deadline)
            except _STORE_ERRORS as exc:
                return self._handle_store_error(exc, now=now_utc, deadline=round_deadline)

    def _wait_until_next_run(self, delay: float) -> bool:
        return self._stop.wait(delay)

    def _loop(self) -> None:
        try:
            self._run_loop()
        finally:
            self.installation.close()

    def _run_loop(self) -> None:
        next_run = self._monotonic()
        while not self._stop.is_set():
            delay = next_run - self._monotonic()
            if delay > 0:
                if self._wait_until_next_run(delay):
                    return
                continue
            try:
                self.evaluate_once(respect_stop=True)
            except Exception as exc:
                LOGGER.warning(
                    "diagnostics evaluation loop failed",
                    extra={
                        "component": "diagnostics",
                        "error_code": derive_error_code(exc),
                        "error_type": type(exc).__name__,
                    },
                )
            finally:
                self._initial_round.set()
            with suppress(OSError, ValueError, KeyError):
                self.installation.tick()
            after_mono = self._monotonic()
            next_run += self.interval_seconds
            if next_run <= after_mono:
                next_run = after_mono + min(1.0, self.interval_seconds)

    def wait_for_initial_round(self) -> None:
        if self.enabled:
            self._initial_round.wait(self._startup_timeout_seconds)

    def start(self) -> None:
        if not self.enabled or (self._thread is not None and self._thread.is_alive()):
            return
        self._stop.clear()
        self._initial_round.clear()
        self._thread = threading.Thread(
            target=self._loop, name="trading-max-diagnostics", daemon=True
        )
        self._thread.start()

    def close(self, *, timeout: float = 5.0) -> bool:
        deadline = self._monotonic() + max(0.0, float(timeout))
        self._stop.set()
        self._initial_round.set()
        with self._cond:
            self._cond.notify_all()
        with self._start_lock:
            start_thread = self._start_recorder_thread
        for attr, thread, cap, label in (
            (
                "_thread",
                self._thread,
                None,
                "diagnostics monitor did not stop before shutdown deadline",
            ),
            (
                "_start_recorder_thread",
                start_thread,
                0.5,
                "diagnostics api start recorder still running at shutdown",
            ),
        ):
            if thread is not None and thread.is_alive():
                remaining = max(0.0, deadline - self._monotonic())
                thread.join(timeout=min(cap, remaining) if cap is not None else remaining)
                if thread.is_alive():
                    LOGGER.warning(label, extra={"component": "diagnostics"})
                    return False
            if attr == "_start_recorder_thread":
                with self._start_lock:
                    if self._start_recorder_thread is thread:
                        self._start_recorder_thread = None
            else:
                setattr(self, attr, None)
        if not self._eval_lock.acquire(timeout=max(0.0, deadline - self._monotonic())):
            LOGGER.warning(
                "diagnostics store close skipped after shutdown deadline",
                extra={"component": "diagnostics"},
            )
            return False
        try:
            with self._inflight_lock:
                still_running = any(t.is_alive() for t in self._inflight_rules.values())
            if still_running:
                LOGGER.warning(
                    "diagnostics rule thread still running at shutdown deadline",
                    extra={"component": "diagnostics"},
                )
                return False
            return self.diagnostics_store.close(deadline=deadline)
        finally:
            self._eval_lock.release()


__all__ = [
    "DEFAULT_DIAGNOSTICS_INTERVAL_SECONDS",
    "DEFAULT_RULE_TIMEOUT_SECONDS",
    "MAX_DIAGNOSTICS_INTERVAL_SECONDS",
    "MAX_ROUND_TIMEOUT_SECONDS",
    "DiagnosticsMonitor",
    "ManagedDiagnosticsStore",
]
