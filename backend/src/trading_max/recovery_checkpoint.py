"""Short, independent physical checkpoints; expensive archival runs separately.

The caller holds the recovery repository lock, also used by managed pack
retirement. Publishers may append immutable objects concurrently. Pin latest
and SQLite locators before inventory; never copy a live WAL database as a file.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
import uuid
from contextlib import closing, contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from .backup import DATABASE_NAME, EXCLUDED_COMPONENTS, _included_files
from .backup_repository import (
    _DIGEST,
    _persistent_stamp,
    _safe_relative,
    atomic_json,
    exclusive_lock,
)
from .infrastructure import SnapshotStore
from .infrastructure.durable_files import atomic_bytes, sync_directory

FORMAT = "trading-max-checkpoint-v1"
SQLITE = b"SQLite format 3\x00"
_DATABASE_PATHS = frozenset({DATABASE_NAME, "artifacts/object-packs/index.sqlite3"})
_DATABASE_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3"})
_BROKER_PROFILE_TOKEN = re.compile(r"[a-z0-9][a-z0-9_-]*")
_NOFOLLOW_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_BINARY", 0)
)


class CheckpointSourceError(RuntimeError):
    """The live source must be retried independently of previously captured points."""


@contextmanager
def _read_live_state():
    try:
        yield
    except (InterruptedError, TimeoutError):
        raise
    except OSError as exc:
        raise CheckpointSourceError(str(exc)) from exc


def copy_independent(source: Path, target: Path) -> None:
    """APFS clone when available, portable copy otherwise; never hard-link live data."""
    if source.is_symlink() or not source.is_file() or target.exists() or target.is_symlink():
        raise ValueError("copy requires a regular source and absent destination")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if sys.platform == "darwin":
        library = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        clone = library.clonefile
        clone.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
        clone.restype = ctypes.c_int
        if clone(os.fsencode(source), os.fsencode(target), 0) == 0:
            if (source.stat().st_dev, source.stat().st_ino) == (
                target.stat().st_dev,
                target.stat().st_ino,
            ):
                raise ValueError("recovery copies must not hard-link live state")
            return
        error = ctypes.get_errno()
        if error not in {errno.EXDEV, errno.ENOTSUP, errno.EINVAL}:
            raise OSError(error, "independent file clone failed")
    shutil.copyfile(source, target)
    target.chmod(0o600)


def _sqlite_content_error(exc: sqlite3.Error) -> bool:
    return (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in {
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_NOTADB,
    }


def _source_database_is_corrupt(reader: sqlite3.Connection) -> bool:
    # Only inspect the live reader on the exceptional path. Backup and
    # destination verification can also report errors from the repository.
    try:
        return reader.execute("PRAGMA quick_check").fetchall() != [("ok",)]
    except sqlite3.Error as exc:
        return _sqlite_content_error(exc)


def copy_database(source: Path, target: Path, progress=None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _read_live_state():
        if source.is_symlink():
            raise ValueError("invalid checkpoint database")
        if not source.is_file():
            raise CheckpointSourceError("live checkpoint database disappeared")
        try:
            reader = sqlite3.connect(source.as_uri() + "?mode=rw", uri=True)
        except sqlite3.Error as exc:
            raise CheckpointSourceError("live checkpoint database unavailable") from exc
    with closing(reader), closing(sqlite3.connect(target)) as writer:
        try:
            reader.execute("PRAGMA query_only=ON")
        except sqlite3.DatabaseError as exc:
            if not _sqlite_content_error(exc):
                raise
            raise CheckpointSourceError(f"live checkpoint database is corrupt: {exc}") from exc

        callback_error = None

        def report(*_):
            nonlocal callback_error
            try:
                progress({"phase": "checkpoint-database"})
            except sqlite3.DatabaseError as exc:
                callback_error = exc
                raise

        try:
            reader.backup(writer, pages=512, progress=report if progress else None)
            # A self-contained image must not need source WAL sidecars on recovery.
            writer.execute("PRAGMA journal_mode=DELETE")
            if writer.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                if _source_database_is_corrupt(reader):
                    raise CheckpointSourceError("live checkpoint database is corrupt")
                raise ValueError("checkpoint database integrity failed")
            if writer.execute("PRAGMA foreign_key_check").fetchall():
                raise ValueError("checkpoint database foreign key check failed")
        except sqlite3.DatabaseError as exc:
            if (
                exc is callback_error
                or not _sqlite_content_error(exc)
                or not _source_database_is_corrupt(reader)
            ):
                raise
            raise CheckpointSourceError(f"live checkpoint database is corrupt: {exc}") from exc
    target.chmod(0o600)


def check_snapshot(root: Path) -> str | None:
    store = SnapshotStore(root)
    try:
        snapshot = store.latest()
        return snapshot.manifest.run_id if snapshot else None
    finally:
        store.artifacts.packs.close()


def checkpoint(repository, state: Path, *, label="manual", wait_seconds=0) -> dict:
    """Capture online without waiting for historical logical-envelope expansion."""
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            with exclusive_lock(repository.lock):
                return _capture(repository, state, label=label)
        except RuntimeError as exc:
            if "holds the lock" not in str(exc) or time.monotonic() >= deadline:
                raise
            repository._progress("waiting-for-backup-yield")
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))


def _is_database_path(name: str, source: Path) -> bool:
    return name in _DATABASE_PATHS or source.suffix in _DATABASE_SUFFIXES


def _is_transient_marker(name: str) -> bool:
    """Only rebuildable pending-export markers may disappear between listing and copy.

    ManagedAccountStore.save_pending writes trading212/<profile>/pending_export.json
    and clear_pending/register_export unlink it when an export finishes. If absent
    on restore, matching_pending() returns None and BrokerSync._download_window()
    reuses a cached closed CSV or requests a fresh export without touching ledgers.
    """
    parts = PurePosixPath(name).parts
    return (
        len(parts) == 3
        and parts[0] == "trading212"
        and _BROKER_PROFILE_TOKEN.fullmatch(parts[1]) is not None
        and parts[2] == "pending_export.json"
    )


def _is_broker_export_pointer(name: str) -> bool:
    parts = PurePosixPath(name).parts
    return (
        len(parts) == 3
        and parts[0] == "trading212"
        and parts[1] not in EXCLUDED_COMPONENTS
        and parts[2] == "latest_export.json"
    )


def _ensure_no_symlink_ancestors(state: Path, source: Path, *, name: str | None = None) -> None:
    """Reject any symlink (including dangling) along source's ancestors below state."""
    if name is None:
        name = source.relative_to(state).as_posix()
    state_str = os.fspath(state)
    sep = os.sep
    if not state_str.endswith(sep):
        state_str += sep
    index = name.find("/")
    while index != -1:
        prefix = name[:index]
        ancestor = state_str + (prefix.replace("/", sep) if sep != "/" else prefix)
        try:
            info = os.lstat(ancestor)
        except (FileNotFoundError, NotADirectoryError):
            return
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"state root contains unsupported symlink: {ancestor}")
        index = name.find("/", index + 1)


