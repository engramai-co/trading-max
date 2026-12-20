"""Independent SQLite store for Hub diagnostics, cursors, and admin credentials."""

from __future__ import annotations

import hmac
import re
import secrets
import sqlite3
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, cast

from trading_max.infrastructure.sqlite import SqliteDatabase

from .contracts import (
    IMPACT_RANK,
    PINNED_ISSUE_CODES,
    RESOLVED_ISSUE_RETENTION_DAYS,
    ActiveAdminCredentialExistsError,
    AdminCredentialMetadata,
    AdminIssuesResponse,
    AdminStateResponse,
    CursorExpiredError,
    DiagnosticIssue,
    DiagnosticIssueCode,
    DiagnosticsUnavailableError,
    IncidentSegment,
    IssuedAdminCredential,
    PointInTimeEvent,
    RuleEvaluationResult,
    SettingsChange,
    decode_page_cursor,
    encode_cursor,
    issue_dedup_key,
    validate_subject,
    worker_start_instance_key,
)

DIAGNOSTICS_DB_FILENAME = "diagnostics.db"
EVALUATOR_RULE_NAME = "diagnostics_evaluator"
ADMIN_BEARER_PREFIX = "tmadm_"
_ADMIN_TOKEN_RE = re.compile(r"^tmadm_(?P<cid>[0-9a-f]{12})\.(?P<secret>[A-Za-z0-9_-]{32,128})$")
_SERVICE_START_RETENTION_DAYS = 7
_REQUIRED_DIAGNOSTICS_MIGRATIONS: tuple[str, ...] = (
    "0001_initial.sql",
    "0002_single_active_admin_credential.sql",
    "0003_merged_issues_and_last_gap_seq.sql",
    "0004_stale_price_count.sql",
)


def diagnostics_db_path(data_root: Path) -> Path:
    """Resolve the independent diagnostics SQLite path inside the Hub state root."""

    return data_root.expanduser().resolve() / DIAGNOSTICS_DB_FILENAME


def default_diagnostics_migrations_dir() -> Path:
    """Return the directory containing versioned SQL migrations for diagnostics.db."""

    migrations = Path(__file__).resolve().parent / "migrations"
    expected_diagnostics_migrations(migrations)
    return migrations


def expected_diagnostics_migrations(migrations_dir: Path | None = None) -> tuple[str, ...]:
    """Return sorted filenames of all diagnostics SQL migrations that must be applied."""

    directory = (
        migrations_dir
        if migrations_dir is not None
        else Path(__file__).resolve().parent / "migrations"
    )
    if not directory.is_dir():
        raise FileNotFoundError(f"diagnostics database migrations are unavailable: {directory}")
    migrations = tuple(sorted(path.name for path in directory.glob("*.sql") if path.is_file()))
    if not migrations or not set(_REQUIRED_DIAGNOSTICS_MIGRATIONS).issubset(migrations):
        raise FileNotFoundError(f"diagnostics database migrations are incomplete: {directory}")
    return migrations


def _is_sqlite_code(exc: sqlite3.OperationalError, code: int, *markers: str) -> bool:
    errcode = getattr(exc, "sqlite_errorcode", None)
    if errcode is not None and (errcode & 0xFF) == code:
        return True
    lowered = str(exc).lower()
    return any(marker in lowered for marker in markers)


