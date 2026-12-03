"""Shared SQLite library version policy, runtime reporter, and build/deploy probe."""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

MINIMUM_SAFE_SQLITE_VERSION: tuple[int, int, int] = (3, 51, 3)
MINIMUM_SAFE_SQLITE_VERSION_TEXT = "3.51.3"

# Upstream SQLite fixed the WAL-reset data-race corruption bug in 3.51.3+ and
# issued official backports in 3.44.6 and 3.50.7
# (https://www.sqlite.org/wal.html#wal_reset_bug).
# Map only verified exact `SELECT sqlite_source_id()` values here to a concise
# provenance label. Anything unlisted below 3.51.3 fails closed.
FIXED_BACKPORT_SOURCE_IDS: dict[str, str] = {
    "2026-03-05 01:38:19 863c171b76cd36e0c71662d4a50d84da531cc7fbead893d02459577febdf6396": (
        "SQLite 3.44.6 official WAL-reset backport (https://sqlite.org/src/info/863c171b76cd36e0)"
    ),
    "2026-03-05 01:44:06 c7facf7ac58d2cdac619a2da838c5fd5c5270f52b3458c7881b5a4fca1ca4791": (
        "SQLite 3.50.7 official WAL-reset backport (https://sqlite.org/src/info/c7facf7ac58d2cda)"
    ),
}

SQLITE_PROBE_SNIPPET = "\n".join(
    (
        "import json",
        "import sqlite3",
        "from contextlib import closing",
        "with closing(sqlite3.connect(':memory:')) as con:",
        "    row = con.execute('select sqlite_source_id()').fetchone()",
        "print(json.dumps({'version': sqlite3.sqlite_version, 'source_id': row[0] if row else ''}))",
    )
)

SqliteStatus = Literal["ok", "backport", "affected", "unparsable"]
SqliteReason = Literal[
    "minimum_version_met",
    "official_backport",
    "affected_version",
    "unparsable_version",
]

_MAX_VERSION_CHARS = 64
_VERSION_PATTERN = re.compile(r"^\d{1,12}\.\d{1,12}\.\d{1,12}(?:\.\d{1,12})?$")


class SqliteGateError(RuntimeError):
    """Build or deployment target interpreter links an affected or unreadable SQLite."""


class SqliteProbeError(SqliteGateError):
    """Target Python interpreter probe did not return parsable SQLite metadata."""


def _single_line(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def parse_sqlite_version(version: object) -> tuple[int, int, int, int] | None:
    """Parse X.Y.Z[.W] into a 4-tuple, returning None for unparsable strings."""
    if not isinstance(version, str):
        return None
    cleaned = version.strip()
    if len(cleaned) > _MAX_VERSION_CHARS or not _VERSION_PATTERN.fullmatch(cleaned):
        return None
    try:
        parts = [int(part) for part in cleaned.split(".")]
    except ValueError:
        return None
    if len(parts) == 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2], parts[3])


@dataclass(frozen=True, slots=True)
class SqliteRuntimeInfo:
    """Evaluated SQLite runtime identity for reporting and build/deploy gates."""

    version: str
    source_id: str
    status: SqliteStatus
    allowed: bool
    reason: SqliteReason

    def to_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "source_id": self.source_id,
            "status": self.status,
            "allowed": self.allowed,
            "reason": self.reason,
        }

    def format_gate_error(self) -> str:
        """Format a clear single-line failure message for build/deploy gates."""
        source_display = self.source_id or "missing source ID"
        if self.status == "unparsable":
            return (
                f"SQLite version {self.version!r} ({source_display}) is unparsable; "
                f"{MINIMUM_SAFE_SQLITE_VERSION_TEXT} or a documented fixed backport is required"
            )
        return (
            f"SQLite {self.version} ({source_display}) is unsupported; "
            f"{MINIMUM_SAFE_SQLITE_VERSION_TEXT} or a documented fixed backport is required"
        )


def evaluate_sqlite_version(
    version: object,
    source_id: object,
    *,
    backport_source_ids: Mapping[str, str] | None = None,
) -> SqliteRuntimeInfo:
    """Apply the single SQLite version policy to linked version and source ID."""
    version_text = _single_line(version)
    source_text = _single_line(source_id)
    parsed = parse_sqlite_version(version_text)
    if parsed is None or not source_text:
        bounded_version = (
            version_text if version_text and len(version_text) <= _MAX_VERSION_CHARS else "unknown"
        )
        return SqliteRuntimeInfo(
            version=bounded_version,
            source_id=source_text,
            status="unparsable",
            allowed=False,
            reason="unparsable_version",
        )
    if parsed >= (*MINIMUM_SAFE_SQLITE_VERSION, 0):
        return SqliteRuntimeInfo(
            version=version_text,
            source_id=source_text,
            status="ok",
            allowed=True,
            reason="minimum_version_met",
        )
    allowlist = FIXED_BACKPORT_SOURCE_IDS if backport_source_ids is None else backport_source_ids
    if source_text in allowlist:
        return SqliteRuntimeInfo(
            version=version_text,
            source_id=source_text,
            status="backport",
            allowed=True,
            reason="official_backport",
        )
    return SqliteRuntimeInfo(
        version=version_text,
        source_id=source_text,
        status="affected",
        allowed=False,
        reason="affected_version",
    )