def _source_intact(
    state: Path,
    source: Path,
    expected_stamp: list[int],
    *,
    name: str | None = None,
) -> bool:
    """Return True iff source and its ancestors remain unchanged regular paths."""
    _ensure_no_symlink_ancestors(state, source, name=name)
    try:
        info = os.lstat(source)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"state root contains unsupported symlink: {source}")
    if not stat.S_ISREG(info.st_mode):
        return False
    return [info.st_dev, *_persistent_stamp(info)] == expected_stamp


def _source_vanished(source: Path) -> bool:
    """Return True when source no longer exists at all (never for symlinks)."""
    try:
        os.lstat(source)
    except FileNotFoundError:
        return True
    return False


def _is_target_error(exc: OSError, tree: Path) -> bool:
    for candidate in (exc.filename, exc.filename2):
        if isinstance(candidate, (str, bytes, os.PathLike)):
            try:
                if Path(os.fsdecode(candidate)).is_relative_to(tree):
                    return True
            except (ValueError, OSError):
                pass
    return False


def _cleanup_skipped_target(target: Path, tree: Path) -> None:
    """Remove any partial target and empty parent directories created for a skipped file."""
    if target.is_symlink():
        return
    target.unlink(missing_ok=True)
    parent = target.parent
    while parent != tree and parent.is_relative_to(tree):
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def _handle_missing_source(
    state: Path,
    name: str,
    source: Path,
    reason: str,
    exc: BaseException,
    *,
    changed_message: str | None = None,
) -> tuple[None, str]:
    _ensure_no_symlink_ancestors(state, source, name=name)
    try:
        vanished = _source_vanished(source)
    except OSError as check_exc:
        raise CheckpointSourceError(changed_message or str(exc)) from check_exc
    if vanished:
        if _is_database_path(name, source):
            raise CheckpointSourceError("live checkpoint database disappeared") from exc
        if not _is_transient_marker(name):
            raise CheckpointSourceError(
                f"live source disappeared during checkpoint: {name}"
            ) from exc
        return None, reason
    if source.is_symlink():
        raise ValueError(f"state root contains unsupported symlink: {source}") from exc
    raise CheckpointSourceError(changed_message or str(exc)) from exc