@contextmanager
def readonly_snapshot(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run multiple read-only queries against a single consistent WAL snapshot."""

    if connection.in_transaction:
        yield connection
        return
    connection.execute("BEGIN DEFERRED")
    try:
        yield connection
    finally:
        if connection.in_transaction:
            connection.execute("ROLLBACK")


def ensure_schema_migrated_on_connection(
    connection: sqlite3.Connection,
    expected_migrations: Sequence[str],
) -> None:
    """Verify every required diagnostics migration has completed before serving reads."""

    if not expected_migrations or not set(_REQUIRED_DIAGNOSTICS_MIGRATIONS).issubset(
        expected_migrations
    ):
        raise DiagnosticsUnavailableError("diagnostics schema migration manifest incomplete")
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone()
    if table is None:
        raise DiagnosticsUnavailableError("diagnostics schema migration pending")
    applied = {
        str(row["version"])
        for row in connection.execute("SELECT version FROM schema_migrations").fetchall()
    }
    if not set(expected_migrations).issubset(applied):
        raise DiagnosticsUnavailableError("diagnostics schema migration pending")


@contextmanager
def open_readonly_sqlite(
    path: Path,
    *,
    busy_timeout_ms: int = 1000,
    deadline: float | None = None,
) -> Iterator[sqlite3.Connection | None]:
    """Open an independent read-only SQLite connection with optional deadline enforcement."""

    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("sqlite read budget exceeded")
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        yield None
        return
    effective_busy = max(0, int(busy_timeout_ms))
    if deadline is not None:
        remaining_ms = int(max(0.0, (deadline - time.monotonic()) * 1000.0))
        if remaining_ms <= 0:
            raise TimeoutError("sqlite read budget exceeded")
        effective_busy = min(effective_busy, remaining_ms)
    connection = sqlite3.connect(
        f"{resolved.as_uri()}?mode=ro",
        uri=True,
        check_same_thread=False,
        isolation_level=None,
    )
    try:
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={effective_busy}")
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA temp_store=MEMORY")
        if deadline is not None:
            connection.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)
        yield connection
    except sqlite3.OperationalError as exc:
        if deadline is not None and (
            _is_sqlite_code(exc, sqlite3.SQLITE_INTERRUPT, "interrupted")
            or time.monotonic() >= deadline
        ):
            raise TimeoutError("sqlite read budget exceeded") from exc
        raise
    finally:
        if deadline is not None:
            connection.set_progress_handler(None, 0)
        connection.close()


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.utcoffset() is None else value.astimezone(UTC)


def _iso(value: datetime) -> str:
    return _as_utc(value).isoformat(timespec="microseconds")


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return _as_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))


def _token_digest(salt_hex: str, secret: str) -> str:
    return hmac.digest(bytes.fromhex(salt_hex), secret.encode("utf-8"), "sha256").hex()


def _make_event_id(*parts: object) -> str:
    return f"evt_{sha256('|'.join(str(part) for part in parts).encode()).hexdigest()[:24]}"


def _row_to_issue(row: Any) -> DiagnosticIssue:
    first_seen = _parse_dt(row["first_seen_at"])
    last_confirmed = _parse_dt(row["last_confirmed_at"])
    if first_seen is None or last_confirmed is None:
        raise ValueError("diagnostic issue row is missing timestamps")
    return DiagnosticIssue(
        event_id=row["event_id"],
        issue_code=row["issue_code"],
        subject=row["subject"],
        impact=row["impact"],
        status=row["status"],
        first_seen_at=first_seen,
        last_confirmed_at=last_confirmed,
        resolved_at=_parse_dt(row["resolved_at"]),
        stale_price_count=row["stale_price_count"],
        merged_into_event_id=row["merged_into_event_id"],
    )


def _active_sort_key(issue: DiagnosticIssue) -> tuple[int, int, datetime, str]:
    return (
        0 if issue.issue_code in PINNED_ISSUE_CODES else 1,
        IMPACT_RANK.get(issue.impact, 99),
        issue.first_seen_at,
        issue.event_id,
    )


def verify_credential_on_connection(
    connection: sqlite3.Connection,
    token: str,
) -> Literal["valid", "revoked", "invalid"]:
    """Verify an admin bearer token against an open read-only diagnostics connection."""

    match = _ADMIN_TOKEN_RE.fullmatch(token)
    if match is None:
        return "invalid"
    row = connection.execute(
        "SELECT salt_hex, token_hash, revoked_at FROM admin_credentials WHERE credential_id = ?",
        (f"adm_{match.group('cid')}",),
    ).fetchone()
    if row is None or not hmac.compare_digest(
        _token_digest(row["salt_hex"], match.group("secret")), row["token_hash"]
    ):
        return "invalid"
    return "revoked" if row["revoked_at"] is not None else "valid"


def read_state_on_connection(connection: sqlite3.Connection) -> AdminStateResponse:
    """Read active issues and evaluation metadata from an open diagnostics connection."""

    with readonly_snapshot(connection):
        meta = connection.execute(
            "SELECT epoch, last_evaluated_at, last_evaluation_status, backup_configured, next_seq "
            "FROM diagnostics_meta WHERE id = 1"
        ).fetchone()
        if meta is None:
            raise DiagnosticsUnavailableError("diagnostics metadata is missing")
        rows = connection.execute(
            "SELECT event_id, issue_code, subject, impact, status, stale_price_count, "
            "first_seen_at, last_confirmed_at, resolved_at, merged_into_event_id "
            "FROM diagnostic_issues WHERE status = 'active'"
        ).fetchall()
    return AdminStateResponse(
        evaluated_at=_parse_dt(meta["last_evaluated_at"]),
        evaluation_status=meta["last_evaluation_status"],
        backup_configured=bool(meta["backup_configured"]),
        retention_days=RESOLVED_ISSUE_RETENTION_DAYS,
        cursor=encode_cursor(meta["epoch"], int(meta["next_seq"])),
        active_issues=sorted((_row_to_issue(row) for row in rows), key=_active_sort_key),
    )


def read_issues_on_connection(
    connection: sqlite3.Connection,
    *,
    cursor: str | None = None,
    limit: int = 100,
) -> AdminIssuesResponse:
    """Read paginated diagnostic issues from an open diagnostics connection."""

    bounded_limit = max(1, min(limit, 500))
    parsed_cursor = decode_page_cursor(cursor) if cursor is not None else None
    with readonly_snapshot(connection):
        meta = connection.execute(
            "SELECT epoch, last_evaluated_at, cursor_floor_seq, next_seq "
            "FROM diagnostics_meta WHERE id = 1"
        ).fetchone()
        if meta is None:
            raise DiagnosticsUnavailableError("diagnostics metadata is missing")
        epoch = str(meta["epoch"])
        floor_seq = int(meta["cursor_floor_seq"])
        max_seq = int(meta["next_seq"])
        evaluated_at = _parse_dt(meta["last_evaluated_at"])
        if parsed_cursor is None:
            after_seq, catchup_mode = 0, True
        else:
            cursor_epoch, cursor_seq, is_catchup = parsed_cursor
            if (
                cursor_epoch != epoch
                or cursor_seq > max_seq
                or (not is_catchup and cursor_seq < floor_seq)
            ):
                raise CursorExpiredError("cursor no longer matches retained history")
            after_seq, catchup_mode = cursor_seq, is_catchup
        rows = connection.execute(
            "SELECT event_id, issue_code, subject, impact, status, stale_price_count, "
            "first_seen_at, last_confirmed_at, resolved_at, merged_into_event_id, update_seq "
            "FROM diagnostic_issues WHERE update_seq > ? ORDER BY update_seq ASC LIMIT ?",
            (after_seq, bounded_limit + 1),
        ).fetchall()

    has_more = len(rows) > bounded_limit
    page = rows[:bounded_limit]
    if catchup_mode:
        next_cursor = (
            encode_cursor(epoch, int(page[-1]["update_seq"]), catchup=True)
            if has_more and page
            else encode_cursor(epoch, max_seq, catchup=False)
        )
    else:
        next_cursor = encode_cursor(
            epoch, int(page[-1]["update_seq"]) if page else after_seq, catchup=False
        )
    issues, changes = [], []
    for row in page:
        if row["subject"] == "settings:change":
            changes.append(SettingsChange(code=row["issue_code"], at=row["first_seen_at"]))
        else:
            issues.append(_row_to_issue(row))
    return AdminIssuesResponse(
        evaluated_at=evaluated_at,
        next_cursor=next_cursor,
        has_more=has_more,
        issues=issues,
        settings_changes=changes,
    )


def _revoke_on_connection(
    connection: sqlite3.Connection,
    *,
    credential_id: str | None,
    revoke_all: bool,
    revoked_iso: str,
) -> Literal["revoked", "already_revoked", "not_found"] | int:
    if revoke_all:
        return int(
            connection.execute(
                "UPDATE admin_credentials SET revoked_at = ? WHERE revoked_at IS NULL",
                (revoked_iso,),
            ).rowcount
        )
    target = (credential_id or "").strip()
    row = connection.execute(
        "SELECT revoked_at FROM admin_credentials WHERE credential_id = ?",
        (target,),
    ).fetchone()
    if row is None:
        return "not_found"
    if row["revoked_at"] is not None:
        return "already_revoked"
    connection.execute(
        "UPDATE admin_credentials SET revoked_at = ? WHERE credential_id = ?",
        (revoked_iso, target),
    )
    return "revoked"


def revoke_admin_credential_direct(
    data_root: Path,
    *,
    credential_id: str | None = None,
    revoke_all: bool = False,
    now: datetime | None = None,
) -> Literal["revoked", "already_revoked", "not_found"] | int:
    """Revoke admin credential(s) directly without running schema migrations."""

    path = diagnostics_db_path(data_root)
    if not path.is_file():
        return 0 if revoke_all else "not_found"
    revoked_iso = _iso(now or datetime.now(UTC))
    connection = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        connection.execute("PRAGMA synchronous=FULL")
        if (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'admin_credentials'"
            ).fetchone()
            is None
        ):
            return 0 if revoke_all else "not_found"
        connection.execute("BEGIN IMMEDIATE")
        try:
            outcome = _revoke_on_connection(
                connection,
                credential_id=credential_id,
                revoke_all=revoke_all,
                revoked_iso=revoked_iso,
            )
            if outcome in {"not_found", "already_revoked"}:
                connection.rollback()
            else:
                connection.commit()
            return outcome
        except Exception:
            connection.rollback()
            raise
    finally:
        connection.close()


class DiagnosticsStore:
    """Durable, isolated SQLite store for Hub issues and read-only admin credentials."""

    def __init__(
        self,
        data_root: Path,
        *,
        migrations_dir: Path | None = None,
        deadline: float | None = None,
    ) -> None:
        self.data_root = data_root.expanduser().resolve()
        self.path = diagnostics_db_path(self.data_root)
        resolved_migrations = (
            migrations_dir if migrations_dir is not None else default_diagnostics_migrations_dir()
        )
        expected_diagnostics_migrations(resolved_migrations)
        self.database = SqliteDatabase(
            self.path,
            migrations_dir=resolved_migrations,
            deadline=deadline,
            synchronous="FULL",
        )
        self._ensure_meta(deadline=deadline)

    @contextmanager
    def _bounded_connection(self, *, deadline: float | None) -> Iterator[sqlite3.Connection]:
        if deadline is None:
            with self.database.read() as connection:
                yield connection
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not self.database._lock.acquire(timeout=remaining):
            raise TimeoutError("diagnostics database budget exceeded")
        try:
            remaining_ms = int(max(0.0, (deadline - time.monotonic()) * 1000.0))
            if remaining_ms <= 0:
                raise TimeoutError("diagnostics database budget exceeded")
            self.database.connection.execute(f"PRAGMA busy_timeout={min(5000, remaining_ms)}")
            try:
                yield self.database.connection
            except sqlite3.OperationalError as exc:
                if (
                    _is_sqlite_code(exc, sqlite3.SQLITE_BUSY, "locked", "busy")
                    or time.monotonic() >= deadline
                ):
                    raise TimeoutError("diagnostics database budget exceeded") from exc
                raise
            finally:
                self.database.connection.execute("PRAGMA busy_timeout=5000")
        finally:
            self.database._lock.release()

    @contextmanager
    def _durable_write(self, *, deadline: float | None = None) -> Iterator[sqlite3.Connection]:
        with self._bounded_connection(deadline=deadline), self.database.durable_write() as conn:
            yield conn

    def _ensure_meta(self, *, deadline: float | None = None) -> None:
        with self._durable_write(deadline=deadline) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO diagnostics_meta "
                "(id, epoch, last_evaluated_at, last_evaluation_status, "
                "backup_configured, cursor_floor_seq, next_seq, last_gap_seq) "
                "VALUES (1, ?, NULL, 'never', 0, 0, 0, 0)",
                (uuid.uuid4().hex,),
            )

    def close(self, *, deadline: float | None = None) -> bool:
        return self.database.close(deadline=deadline)

    def issue_credential(
        self,
        *,
        label: str = "",
        replace: bool = False,
        now: datetime | None = None,
    ) -> IssuedAdminCredential:
        """Mint one OVH read-only credential, enforcing at most one active key per Hub."""

        created = _as_utc(now or datetime.now(UTC))
        created_iso = _iso(created)
        cleaned_label = label.strip()[:64]
        raw_id = secrets.token_hex(6)
        credential_id = f"adm_{raw_id}"
        secret = secrets.token_urlsafe(32)
        salt_hex = secrets.token_hex(16)
        token_hash = _token_digest(salt_hex, secret)
        with self._durable_write() as connection:
            if replace:
                connection.execute(
                    "UPDATE admin_credentials SET revoked_at = ? WHERE revoked_at IS NULL",
                    (created_iso,),
                )
            else:
                existing = connection.execute(
                    "SELECT credential_id FROM admin_credentials WHERE revoked_at IS NULL LIMIT 1"
                ).fetchone()
                if existing is not None:
                    raise ActiveAdminCredentialExistsError(
                        f"an active admin credential already exists ({existing['credential_id']}); "
                        "pass --replace to rotate it atomically"
                    )
            try:
                connection.execute(
                    "INSERT INTO admin_credentials "
                    "(credential_id, label, salt_hex, token_hash, created_at, revoked_at) "
                    "VALUES (?, ?, ?, ?, ?, NULL)",
                    (credential_id, cleaned_label, salt_hex, token_hash, created_iso),
                )
            except sqlite3.IntegrityError as exc:
                raise ActiveAdminCredentialExistsError(
                    "an active admin credential already exists; pass --replace to rotate it"
                ) from exc
        return IssuedAdminCredential(
            credential_id=credential_id,
            label=cleaned_label,
            created_at=created,
            token=f"{ADMIN_BEARER_PREFIX}{raw_id}.{secret}",
        )

    def revoke_credential(
        self,
        credential_id: str,
        *,
        now: datetime | None = None,
    ) -> Literal["revoked", "already_revoked", "not_found"]:
        with self._durable_write() as connection:
            outcome = _revoke_on_connection(
                connection,
                credential_id=credential_id,
                revoke_all=False,
                revoked_iso=_iso(now or datetime.now(UTC)),
            )
            return cast(Literal["revoked", "already_revoked", "not_found"], outcome)

    def revoke_all_credentials(self, *, now: datetime | None = None) -> int:
        with self._durable_write() as connection:
            return int(
                _revoke_on_connection(
                    connection,
                    credential_id=None,
                    revoke_all=True,
                    revoked_iso=_iso(now or datetime.now(UTC)),
                )
            )

    def list_credentials(self) -> list[AdminCredentialMetadata]:
        with self.database.read() as connection:
            rows = connection.execute(
                "SELECT credential_id, label, created_at, revoked_at "
                "FROM admin_credentials ORDER BY created_at DESC, credential_id ASC"
            ).fetchall()
        return [
            AdminCredentialMetadata(
                credential_id=row["credential_id"],
                label=row["label"],
                created_at=created,
                revoked_at=_parse_dt(row["revoked_at"]),
            )
            for row in rows
            if (created := _parse_dt(row["created_at"])) is not None
        ]

    def verify_credential(self, token: str) -> Literal["valid", "revoked", "invalid"]:
        with self.database.read() as connection:
            return verify_credential_on_connection(connection, token)

    def record_service_starts(
        self,
        entries: Sequence[
            tuple[Literal["api", "worker"], datetime, int | None, str | None, str | None]
        ],
        *,
        deadline: float | None = None,
    ) -> None:
        if not entries:
            return
        rows: list[tuple[str, str, int | None, str]] = []
        for service_name, started_at, pid, instance_key, worker_id in entries:
            instant = _as_utc(started_at)
            started_iso = _iso(instant)
            if instance_key is not None:
                resolved_key = instance_key
            elif service_name == "worker":
                resolved_key = worker_start_instance_key(
                    worker_id=worker_id, pid=pid, started_at=instant
                )
            else:
                resolved_key = f"{service_name}:{pid if pid is not None else 0}:{started_iso}"
            rows.append((service_name, started_iso, pid, resolved_key))
        with self._durable_write(deadline=deadline) as connection:
            connection.executemany(
                "INSERT OR IGNORE INTO service_starts "
                "(service_name, started_at, pid, instance_key) VALUES (?, ?, ?, ?)",
                rows,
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
        now_utc = _as_utc(now)
        window_start = now_utc - timedelta(seconds=max(1, window_seconds))
        with self._bounded_connection(deadline=deadline) as connection:
            rows = connection.execute(
                "SELECT started_at FROM service_starts "
                "WHERE service_name = ? AND started_at >= ? AND started_at <= ? "
                "ORDER BY started_at ASC",
                (service_name, _iso(window_start), _iso(now_utc)),
            ).fetchall()
        return [ts for row in rows if (ts := _parse_dt(row["started_at"])) is not None]

    def active_issues_for_rule(
        self,
        rule_name: str,
        *,
        deadline: float | None = None,
    ) -> list[DiagnosticIssue]:
        with self._bounded_connection(deadline=deadline) as connection:
            rows = connection.execute(
                "SELECT event_id, issue_code, subject, impact, status, stale_price_count, "
                "first_seen_at, last_confirmed_at, resolved_at, merged_into_event_id "
                "FROM diagnostic_issues WHERE rule_name = ? AND status = 'active'",
                (rule_name,),
            ).fetchall()
        return [_row_to_issue(row) for row in rows]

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
        """Apply one complete rule-evaluation pass atomically and enforce retention."""

        now_utc = _as_utc(now)
        retention_cutoff = now_utc - timedelta(days=max(1, retention_days))
        any_rule_failed = any(
            (not result.succeeded) or bool(result.missing_subjects)
            for result in rule_results.values()
        )

        with self._durable_write(deadline=deadline) as connection:
            meta = connection.execute(
                "SELECT last_evaluated_at, next_seq, cursor_floor_seq, last_gap_seq "
                "FROM diagnostics_meta WHERE id = 1"
            ).fetchone()
            prev_evaluated_at = _parse_dt(meta["last_evaluated_at"])
            if prev_evaluated_at is not None and now_utc < prev_evaluated_at:
                return prev_evaluated_at
            next_seq = int(meta["next_seq"])
            cursor_floor_seq = int(meta["cursor_floor_seq"])
            latest_gap_seq = int(meta["last_gap_seq"])

            def allocate_seq() -> int:
                nonlocal next_seq
                next_seq += 1
                return next_seq

            def find_active(dedup_key: str) -> Any:
                return connection.execute(
                    "SELECT event_id, impact, first_seen_at, last_confirmed_at, stale_price_count, update_seq "
                    "FROM diagnostic_issues WHERE dedup_key = ? AND status = 'active'",
                    (dedup_key,),
                ).fetchone()

            def insert_issue(
                event_id: str,
                dedup_key: str,
                rule_name: str,
                issue_code: str,
                subject: str,
                impact: str,
                status: str,
                first_seen: datetime,
                last_confirmed: datetime,
                resolved_at: datetime | None = None,
                seq: int | None = None,
                stale_price_count: int | None = None,
            ) -> None:
                params = (
                    event_id,
                    dedup_key,
                    rule_name,
                    issue_code,
                    subject,
                    impact,
                    status,
                    _iso(first_seen),
                    _iso(last_confirmed),
                    _iso(resolved_at) if resolved_at is not None else None,
                    allocate_seq() if seq is None else seq,
                    stale_price_count,
                )
                connection.execute(
                    "INSERT INTO diagnostic_issues "
                    "(event_id, dedup_key, rule_name, issue_code, subject, impact, status, "
                    "first_seen_at, last_confirmed_at, resolved_at, merged_into_event_id, "
                    "update_seq, stale_price_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
                    params,
                )

            def record_point(rule_name: str, event: PointInTimeEvent) -> int | None:
                resolved_utc = min(_as_utc(event.resolved_at), now_utc)
                if resolved_utc < retention_cutoff:
                    return None
                clean_subject = validate_subject(event.subject)
                eid = _make_event_id("point", event.issue_code, clean_subject, event.fingerprint)
                if connection.execute(
                    "SELECT 1 FROM diagnostic_issues WHERE event_id = ?", (eid,)
                ).fetchone():
                    return None
                first = min(_as_utc(event.first_seen_at), resolved_utc)
                dedup = issue_dedup_key(event.issue_code, clean_subject)
                seq = allocate_seq()
                insert_issue(
                    eid,
                    dedup,
                    rule_name,
                    event.issue_code,
                    clean_subject,
                    event.impact,
                    "resolved",
                    first,
                    resolved_utc,
                    resolved_utc,
                    seq,
                )
                return seq

            if (
                gap_window is not None
                and prev_evaluated_at is not None
                and (now_utc - prev_evaluated_at) > gap_window
            ):
                gap_seq = record_point(
                    EVALUATOR_RULE_NAME,
                    PointInTimeEvent(
                        "diagnostics_monitoring_gap",
                        "monitor:diagnostics",
                        "degraded",
                        f"gap:{_iso(prev_evaluated_at)}",
                        prev_evaluated_at,
                        now_utc,
                    ),
                )
                if gap_seq is not None:
                    latest_gap_seq = max(latest_gap_seq, gap_seq)

            def confirm_active(
                existing: Any,
                *,
                impact: str,
                confirm_at: datetime,
                stale_price_count: int | None = None,
            ) -> None:
                confirmed = _iso(
                    max(_parse_dt(existing["last_confirmed_at"]) or confirm_at, confirm_at)
                )
                if (
                    existing["impact"] != impact
                    or existing["stale_price_count"] != stale_price_count
                    or int(existing["update_seq"]) < latest_gap_seq
                ):
                    connection.execute(
                        "UPDATE diagnostic_issues "
                        "SET impact = ?, last_confirmed_at = ?, stale_price_count = ?, update_seq = ? WHERE event_id = ?",
                        (
                            impact,
                            confirmed,
                            stale_price_count,
                            allocate_seq(),
                            existing["event_id"],
                        ),
                    )
                else:
                    connection.execute(
                        "UPDATE diagnostic_issues SET last_confirmed_at = ? WHERE event_id = ?",
                        (confirmed, existing["event_id"]),
                    )

            def resolve_active(row: Any, resolve_at: datetime) -> None:
                first_seen = _parse_dt(row["first_seen_at"]) or now_utc
                iso = _iso(max(first_seen, min(_as_utc(resolve_at), now_utc)))
                connection.execute(
                    "UPDATE diagnostic_issues "
                    "SET status = 'resolved', last_confirmed_at = ?, resolved_at = ?, "
                    "update_seq = ? WHERE event_id = ?",
                    (iso, iso, allocate_seq(), row["event_id"]),
                )

            def upsert_active(
                rule_name: str,
                issue_code: DiagnosticIssueCode,
                subject: str,
                impact: str,
                observed_at: datetime | None,
                stale_price_count: int | None = None,
            ) -> None:
                clean_subject = validate_subject(subject)
                dedup_key = issue_dedup_key(issue_code, clean_subject)
                if (existing := find_active(dedup_key)) is not None:
                    confirm_active(
                        existing,
                        impact=impact,
                        confirm_at=now_utc,
                        stale_price_count=stale_price_count,
                    )
                    return
                first_seen = (
                    min(_as_utc(observed_at), now_utc) if observed_at is not None else now_utc
                )
                seq = allocate_seq()
                eid = _make_event_id("incident", issue_code, clean_subject, _iso(first_seen), seq)
                insert_issue(
                    eid,
                    dedup_key,
                    rule_name,
                    issue_code,
                    clean_subject,
                    impact,
                    "active",
                    first_seen,
                    now_utc,
                    None,
                    seq,
                    stale_price_count,
                )

            def resolve_unmatched_active(row: Any) -> None:
                stale_end = (
                    _parse_dt(row["last_confirmed_at"])
                    or _parse_dt(row["first_seen_at"])
                    or now_utc
                )
                resolve_active(row, stale_end)

            def merge_issue(row: Any, target_event_id: str) -> None:
                row_first = _parse_dt(row["first_seen_at"]) or now_utc
                row_confirmed = max(row_first, _parse_dt(row["last_confirmed_at"]) or row_first)
                merged_at = max(row_confirmed, now_utc)
                connection.execute(
                    "UPDATE diagnostic_issues "
                    "SET status = 'merged', merged_into_event_id = ?, resolved_at = ?, "
                    "update_seq = ? WHERE event_id = ?",
                    (target_event_id, _iso(merged_at), allocate_seq(), row["event_id"]),
                )
                chained = connection.execute(
                    "SELECT event_id, first_seen_at, last_confirmed_at, resolved_at "
                    "FROM diagnostic_issues "
                    "WHERE status = 'merged' AND merged_into_event_id = ? "
                    "ORDER BY update_seq ASC",
                    (row["event_id"],),
                ).fetchall()
                for child in chained:
                    child_first = _parse_dt(child["first_seen_at"]) or now_utc
                    child_confirmed = max(
                        child_first, _parse_dt(child["last_confirmed_at"]) or child_first
                    )
                    child_resolved = _parse_dt(child["resolved_at"]) or child_confirmed
                    child_merged_at = max(child_confirmed, child_resolved, now_utc)
                    connection.execute(
                        "UPDATE diagnostic_issues "
                        "SET merged_into_event_id = ?, resolved_at = ?, update_seq = ? "
                        "WHERE event_id = ?",
                        (target_event_id, _iso(child_merged_at), allocate_seq(), child["event_id"]),
                    )

            def reconcile_restart_segments(
                rule_name: str, segments: Sequence[IncidentSegment]
            ) -> None:
                active_ids_kept: set[str] = set()
                for seg in segments:
                    clean_subject = validate_subject(seg.subject)
                    dedup_key = issue_dedup_key(seg.issue_code, clean_subject)
                    eid = _make_event_id("segment", seg.issue_code, clean_subject, seg.fingerprint)
                    seg_first = min(_as_utc(seg.first_seen_at), now_utc)
                    seg_resolved = (
                        max(seg_first, min(_as_utc(seg.resolved_at), now_utc))
                        if seg.resolved_at is not None
                        else None
                    )
                    if seg_resolved is not None and seg_resolved < retention_cutoff:
                        continue
                    seg_end = seg_resolved if seg_resolved is not None else now_utc
                    candidates = connection.execute(
                        "SELECT event_id, impact, status, first_seen_at, last_confirmed_at, "
                        "resolved_at, update_seq FROM diagnostic_issues "
                        "WHERE dedup_key = ? AND first_seen_at <= ? "
                        "AND (status = 'active' OR (status = 'resolved' AND resolved_at >= ?)) "
                        "ORDER BY first_seen_at ASC, rowid ASC, event_id ASC",
                        (dedup_key, _iso(seg_end), _iso(seg_first)),
                    ).fetchall()
                    overlapping: list[Any] = []
                    for row in candidates:
                        row_first = _parse_dt(row["first_seen_at"])
                        if row_first is None:
                            continue
                        if row["status"] == "active":
                            row_confirmed = _parse_dt(row["last_confirmed_at"]) or row_first
                            if seg_first <= row_confirmed or (
                                seg.is_leading
                                and row_first <= seg_first
                                and seg_first - row_confirmed <= timedelta(seconds=600)
                            ):
                                overlapping.append(row)
                        else:
                            overlapping.append(row)

                    if not overlapping:
                        if seg_resolved is None and (stale := find_active(dedup_key)) is not None:
                            resolve_unmatched_active(stale)
                        insert_issue(
                            eid,
                            dedup_key,
                            rule_name,
                            seg.issue_code,
                            clean_subject,
                            seg.impact,
                            "active" if seg_resolved is None else "resolved",
                            seg_first,
                            now_utc if seg_resolved is None else seg_resolved,
                            seg_resolved,
                        )
                        if seg_resolved is None:
                            active_ids_kept.add(eid)
                        continue

                    target = overlapping[0]
                    absorbed = overlapping[1:]
                    for other in absorbed:
                        merge_issue(other, target["event_id"])

                    all_firsts = [seg_first]
                    all_confirmed = [now_utc] if seg_resolved is None else []
                    all_resolved = [seg_resolved] if seg_resolved is not None else []
                    for row in overlapping:
                        if (rf := _parse_dt(row["first_seen_at"])) is not None:
                            all_firsts.append(rf)
                        if (rc := _parse_dt(row["last_confirmed_at"])) is not None:
                            all_confirmed.append(rc)
                        if (
                            row["status"] == "resolved"
                            and (rr := _parse_dt(row["resolved_at"])) is not None
                        ):
                            all_resolved.append(rr)

                    row_first = _parse_dt(target["first_seen_at"]) or seg_first
                    new_first = min(all_firsts)
                    if seg_resolved is None:
                        if (
                            target["status"] != "active"
                            and (stale := find_active(dedup_key)) is not None
                            and stale["event_id"] != target["event_id"]
                        ):
                            resolve_unmatched_active(stale)
                        confirmed = max(all_confirmed)
                        if (
                            target["status"] != "active"
                            or target["impact"] != seg.impact
                            or new_first != row_first
                            or int(target["update_seq"]) < latest_gap_seq
                            or bool(absorbed)
                        ):
                            connection.execute(
                                "UPDATE diagnostic_issues "
                                "SET status = 'active', impact = ?, first_seen_at = ?, "
                                "last_confirmed_at = ?, resolved_at = NULL, update_seq = ? "
                                "WHERE event_id = ?",
                                (
                                    seg.impact,
                                    _iso(new_first),
                                    _iso(confirmed),
                                    allocate_seq(),
                                    target["event_id"],
                                ),
                            )
                        else:
                            connection.execute(
                                "UPDATE diagnostic_issues "
                                "SET last_confirmed_at = ? WHERE event_id = ?",
                                (_iso(confirmed), target["event_id"]),
                            )
                        active_ids_kept.add(target["event_id"])
                    else:
                        row_resolved = _parse_dt(target["resolved_at"])
                        new_resolved = max(new_first, *all_resolved)
                        if (
                            target["status"] != "resolved"
                            or target["impact"] != seg.impact
                            or new_first != row_first
                            or row_resolved != new_resolved
                            or bool(absorbed)
                        ):
                            resolved_iso = _iso(new_resolved)
                            connection.execute(
                                "UPDATE diagnostic_issues "
                                "SET status = 'resolved', impact = ?, first_seen_at = ?, "
                                "last_confirmed_at = ?, resolved_at = ?, update_seq = ? "
                                "WHERE event_id = ?",
                                (
                                    seg.impact,
                                    _iso(new_first),
                                    resolved_iso,
                                    resolved_iso,
                                    allocate_seq(),
                                    target["event_id"],
                                ),
                            )

                for row in connection.execute(
                    "SELECT event_id, first_seen_at, last_confirmed_at "
                    "FROM diagnostic_issues WHERE rule_name = ? AND status = 'active' "
                    "AND issue_code = 'service_restart_loop'",
                    (rule_name,),
                ).fetchall():
                    if row["event_id"] not in active_ids_kept:
                        resolve_unmatched_active(row)

            for rule_name, result in sorted(rule_results.items()):
                rule_subject = validate_subject(f"rule:{rule_name}")
                evaluator_dedup = issue_dedup_key("diagnostics_rule_failed", rule_subject)
                if not result.succeeded:
                    upsert_active(
                        EVALUATOR_RULE_NAME,
                        "diagnostics_rule_failed",
                        rule_subject,
                        "degraded",
                        now_utc,
                    )
                    continue

                if (evaluator_row := find_active(evaluator_dedup)) is not None:
                    resolve_active(evaluator_row, now_utc)

                sub_prefix = f"rule:{rule_name}."
                missing_keys: set[str] = set()
                for scope in result.missing_subjects:
                    sub_subject = validate_subject(f"{sub_prefix}{scope}")
                    missing_keys.add(issue_dedup_key("diagnostics_rule_failed", sub_subject))
                    upsert_active(
                        EVALUATOR_RULE_NAME,
                        "diagnostics_rule_failed",
                        sub_subject,
                        "degraded",
                        now_utc,
                    )
                for row in connection.execute(
                    "SELECT event_id, dedup_key, first_seen_at, last_confirmed_at "
                    "FROM diagnostic_issues WHERE rule_name = ? AND status = 'active' "
                    "AND issue_code = 'diagnostics_rule_failed' AND substr(subject, 1, ?) = ?",
                    (EVALUATOR_RULE_NAME, len(sub_prefix), sub_prefix),
                ).fetchall():
                    if row["dedup_key"] not in missing_keys:
                        resolve_active(row, now_utc)

                if result.mode == "windowed":
                    segment_ids = {
                        _make_event_id(
                            "segment",
                            seg.issue_code,
                            validate_subject(seg.subject),
                            seg.fingerprint,
                        )
                        for seg in result.segments
                    }
                    for dedup_key, resolve_at in result.leading_resolutions.items():
                        resolve_utc = min(_as_utc(resolve_at), now_utc)
                        active_row = find_active(dedup_key)
                        if active_row is None or active_row["event_id"] in segment_ids:
                            continue
                        active_first = _parse_dt(active_row["first_seen_at"])
                        if active_first is None or active_first <= resolve_utc:
                            resolve_active(active_row, resolve_utc)

                    restart_segments = [
                        seg for seg in result.segments if seg.issue_code == "service_restart_loop"
                    ]
                    other_segments = [
                        seg for seg in result.segments if seg.issue_code != "service_restart_loop"
                    ]
                    if rule_name == "service_restarts" or restart_segments:
                        reconcile_restart_segments(rule_name, restart_segments)

                    for seg in other_segments:
                        clean_subject = validate_subject(seg.subject)
                        dedup_key = issue_dedup_key(seg.issue_code, clean_subject)
                        eid = _make_event_id(
                            "segment", seg.issue_code, clean_subject, seg.fingerprint
                        )
                        first_seen = min(_as_utc(seg.first_seen_at), now_utc)
                        existing = connection.execute(
                            "SELECT event_id, impact, status, first_seen_at, "
                            "last_confirmed_at, stale_price_count, update_seq "
                            "FROM diagnostic_issues WHERE event_id = ?",
                            (eid,),
                        ).fetchone()

                        if seg.resolved_at is not None:
                            resolved_utc = max(first_seen, min(_as_utc(seg.resolved_at), now_utc))
                            if resolved_utc < retention_cutoff:
                                continue
                            if existing is not None:
                                if existing["status"] == "active":
                                    resolve_active(existing, resolved_utc)
                                continue
                            if seg.is_leading:
                                active_row = find_active(dedup_key)
                                if active_row is not None:
                                    active_first = _parse_dt(active_row["first_seen_at"])
                                    if active_first is None or active_first <= first_seen:
                                        resolve_active(active_row, resolved_utc)
                                        continue
                                if connection.execute(
                                    "SELECT 1 FROM diagnostic_issues "
                                    "WHERE dedup_key = ? AND status = 'resolved' "
                                    "AND first_seen_at <= ? AND resolved_at >= ? LIMIT 1",
                                    (dedup_key, _iso(first_seen), _iso(resolved_utc)),
                                ).fetchone():
                                    continue
                            insert_issue(
                                eid,
                                dedup_key,
                                rule_name,
                                seg.issue_code,
                                clean_subject,
                                seg.impact,
                                "resolved",
                                first_seen,
                                resolved_utc,
                                resolved_utc,
                            )
                            continue

                        if existing is not None:
                            if existing["status"] == "active":
                                confirm_active(existing, impact=seg.impact, confirm_at=now_utc)
                            continue
                        if (active_row := find_active(dedup_key)) is not None:
                            confirm_active(active_row, impact=seg.impact, confirm_at=now_utc)
                            continue
                        insert_issue(
                            eid,
                            dedup_key,
                            rule_name,
                            seg.issue_code,
                            clean_subject,
                            seg.impact,
                            "active",
                            first_seen,
                            now_utc,
                        )
                else:
                    observed_keys: set[str] = set()
                    for obs in result.active:
                        observed_keys.add(issue_dedup_key(obs.issue_code, obs.subject))
                        upsert_active(
                            rule_name,
                            obs.issue_code,
                            obs.subject,
                            obs.impact,
                            obs.observed_at,
                            obs.stale_price_count,
                        )
                    for row in connection.execute(
                        "SELECT event_id, dedup_key, first_seen_at, last_confirmed_at "
                        "FROM diagnostic_issues WHERE rule_name = ? AND status = 'active'",
                        (rule_name,),
                    ).fetchall():
                        if row["dedup_key"] not in observed_keys:
                            resolve_active(row, now_utc)

                for event in result.point_in_time:
                    event_seq = record_point(rule_name, event)
                    if event_seq is not None and event.issue_code == "diagnostics_monitoring_gap":
                        latest_gap_seq = max(latest_gap_seq, event_seq)

            cutoff_iso = _iso(retention_cutoff)
            pruned_row = connection.execute(
                "SELECT MAX(update_seq) AS max_seq FROM diagnostic_issues "
                "WHERE status IN ('resolved', 'merged') "
                "AND resolved_at IS NOT NULL AND resolved_at < ?",
                (cutoff_iso,),
            ).fetchone()
            if pruned_row is not None and pruned_row["max_seq"] is not None:
                cursor_floor_seq = max(cursor_floor_seq, int(pruned_row["max_seq"]))
                connection.execute(
                    "DELETE FROM diagnostic_issues "
                    "WHERE status IN ('resolved', 'merged') "
                    "AND resolved_at IS NOT NULL AND resolved_at < ?",
                    (cutoff_iso,),
                )
            connection.execute(
                "DELETE FROM service_starts WHERE started_at < ?",
                (_iso(now_utc - timedelta(days=_SERVICE_START_RETENTION_DAYS)),),
            )
            connection.execute(
                "UPDATE diagnostics_meta "
                "SET last_evaluated_at = ?, last_evaluation_status = ?, "
                "backup_configured = ?, cursor_floor_seq = ?, next_seq = ?, last_gap_seq = ? "
                "WHERE id = 1",
                (
                    _iso(now_utc),
                    "degraded" if any_rule_failed else "ok",
                    int(backup_configured),
                    cursor_floor_seq,
                    next_seq,
                    latest_gap_seq,
                ),
            )

        return now_utc

    def read_state(self, *, deadline: float | None = None) -> AdminStateResponse:
        with self._bounded_connection(deadline=deadline) as connection:
            return read_state_on_connection(connection)

    def read_issues(
        self,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> AdminIssuesResponse:
        with self.database.read() as connection:
            return read_issues_on_connection(connection, cursor=cursor, limit=limit)


__all__ = [
    "ADMIN_BEARER_PREFIX",
    "DIAGNOSTICS_DB_FILENAME",
    "EVALUATOR_RULE_NAME",
    "DiagnosticsStore",
    "default_diagnostics_migrations_dir",
    "diagnostics_db_path",
    "ensure_schema_migrated_on_connection",
    "expected_diagnostics_migrations",
    "open_readonly_sqlite",
    "read_issues_on_connection",
    "read_state_on_connection",
    "readonly_snapshot",
    "revoke_admin_credential_direct",
    "verify_credential_on_connection",
]