def read_linked_sqlite_identity() -> tuple[str, str]:
    """Return (sqlite_version, sqlite_source_id) from Python's linked sqlite3."""
    with closing(sqlite3.connect(":memory:")) as connection:
        row = connection.execute("SELECT sqlite_source_id()").fetchone()
    source_id = str(row[0]) if row and row[0] is not None else ""
    return sqlite3.sqlite_version, source_id


def get_sqlite_runtime_info(
    *,
    backport_source_ids: Mapping[str, str] | None = None,
) -> SqliteRuntimeInfo:
    """Report the current interpreter's SQLite status without raising at runtime."""
    try:
        version, source_id = read_linked_sqlite_identity()
    except (sqlite3.Error, TypeError, ValueError, RuntimeError):
        return SqliteRuntimeInfo(
            version="unknown",
            source_id="",
            status="unparsable",
            allowed=False,
            reason="unparsable_version",
        )
    return evaluate_sqlite_version(
        version,
        source_id,
        backport_source_ids=backport_source_ids,
    )


def parse_probe_output(stdout: str) -> tuple[str, str]:
    """Parse JSON emitted by SQLITE_PROBE_SNIPPET or fail closed."""
    text = stdout.strip()
    if not text:
        raise SqliteProbeError("SQLite probe returned empty output")
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise SqliteProbeError("SQLite probe returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise SqliteProbeError("SQLite probe returned an unexpected payload")
    version = payload.get("version")
    source_id = payload.get("source_id")
    if not isinstance(version, str) or not isinstance(source_id, str):
        raise SqliteProbeError("SQLite probe response is missing version or source_id")
    return version, source_id


def _format_called_process_detail(returncode: int, stderr: object) -> str:
    cleaned = _single_line(stderr)
    if cleaned and SQLITE_PROBE_SNIPPET not in cleaned and "sqlite_source_id" not in cleaned:
        return f"exit status {returncode}: {cleaned}"
    return f"exit status {returncode}"


def _probe_failure_detail(exc: BaseException) -> str:
    """Format subprocess failure reasons without echoing the probe source."""
    if isinstance(exc, subprocess.CalledProcessError):
        return _format_called_process_detail(exc.returncode, getattr(exc, "stderr", None))
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"timed out after {exc.timeout}s"
    if isinstance(exc, OSError):
        return _single_line(exc.strerror or str(exc)) or type(exc).__name__
    return type(exc).__name__


def probe_python_sqlite(
    python_executable: Path | str,
    *,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
) -> tuple[str, str]:
    """Probe a target Python interpreter for its linked SQLite version and source ID."""
    command = [str(python_executable), "-I", "-c", SQLITE_PROBE_SNIPPET]
    try:
        if runner is not None:
            result = runner(*command, capture=True)
            returncode = getattr(result, "returncode", 0)
            if returncode:
                detail = _format_called_process_detail(returncode, getattr(result, "stderr", None))
                raise SqliteProbeError(
                    f"SQLite version probe failed for {python_executable}: {detail}"
                )
            stdout = getattr(result, "stdout", "")
        else:
            completed = subprocess.run(  # noqa: S603 - explicit interpreter path without shell
                command,
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
                env=dict(env) if env is not None else None,
            )
            stdout = completed.stdout
    except (OSError, subprocess.SubprocessError) as exc:
        detail = _probe_failure_detail(exc)
        raise SqliteProbeError(
            f"SQLite version probe failed for {python_executable}: {detail}"
        ) from exc
    return parse_probe_output(stdout)


def check_python_sqlite(
    python_executable: Path | str,
    *,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
    backport_source_ids: Mapping[str, str] | None = None,
) -> SqliteRuntimeInfo:
    """Validate a target interpreter against the SQLite policy and fail closed."""
    version, source_id = probe_python_sqlite(python_executable, env=env, runner=runner)
    info = evaluate_sqlite_version(
        version,
        source_id,
        backport_source_ids=backport_source_ids,
    )
    if not info.allowed:
        raise SqliteGateError(info.format_gate_error())
    return info