def _open_live_regular(state: Path, source: Path, *, name: str) -> tuple[int, os.stat_result]:
    """Open a regular live source file with O_NOFOLLOW after verifying its ancestors."""
    _ensure_no_symlink_ancestors(state, source, name=name)
    try:
        fd = os.open(source, _NOFOLLOW_OPEN_FLAGS)
    except (InterruptedError, TimeoutError, FileNotFoundError):
        raise
    except NotADirectoryError as exc:
        _ensure_no_symlink_ancestors(state, source, name=name)
        raise CheckpointSourceError(str(exc)) from exc
    except OSError as exc:
        _ensure_no_symlink_ancestors(state, source, name=name)
        if source.is_symlink():
            raise ValueError(f"state root contains unsupported symlink: {source}") from exc
        raise CheckpointSourceError(str(exc)) from exc
    try:
        opened = os.fstat(fd)
    except OSError as exc:
        os.close(fd)
        _ensure_no_symlink_ancestors(state, source, name=name)
        raise CheckpointSourceError(str(exc)) from exc
    if not stat.S_ISREG(opened.st_mode):
        os.close(fd)
        raise ValueError(f"state root contains unsupported non-regular file: {source}")
    return fd, opened


def _read_fd_bytes(fd: int, *, limit: int | None = None) -> bytes:
    chunks: list[bytes] = []
    remaining = limit
    while True:
        chunk_size = 1024 * 1024 if remaining is None else min(1024 * 1024, remaining)
        if chunk_size <= 0:
            break
        chunk = os.read(fd, chunk_size)
        if not chunk:
            break
        chunks.append(chunk)
        if remaining is not None:
            remaining -= len(chunk)
    return b"".join(chunks)


