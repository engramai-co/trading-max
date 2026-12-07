"""Small SQLite infrastructure layer with explicit migrations and WAL mode."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .paths import backend_package_root


def _has_sql_migrations(directory: Path) -> bool:
    return directory.is_dir() and any(directory.glob("*.sql"))


def _checkout_migrations_dir(checkout_root: Path) -> Path:
    backend_root = backend_package_root(checkout_root)
    if backend_root is None:
        raise FileNotFoundError(f"packaged database migrations are unavailable: {checkout_root}")
    candidate = backend_root / "migrations"
    if (
        candidate.is_symlink()
        or not candidate.resolve().is_relative_to(backend_root)
        or not _has_sql_migrations(candidate)
    ):
        raise FileNotFoundError(f"packaged database migrations are unavailable: {checkout_root}")
    return candidate.resolve()


def _migration_candidates(anchor: Path | None) -> list[Path]:
    start = (Path(__file__) if anchor is None else anchor).resolve()
    package_dir: Path | None = None
    if anchor is None:
        if len(start.parents) > 1:
            package_dir = start.parents[1]
    else:
        search_roots = (start, *start.parents) if start.is_dir() else start.parents
        for candidate in search_roots[:4]:
            if candidate.name == "trading_max":
                package_dir = candidate
                break

    candidates: list[Path] = []
    if package_dir is not None:
        candidates.append(package_dir / "migrations")
        if package_dir.parent.name == "src":
            candidates.append(package_dir.parent.parent / "migrations")
    else:
        base = start if start.is_dir() else start.parent
        candidates.append(base / "migrations")
    return candidates


def default_migrations_dir(
    anchor: Path | None = None,
    *,
    checkout_root: Path | None = None,
) -> Path:
    """Return the directory containing packaged, source, or checkout SQLite migrations."""
    if anchor is not None and checkout_root is not None:
        raise ValueError("specify either anchor or checkout_root, not both")
    if checkout_root is not None:
        return _checkout_migrations_dir(checkout_root)
    for candidate in _migration_candidates(anchor):
        if _has_sql_migrations(candidate):
            return candidate
    raise FileNotFoundError("packaged database migrations are unavailable")


class SqliteDatabase:
    """One process-local SQLite connection configured for durable state."""

    def __init__(self, path: Path, migrations_dir: Path | None = None) -> None:
        self.path = path.expanduser().resolve()
        self.migrations_dir = (
            migrations_dir.expanduser().resolve()
            if migrations_dir is not None
            else default_migrations_dir()
        )
        if not _has_sql_migrations(self.migrations_dir):
            raise FileNotFoundError(f"database migrations are unavailable: {self.migrations_dir}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.connection = sqlite3.connect(
            self.path,
            check_same_thread=False,
            isolation_level=None,
        )
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout=5000")
        for attempt in range(8):
            try:
                self.connection.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 7:
                    raise
                time.sleep(min(0.05 * (2**attempt), 1.0))
        self.connection.execute("PRAGMA synchronous=NORMAL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    @contextmanager
    def _synchronous_full(self, durable: bool) -> Iterator[None]:
        if not durable:
            yield
            return
        previous = int(self.connection.execute("PRAGMA synchronous").fetchone()[0])
        self.connection.execute("PRAGMA synchronous=FULL")
        try:
            yield
        finally:
            self.connection.execute(f"PRAGMA synchronous={previous}")

    @contextmanager
    def _begin(self, statement: str, stop: threading.Event | None, durable: bool) -> Iterator[None]:
        if stop is None:
            with self._lock, self._synchronous_full(durable):
                self.connection.execute(statement)
                yield
            return

        deadline = None
        while not stop.is_set():
            if not self._lock.acquire(timeout=0.05):
                continue
            try:
                busy_timeout = self.connection.execute("PRAGMA busy_timeout").fetchone()[0]
                if deadline is None:
                    deadline = time.monotonic() + busy_timeout / 1000
                with self._synchronous_full(durable):
                    try:
                        self._begin_without_wait(statement, busy_timeout)
                    except sqlite3.OperationalError as exc:
                        remaining = deadline - time.monotonic()
                        if (exc.sqlite_errorcode & 0xFF) != sqlite3.SQLITE_BUSY or remaining <= 0:
                            raise
                    else:
                        yield
                        return
            finally:
                self._lock.release()
            stop.wait(min(0.05, remaining))
        raise InterruptedError("database transaction cancelled")

    def _begin_without_wait(self, statement: str, busy_timeout: int) -> None:
        self.connection.execute("PRAGMA busy_timeout=0")
        try:
            self.connection.execute(statement)
        finally:
            self.connection.execute(f"PRAGMA busy_timeout={busy_timeout}")

    @contextmanager
    def transaction(
        self, *, immediate: bool = False, stop: threading.Event | None = None, durable: bool = False
    ) -> Iterator[sqlite3.Connection]:
        with self._begin("BEGIN IMMEDIATE" if immediate else "BEGIN", stop, durable):
            try:
                if stop is not None and stop.is_set():
                    raise InterruptedError("database transaction cancelled")
                yield self.connection
                if stop is not None and stop.is_set():
                    raise InterruptedError("database transaction cancelled")
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    @contextmanager
    def durable_write(self, *, stop: threading.Event | None = None) -> Iterator[sqlite3.Connection]:
        """Sync the WAL at commit before a caller can publish external state."""
        with self.transaction(immediate=True, stop=stop, durable=True) as connection:
            yield connection

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """Serialize reads with writes when a test worker shares a connection."""

        with self._lock:
            yield self.connection

    def _migrate(self) -> None:
        with self._lock:
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            for migration in sorted(self.migrations_dir.glob("*.sql")):
                with self.transaction(immediate=True) as connection:
                    already_applied = connection.execute(
                        "SELECT 1 FROM schema_migrations WHERE version = ?",
                        (migration.name,),
                    ).fetchone()
                    if already_applied is not None:
                        continue
                    statements = (
                        statement.strip()
                        for statement in migration.read_text(encoding="utf-8").split(";")
                    )
                    for statement in statements:
                        if statement:
                            connection.execute(statement)
                    connection.execute(
                        "INSERT OR IGNORE INTO schema_migrations(version, applied_at) "
                        "VALUES (?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))",
                        (migration.name,),
                    )

    def close(self, *, deadline: float | None = None) -> bool:
        acquired = (
            self._lock.acquire()
            if deadline is None
            else self._lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
        )
        if not acquired:
            return False
        try:
            self.connection.close()
        finally:
            self._lock.release()
        return True
