"""Durable private file publication shared by immutable storage formats."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path


def sync_directory(path: Path, *, barrier: bool = False) -> None:
    if os.name != "nt":
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
            if barrier and sys.platform == "darwin":
                import fcntl

                fcntl.fcntl(descriptor, fcntl.F_FULLFSYNC)
        finally:
            os.close(descriptor)


def durable_directory(path: Path) -> None:
    missing = []
    parent = path
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    for directory in missing:
        sync_directory(directory)
    if missing:
        sync_directory(parent)


def atomic_bytes(path: Path, content: bytes, *, barrier: bool = False) -> None:
    durable_directory(path.parent)
    if path.is_symlink():
        raise ValueError("history storage must not follow symlinks")
    fd, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        Path(temporary).replace(path)
        sync_directory(path.parent, barrier=barrier)
    finally:
        Path(temporary).unlink(missing_ok=True)


def commit_bytes(path: Path, content: bytes) -> None:
    atomic_bytes(path, content, barrier=True)


def atomic_json(path: Path, value: dict) -> None:
    atomic_bytes(path, json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


@contextmanager
def exclusive_lock(path: Path, *, create_parent: bool = True):
    """Fail instead of racing another operation holding the same lock."""
    if create_parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("lock path must not be a symlink")
    with path.open("a+b") as handle:
        path.chmod(0o600)
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                handle.write(b"\0")
                handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("another operation holds the lock") from exc
        yield


@contextmanager
def storage_lock(root: Path, *, offline: bool = False):
    path = root / ".storage.lock"
    if path.is_symlink():
        raise ValueError("lock path must not be a symlink")
    if not offline:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(path, timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE" if offline else "BEGIN")
            lock.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        except sqlite3.OperationalError as exc:
            raise RuntimeError(
                "storage in use; stop the API, worker and maintenance commands"
            ) from exc
        yield