def _capture_file(
    state: Path,
    source: Path,
    target: Path,
    name: str,
    tree: Path,
    progress,
) -> tuple[dict | None, str | None]:
    """Copy one live file into the checkpoint tree, or return a skip reason for transient markers."""
    try:
        fd, opened = _open_live_regular(state, source, name=name)
    except FileNotFoundError as exc:
        return _handle_missing_source(state, name, source, "source disappeared before copy", exc)

    try:
        before = [opened.st_dev, *_persistent_stamp(opened)]
        with _read_live_state():
            database = _read_fd_bytes(fd, limit=len(SQLITE)) == SQLITE
    finally:
        os.close(fd)

    if database:
        _ensure_no_symlink_ancestors(state, source, name=name)
        try:
            copy_database(source, target, progress)
        except (CheckpointSourceError, ValueError):
            _ensure_no_symlink_ancestors(state, source, name=name)
            raise
        return {"sourceStamp": None, "sqlite": True}, None

    try:
        copy_independent(source, target)
    except (InterruptedError, TimeoutError):
        with suppress(OSError):
            _cleanup_skipped_target(target, tree)
        raise
    except ValueError as exc:
        if (
            str(exc) == "copy requires a regular source and absent destination"
            and not target.exists()
            and not target.is_symlink()
        ):
            _ensure_no_symlink_ancestors(state, source, name=name)
            if source.is_symlink():
                raise ValueError(f"state root contains unsupported symlink: {source}") from exc
            if _source_vanished(source) or source.is_file():
                return _handle_missing_source(
                    state,
                    name,
                    source,
                    "source disappeared during copy",
                    exc,
                    changed_message="source changed during checkpoint; retry preserved state",
                )
        raise
    except OSError as exc:
        with suppress(OSError):
            _cleanup_skipped_target(target, tree)
        # Destination write failures (ENOSPC, EDQUOT, EROFS, etc.) always propagate as
        # the original exception; only source-missing errnos may trigger missing/skip logic.
        if exc.errno not in {errno.ENOENT, errno.ENOTDIR} or _is_target_error(exc, tree):
            raise
        if _source_intact(state, source, before, name=name):
            raise
        return _handle_missing_source(
            state,
            name,
            source,
            "source disappeared during copy",
            exc,
            changed_message="source changed during checkpoint; retry preserved state",
        )

    try:
        after_info = os.lstat(source)
    except (InterruptedError, TimeoutError):
        _cleanup_skipped_target(target, tree)
        raise
    except FileNotFoundError as exc:
        _cleanup_skipped_target(target, tree)
        return _handle_missing_source(
            state,
            name,
            source,
            "source disappeared during copy",
            exc,
            changed_message="source changed during checkpoint; retry preserved state",
        )
    except NotADirectoryError as exc:
        _cleanup_skipped_target(target, tree)
        _ensure_no_symlink_ancestors(state, source, name=name)
        raise CheckpointSourceError(str(exc)) from exc
    except OSError as exc:
        _cleanup_skipped_target(target, tree)
        _ensure_no_symlink_ancestors(state, source, name=name)
        raise CheckpointSourceError(str(exc)) from exc

    if stat.S_ISLNK(after_info.st_mode):
        _cleanup_skipped_target(target, tree)
        raise ValueError(f"state root contains unsupported symlink: {source}")
    if not stat.S_ISREG(after_info.st_mode):
        _cleanup_skipped_target(target, tree)
        _ensure_no_symlink_ancestors(state, source, name=name)
        raise CheckpointSourceError("source changed during checkpoint; retry preserved state")
    after = [after_info.st_dev, *_persistent_stamp(after_info)]
    if before != after:
        _cleanup_skipped_target(target, tree)
        _ensure_no_symlink_ancestors(state, source, name=name)
        raise CheckpointSourceError("source changed during checkpoint; retry preserved state")
    return {"sourceStamp": before, "sqlite": False}, None


def _stage_broker_export_pointers(state: Path, tree: Path, files: dict[str, dict]) -> None:
    """Read and stage every managed broker export pointer before inventory enumeration.

    ManagedAccountStore.register_export writes the CSV before atomically replacing
    trading212/<profile>/latest_export.json, so every CSV a staged pointer references
    already exists when _included_files enumerates inventory. A staged pointer newer
    than trading_max.db matches the normal register-then-ingest pipeline order
    (BrokerSync registers latest_export.json before later DB/snapshot stages ingest it).
    """
    t212_root = state / "trading212"
    try:
        root_info = t212_root.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return
    except OSError as exc:
        raise CheckpointSourceError(str(exc)) from exc
    if stat.S_ISLNK(root_info.st_mode):
        raise ValueError(f"state root contains unsupported symlink: {t212_root}")
    if not stat.S_ISDIR(root_info.st_mode):
        return

    with _read_live_state(), os.scandir(t212_root) as entries:
        account_entries = sorted(entries, key=lambda entry: entry.name)

    for entry in account_entries:
        profile = entry.name
        entry_path = t212_root / profile
        with _read_live_state():
            is_link = entry.is_symlink()
            is_dir = False if is_link else entry.is_dir(follow_symlinks=False)
        if is_link:
            raise ValueError(f"state root contains unsupported symlink: {entry_path}")
        if not is_dir or profile in EXCLUDED_COMPONENTS:
            continue

        pointer = entry_path / "latest_export.json"
        name = f"trading212/{profile}/latest_export.json"
        try:
            fd, _ = _open_live_regular(state, pointer, name=name)
        except FileNotFoundError:
            _ensure_no_symlink_ancestors(state, pointer, name=name)
            continue
        try:
            with _read_live_state():
                pointer_bytes = _read_fd_bytes(fd)
        finally:
            os.close(fd)

        _safe_relative(name)
        atomic_bytes(tree / name, pointer_bytes)
        files[name] = {"sourceStamp": None, "sqlite": False}


def _staged_broker_profiles(files: dict[str, dict]) -> list[str]:
    profiles: list[str] = []
    for name in sorted(files):
        if not (name.startswith("trading212/") and name.endswith("/latest_export.json")):
            continue
        parts = PurePosixPath(name).parts
        if len(parts) == 3 and parts[0] == "trading212" and parts[2] == "latest_export.json":
            profiles.append(parts[1])
    return profiles


def _verify_broker_export(tree: Path, files: dict[str, dict], profile: str, progress=None) -> None:
    manifest_name = f"trading212/{profile}/latest_export.json"
    manifest_path = tree / manifest_name
    if manifest_name not in files:
        raise CheckpointSourceError(f"staged broker export pointer is missing: {manifest_name}")
    try:
        manifest_info = manifest_path.lstat()
    except FileNotFoundError as exc:
        raise CheckpointSourceError(
            f"staged broker export pointer is missing: {manifest_name}"
        ) from exc
    if stat.S_ISLNK(manifest_info.st_mode) or not stat.S_ISREG(manifest_info.st_mode):
        raise CheckpointSourceError(f"staged broker export pointer is missing: {manifest_name}")
    try:
        payload = json.loads(manifest_path.read_bytes().decode("utf-8"))
    except FileNotFoundError as exc:
        raise CheckpointSourceError(
            f"staged broker export pointer is missing: {manifest_name}"
        ) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CheckpointSourceError(
            f"staged broker export pointer is unreadable: {manifest_name}"
        ) from exc
    if not isinstance(payload, dict) or payload.get("profile") != profile:
        raise CheckpointSourceError(
            f"staged broker export pointer profile mismatch: {manifest_name}"
        )
    csv_meta = payload.get("csv")
    if not isinstance(csv_meta, dict):
        raise CheckpointSourceError(
            f"staged broker export pointer is missing csv metadata: {manifest_name}"
        )
    relative_csv = csv_meta.get("path")
    if not isinstance(relative_csv, str) or not relative_csv:
        raise CheckpointSourceError(
            f"staged broker export pointer is missing csv path: {manifest_name}"
        )
    csv_rel = PurePosixPath(relative_csv)
    if (
        csv_rel.is_absolute()
        or ".." in csv_rel.parts
        or "\\" in relative_csv
        or ":" in relative_csv
        or csv_rel.as_posix() != relative_csv
        or relative_csv == "."
    ):
        raise CheckpointSourceError(
            f"staged broker export pointer has invalid csv path: {manifest_name}"
        )
    staged_csv_name = f"trading212/{relative_csv}"
    try:
        _safe_relative(staged_csv_name)
    except ValueError as exc:
        raise CheckpointSourceError(
            f"staged broker export pointer has unsafe csv path: {manifest_name}"
        ) from exc
    if staged_csv_name not in files:
        raise CheckpointSourceError(
            f"staged broker export CSV is missing from checkpoint: {staged_csv_name}"
        )
    csv_path = tree / staged_csv_name
    try:
        info = csv_path.lstat()
    except FileNotFoundError as exc:
        raise CheckpointSourceError(
            f"staged broker export CSV is missing from staging tree: {staged_csv_name}"
        ) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise CheckpointSourceError(
            f"staged broker export CSV is not a regular file: {staged_csv_name}"
        )
    expected_size = csv_meta.get("size_bytes")
    expected_sha256 = csv_meta.get("sha256")
    if (
        type(expected_size) is not int
        or expected_size < 0
        or not isinstance(expected_sha256, str)
        or _DIGEST.fullmatch(expected_sha256) is None
    ):
        raise CheckpointSourceError(
            f"staged broker export pointer lacks valid length or sha256: {manifest_name}"
        )
    if info.st_size != expected_size:
        raise CheckpointSourceError(f"staged broker export CSV size mismatch: {staged_csv_name}")
    actual_digest = hashlib.sha256()
    try:
        with csv_path.open("rb") as stream:
            chunks = 0
            while chunk := stream.read(1024 * 1024):
                actual_digest.update(chunk)
                chunks += 1
                if progress and chunks % 16 == 0:
                    progress({"phase": "checkpoint-verify-broker-exports", "profile": profile})
    except FileNotFoundError as exc:
        raise CheckpointSourceError(
            f"staged broker export CSV is missing from staging tree: {staged_csv_name}"
        ) from exc
    if actual_digest.hexdigest() != expected_sha256:
        raise CheckpointSourceError(f"staged broker export CSV sha256 mismatch: {staged_csv_name}")


def _verify_broker_exports(tree: Path, files: dict[str, dict], progress=None) -> None:
    """Verify every staged broker export pointer matches a staged CSV after the last write."""
    for profile in _staged_broker_profiles(files):
        if progress:
            progress({"phase": "checkpoint-verify-broker-exports", "profile": profile})
        _verify_broker_export(tree, files, profile, progress)


def _capture(repository, state: Path, *, label: str) -> dict:
    with _read_live_state():
        state = state.expanduser().resolve(strict=True)
        if not (state / DATABASE_NAME).is_file():
            raise FileNotFoundError("checkpoint requires an initialized state database")
    if repository.root == state or repository.root.is_relative_to(state):
        raise ValueError("checkpoint must be outside live state")
    parent = repository.root / "checkpoints"
    if parent.is_symlink():
        raise ValueError("checkpoint directory must not be a symlink")
    parent.mkdir(mode=0o700, exist_ok=True)
    # A killed process cannot run TemporaryDirectory cleanup. Only discard our
    # explicitly marked, unpublished staging trees while holding the writer lock.
    for abandoned in parent.glob(".capture-*"):
        marker = abandoned / "capture.json"
        if abandoned.is_symlink() or marker.is_symlink():
            raise ValueError("checkpoint staging must not follow symlinks")
        if marker.is_file() and json.loads(marker.read_bytes()) == {
            "format": FORMAT,
            "phase": "capturing",
        }:
            shutil.rmtree(abandoned)
    instant = datetime.now(UTC)
    backup_id = instant.strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:12]
    started = time.monotonic()
    files = {}
    with tempfile.TemporaryDirectory(prefix=".capture-", dir=parent) as temporary:
        stage = Path(temporary)
        atomic_json(stage / "capture.json", {"format": FORMAT, "phase": "capturing"})
        tree = stage / "state"
        tree.mkdir(mode=0o700)
        pointer = state / "latest.json"
        with _read_live_state():
            if pointer.is_symlink():
                raise ValueError("latest pointer must not be a symlink")
            pointer_bytes = pointer.read_bytes() if pointer.is_file() else None
        if pointer_bytes is not None:
            atomic_bytes(tree / "latest.json", pointer_bytes)
            files["latest.json"] = {"sourceStamp": None, "sqlite": False}
        # The index must precede inventory: all packs already referenced by the
        # saved locator will then be present, even during append-only publication.
        for name in (DATABASE_NAME, "artifacts/object-packs/index.sqlite3"):
            source = state / name
            _ensure_no_symlink_ancestors(state, source, name=name)
            if source.is_symlink():
                raise ValueError(f"state root contains unsupported symlink: {source}")
            with _read_live_state():
                present = source.is_file()
            if present:
                try:
                    copy_database(source, tree / name, repository.progress)
                except (CheckpointSourceError, ValueError):
                    _ensure_no_symlink_ancestors(state, source, name=name)
                    raise
                files[name] = {"sourceStamp": None, "sqlite": True}
            else:
                _ensure_no_symlink_ancestors(state, source, name=name)
                if source.is_symlink():
                    raise ValueError(f"state root contains unsupported symlink: {source}")
                if name == DATABASE_NAME:
                    raise CheckpointSourceError("live checkpoint database disappeared")
        _stage_broker_export_pointers(state, tree, files)
        with _read_live_state():
            sources = list(_included_files(state))
        state_prefix = os.fspath(state) + os.sep
        tree_prefix = os.fspath(tree) + os.sep
        sep = os.sep
        skipped_files: dict[str, dict[str, str]] = {}
        for number, source in enumerate(sources, 1):
            source_str = os.fspath(source)
            if source_str.startswith(state_prefix):
                name = source_str[len(state_prefix) :]
                if sep != "/":
                    name = name.replace(sep, "/")
            else:
                name = source.relative_to(state).as_posix()
            if (
                name in files
                or (name.startswith("trading212/") and _is_broker_export_pointer(name))
                or name.startswith("research-cache/disclosures/")
            ):
                continue
            _safe_relative(name)
            target = Path(tree_prefix + (name.replace("/", sep) if sep != "/" else name))
            entry, skip_reason = _capture_file(
                state, source, target, name, tree, repository.progress
            )
            if skip_reason is not None:
                skipped_files[name] = {"reason": skip_reason}
            elif entry is not None:
                files[name] = entry
            if number % 128 == 0:
                repository._progress("checkpoint-copy", files=number, totalFiles=len(sources))
        _verify_broker_exports(tree, files, repository.progress)
        # Validate the pinned view and every locator target, not the moving live
        # pointer. Comprehensive archival verification is explicitly still pending.
        index = tree / "artifacts/object-packs/index.sqlite3"
        if index.exists():
            with closing(sqlite3.connect(index.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                for (digest,) in db.execute("SELECT digest FROM packs"):
                    if f"artifacts/object-packs/blocks/{digest}.pack" not in files:
                        raise ValueError("checkpoint locator references a missing pack")
        run_id = check_snapshot(tree)
        for name, entry in files.items():
            target_path = tree_prefix + (name.replace("/", sep) if sep != "/" else name)
            info = os.lstat(target_path)
            entry.update(
                size=info.st_size,
                mode=info.st_mode & 0o700,
                checkpointStamp=[info.st_dev, *_persistent_stamp(info)],
            )
        # Flush the cloned/copy tree before publishing the durable queue item.
        if hasattr(os, "sync"):
            os.sync()
        metadata = {
            "format": FORMAT,
            "id": backup_id,
            "createdAt": instant.isoformat(),
            "sourceState": str(state),
            "label": label,
            "snapshotRunId": run_id,
            "files": files,
            "skippedFiles": skipped_files,
            "checkpointSeconds": round(time.monotonic() - started, 3),
            "verification": "sqlite-and-current-snapshot; archive-verification-pending",
        }
        atomic_json(stage / "checkpoint.json", metadata)
        final = parent / backup_id
        stage.rename(final)
        sync_directory(parent)
    result = {
        "id": backup_id,
        "manifest": str(repository.manifest_path(backup_id)),
        "checkpoint": str(final / "checkpoint.json"),
        "snapshotRunId": run_id,
        "files": len(files),
        "skippedFiles": len(skipped_files),
        "physicalBytes": sum(e["size"] for e in files.values()),
        "checkpointSeconds": metadata["checkpointSeconds"],
        "archiveStatus": "queued",
    }
    repository._progress("checkpoint-published", **result)
    return result
