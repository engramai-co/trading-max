"""Build beside the active release; retain its complete runtime for rollback.

Invoked by deploy.sh after protected-main validation. Only deployment metadata,
release directories and the existing four service definitions are managed here.
Application-state rollback is deliberately separate from code rollback.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import hashlib
import importlib.util
import json
import logging
import os
import plistlib
import re
import shutil
import signal
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING
from urllib.error import URLError
from urllib.request import urlopen

if TYPE_CHECKING:
    from collections.abc import Sequence

SERVICES = ("api", "web", "worker")
LEGACY_BACKUP_SERVICE = "backup"
LOGGER = logging.getLogger(__name__)
LLM_PROVIDERS = ("deepseek", "opencode", "openai", "openai-codex", "anthropic", "google")
DEPLOYMENT_LOCK_TIMEOUT = 30
KNOWN_LAUNCHD_LOGS = (
    "api.log",
    "api.error.log",
    "web.log",
    "web.error.log",
    "worker.log",
    "worker.error.log",
)
DEFAULT_LOG_ROTATE_BYTES = 16 * 1024 * 1024
DEFAULT_LOG_ROTATE_KEEP = 3
MAX_LOG_ROTATE_KEEP = 10
DEFAULT_RELEASE_KEEP = 10
DEFAULT_RELEASE_CLEANUP_MAX_DELETE = 20
DEFAULT_RELEASE_CLEANUP_MAX_ERRORS = 10
DEFAULT_RELEASE_CLEANUP_BUDGET_SECONDS = 60
_RELEASE_DIR_RE = re.compile(r"(?:previous-)?[0-9a-f]{12}-[a-z0-9_]{8}")
_DEPLOY_RECORD_RE = re.compile(r"[0-9a-f]{12}-[a-z0-9_]{8}\.json")
_TRASH_PREFIX = ".trash-"
_RMTREE_SCRIPT = "import shutil, sys; shutil.rmtree(sys.argv[1])"
_RECORD_FIELDS = ("phase", "app", "state", "target", "originalActive")
_RECORD_PATH_FIELDS = ("candidate", "previous", "privateBackup")
_PRE_CUTOVER_PHASES = frozenset(("building", "built", "preflight-backup", "failed-before-cutover"))
_IN_PROGRESS_PHASES = frozenset(
    ("stopping", "backing-up", "activating", "configuring", "migrating")
) | frozenset(("starting", "checking", "rolling-back", "rollback-failed"))
_RECOVERABLE_PHASES = _IN_PROGRESS_PHASES | {"healthy"}
_CUTOVER_PHASES = _RECOVERABLE_PHASES | {"rolled-back"}
_KNOWN_PHASES = _PRE_CUTOVER_PHASES | _CUTOVER_PHASES
_DISALLOWED_LOG_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".env", ".plist", ".jsonl")
_LOG_ROTATE_TMP_PREFIX = ".tm-logrotate-"
_LOG_ROTATE_TMP_SUFFIX = ".tmp"
_DARWIN_RENAME_SWAP = 0x00000002
_LINUX_RENAME_EXCHANGE = 2
_DARWIN_ATTR_BIT_MAP_COUNT = 5
_DARWIN_ATTR_VOL_CAPABILITIES = 0x00020000
_DARWIN_ATTR_VOL_INFO = 0x80000000
_DARWIN_VOL_CAP_INT_RENAME_SWAP = 0x00040000
_UNSUPPORTED_SWAP_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "ENOSYS", None),
    )
    if code is not None
)

WEB_NPM_REBUILD_ALLOWLIST: tuple[str, ...] = ()


def rebuild_allowlisted_packages(
    runner,
    cwd: Path,
    allowlist: tuple[str, ...],
    *,
    label: str,
) -> None:
    """Explicitly rebuild only audited npm packages and record the step in logs."""
    if not allowlist:
        LOGGER.info("%s: npm rebuild allowlist is empty; skipped all install scripts", label)
        return
    LOGGER.info("%s: rebuilding allowlisted npm packages: %s", label, ", ".join(allowlist))
    runner("npm", "rebuild", "--foreground-scripts", *allowlist, cwd=cwd)


def install_web_dependencies(runner, web: Path) -> None:
    """Install locked web dependencies without lifecycle scripts, then rebuild allowlist."""
    LOGGER.info("apps/web: running npm ci --ignore-scripts")
    runner("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund", cwd=web)
    rebuild_allowlisted_packages(runner, web, WEB_NPM_REBUILD_ALLOWLIST, label="apps/web")


@contextmanager
def deployment_lock(service: Path):
    """Ask background maintenance to yield, with a bounded wait before building."""
    request = service / (".deployment-request-" + uuid.uuid4().hex + ".json")
    atomic_write(request, json.dumps({"pid": os.getpid()}).encode())
    try:
        with (service / ".deployment.lock").open("a") as lock:
            deadline = time.monotonic() + DEPLOYMENT_LOCK_TIMEOUT
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise SystemExit("another deployment or maintenance is running") from None
                    time.sleep(0.25)
            yield
    finally:
        request.unlink(missing_ok=True)


def capture_llm_settings(database: Path, destination: Path) -> None:
    """Retain non-secret model configuration so older runtimes can resume it."""
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        integrations = connection.execute(
            "SELECT * FROM integration_settings WHERE provider IN (?,?,?,?,?,?)", LLM_PROVIDERS
        ).fetchall()
        routes = connection.execute("SELECT * FROM llm_route_policy").fetchall()
    atomic_write(
        destination,
        json.dumps(
            {
                "integrations": [dict(row) for row in integrations],
                "routes": [dict(row) for row in routes],
            }
        ).encode(),
    )


def restore_llm_settings(database: Path, source: Path) -> None:
    """Restore only model metadata; keep account records, jobs and Keychain intact."""
    if not source.exists():
        return
    saved = json.loads(source.read_text())
    with sqlite3.connect(f"{database.as_uri()}?mode=rw", uri=True) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "DELETE FROM integration_settings WHERE provider IN (?,?,?,?,?,?)", LLM_PROVIDERS
        )
        connection.execute("DELETE FROM llm_route_policy")
        for table, rows in (
            ("integration_settings", saved["integrations"]),
            ("llm_route_policy", saved["routes"]),
        ):
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            for row in rows:
                if not row or not set(row).issubset(columns):
                    raise RuntimeError("saved model configuration is incompatible")
                names = ",".join('"' + name.replace('"', '""') + '"' for name in row)
                placeholders = ",".join("?" for _ in row)
                connection.execute(
                    f"INSERT INTO {table} ({names}) VALUES ({placeholders})",  # noqa: S608
                    tuple(row.values()),
                )


def node_source(active: Path, explicit: str | None = None) -> str | None:
    """Keep unattended upgrades on the already verified runtime, not host PATH."""
    if explicit:
        return explicit
    retained = active / ".node-runtime/node"
    return str(retained) if retained.is_file() else None


def pin_node_runtime(
    release: Path, source: str | None = None, *, shared: Path | None = None
) -> Path:
    """Retain the supported executable used for both build and service runtime."""
    executable = Path(source or shutil.which("node") or "").resolve()
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise RuntimeError("Node.js 22 is required; set TRADING_MAX_NODE_BINARY")
    version = subprocess.run(  # noqa: S603
        [str(executable), "--version"], check=True, capture_output=True, text=True
    ).stdout.strip()
    if not re.fullmatch(r"v22\.\d+\.\d+", version):
        raise RuntimeError(f"Node.js 22 is required; found {version}")
    directory = release / ".node-runtime"
    directory.mkdir(mode=0o700)
    retained = directory / "node"
    if shared is None:
        shutil.copy2(executable, retained)
        return retained
    if shared.is_symlink() or shared.parent.is_symlink():
        raise RuntimeError("shared Node runtime directory must not be a symlink")
    shared.mkdir(parents=True, mode=0o700, exist_ok=True)

    def digest(path):
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    sha = digest(executable)
    blob = shared / sha
    if blob.is_symlink():
        raise RuntimeError("shared Node runtime must not be a symlink")
    if not blob.exists():
        fd, name = tempfile.mkstemp(prefix=".pending-", dir=shared)
        os.close(fd)
        temporary = Path(name)
        try:
            shutil.copyfile(executable, temporary)
            if digest(temporary) != sha:
                raise RuntimeError("Node runtime changed while being copied")
            temporary.chmod(0o555)
            with temporary.open("rb") as stream:
                os.fsync(stream.fileno())
            temporary.replace(blob)
            directory_fd = os.open(shared, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)
    if digest(blob) != sha or blob.stat().st_mode & 0o222 or not os.access(blob, os.X_OK):
        raise RuntimeError("shared Node runtime is corrupt or writable")
    try:
        os.link(blob, retained)
    except OSError as exc:
        if exc.errno not in {errno.EXDEV, errno.EPERM, errno.ENOTSUP}:
            raise
        shutil.copy2(blob, retained)
    return retained


def trim_build_dependencies(release: Path) -> None:
    """Keep a self-contained standalone server; discard only build-time outputs."""
    web = release / "apps/web"
    next_root = web / ".next"
    standalone = next_root / "standalone"
    required = (
        standalone / "server.js",
        standalone / "node_modules/next/package.json",
        standalone / ".next/BUILD_ID",
        standalone / ".next/static",
        standalone / "public",
    )
    if not all(path.exists() for path in required):
        raise RuntimeError("standalone runtime is incomplete; refusing to trim build dependencies")
    for root, directories, names in os.walk(standalone, followlinks=False):
        for name in directories + names:
            path = Path(root) / name
            if path.is_symlink() and not path.resolve().is_relative_to(standalone):
                raise RuntimeError("standalone runtime depends on an external build path")
    for path in [web / "node_modules", *next_root.iterdir()]:
        if path.name in {"standalone", "BUILD_ID"}:
            continue
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()


def expand_plist_paths(value, service: Path, home: Path):
    """Expand parsed values so XML-special characters in paths stay valid."""
    if isinstance(value, str):
        return value.replace("__TRADING_MAX_HOME__/Services/trading-max", str(service)).replace(
            "__TRADING_MAX_HOME__", str(home)
        )
    if isinstance(value, list):
        return [expand_plist_paths(item, service, home) for item in value]
    if isinstance(value, dict):
        return {key: expand_plist_paths(item, service, home) for key, item in value.items()}
    return value


def atomic_write(path: Path, content: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".deploy-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        Path(temporary).chmod(mode)
        Path(temporary).replace(path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _load_sqlite_policy(candidate: Path):
    """Load the shared SQLite gate policy from the verified candidate checkout."""
    candidate_path = candidate / "hub/backend/src/trading_max/infrastructure/sqlite_version.py"
    repo_path = (
        Path(__file__).resolve().parents[2]
        / "hub/backend/src/trading_max/infrastructure/sqlite_version.py"
    )
    module_path = candidate_path if candidate_path.is_file() else repo_path
    if not module_path.is_file():
        raise RuntimeError("SQLite version policy module is missing from candidate")
    if not candidate_path.is_file():
        existing = sys.modules.get("trading_max.infrastructure.sqlite_version")
        if existing is not None:
            return existing
    spec = importlib.util.spec_from_file_location(
        "trading_max_candidate_sqlite_version",
        module_path,
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load SQLite version policy module")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _open_dir_nofollow(path: Path, *, uid: int | None = None) -> int:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(f"refusing symlinked directory: {path}")
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"expected directory: {path}")
    try:
        dir_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise RuntimeError(f"refusing symlinked or non-directory path: {path}") from exc
        raise
    try:
        fst = os.fstat(dir_fd)
        if uid is not None and fst.st_uid != uid:
            raise RuntimeError(f"directory owner mismatch: {path}")
    except BaseException:
        os.close(dir_fd)
        raise
    return dir_fd


def _open_child_dir_nofollow(
    parent_fd: int,
    name: str,
    *,
    create: bool = False,
    mode: int = 0o700,
    uid: int | None = None,
) -> int:
    created = False
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        if not create:
            raise
        try:
            os.mkdir(name, mode, dir_fd=parent_fd)
            created = True
        except FileExistsError:
            st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        else:
            st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise RuntimeError(f"refusing symlinked directory: {name}")
        if not stat.S_ISDIR(st.st_mode):
            raise RuntimeError(f"expected directory: {name}")
    try:
        child_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise RuntimeError(f"refusing symlinked or non-directory path: {name}") from exc
        raise
    try:
        fst = os.fstat(child_fd)
        if uid is not None and fst.st_uid != uid:
            raise RuntimeError(f"directory owner mismatch: {name}")
        if created and stat.S_IMODE(fst.st_mode) != mode:
            os.fchmod(child_fd, mode)
    except BaseException:
        os.close(child_fd)
        raise
    return child_fd


def _open_or_create_dir_nofollow(path: Path, *, mode: int = 0o700, uid: int | None = None) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        dir_fd = _open_dir_nofollow(path, uid=uid)
    except FileNotFoundError:
        try:
            path.mkdir(mode=mode)
            created = True
        except FileExistsError:
            pass
        dir_fd = _open_dir_nofollow(path, uid=uid)
    if created:
        try:
            fst = os.fstat(dir_fd)
            if stat.S_IMODE(fst.st_mode) != mode:
                os.fchmod(dir_fd, mode)
        except BaseException:
            os.close(dir_fd)
            raise
    return dir_fd


def _validate_regular_stat(st: os.stat_result, label: str, *, uid: int | None = None) -> None:
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(f"refusing symlinked file: {label}")
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError(f"expected regular file: {label}")
    if uid is not None and st.st_uid != uid:
        raise RuntimeError(f"file owner mismatch: {label}")


def _read_regular_file_nofollow(
    parent_fd: int, name: str, *, uid: int | None = None
) -> tuple[bytes, int] | None:
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    _validate_regular_stat(st, name, uid=uid)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RuntimeError(f"refusing symlinked file: {name}") from exc
        raise
    try:
        fst = os.fstat(fd)
        _validate_regular_stat(fst, name, uid=uid)
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as stream:
        return stream.read(), stat.S_IMODE(fst.st_mode)


def _atomic_write_in_dir(
    parent_fd: int, name: str, content: bytes, *, mode: int = 0o600, uid: int | None = None
) -> None:
    try:
        existing = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        existing = None
    if existing is not None:
        _validate_regular_stat(existing, name, uid=uid)
    tmp_name = f".deploy-{uuid.uuid4().hex[:12]}.tmp"
    fd = os.open(
        tmp_name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        mode,
        dir_fd=parent_fd,
    )
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        try:
            current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            current = None
        if current is not None:
            _validate_regular_stat(current, name, uid=uid)
        os.replace(tmp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        with suppress(OSError):
            os.fsync(parent_fd)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp_name, dir_fd=parent_fd)


def validate_sensitive_paths(state: Path, *, uid: int | None = None) -> None:
    """Verify secrets directories and active env file types, ownership and readability."""
    expected_uid = os.geteuid() if uid is None else uid
    secrets_dir = state / "secrets"
    try:
        secrets_fd = _open_dir_nofollow(secrets_dir, uid=expected_uid)
    except FileNotFoundError:
        return
    try:
        try:
            backups_stat = os.stat("deployment-backups", dir_fd=secrets_fd, follow_symlinks=False)
        except FileNotFoundError:
            backups_stat = None
        if backups_stat is not None:
            if stat.S_ISLNK(backups_stat.st_mode):
                raise RuntimeError("refusing symlinked deployment-backups directory")
            if not stat.S_ISDIR(backups_stat.st_mode):
                raise RuntimeError("deployment-backups must be a regular directory")
            if backups_stat.st_uid != expected_uid:
                raise RuntimeError("deployment-backups directory owner mismatch")

        try:
            env_stat = os.stat("trading_max.env", dir_fd=secrets_fd, follow_symlinks=False)
        except FileNotFoundError:
            env_stat = None
        if env_stat is not None:
            _validate_regular_stat(env_stat, str(secrets_dir / "trading_max.env"), uid=expected_uid)
            try:
                env_fd = os.open("trading_max.env", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=secrets_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise RuntimeError("refusing symlinked environment file") from exc
                raise
            try:
                fst = os.fstat(env_fd)
                _validate_regular_stat(fst, str(secrets_dir / "trading_max.env"), uid=expected_uid)
            finally:
                os.close(env_fd)
    finally:
        os.close(secrets_fd)


def _error_code(exc: BaseException) -> str:
    """Name an error without echoing paths or file names from a private directory."""
    if isinstance(exc, OSError) and exc.errno in errno.errorcode:
        return errno.errorcode[exc.errno]
    return type(exc).__name__


def _tighten_dir_fd(dir_fd: int, *, uid: int, label: str = "private") -> None:
    del label
    try:
        st = os.fstat(dir_fd)
    except OSError as exc:
        LOGGER.warning("skipping a private directory: %s", _error_code(exc))
        return
    if st.st_uid != uid:
        LOGGER.warning("skipping a private directory: owner mismatch")
        return
    current_dir_mode = stat.S_IMODE(st.st_mode)
    target_dir_mode = current_dir_mode & 0o700
    if current_dir_mode != target_dir_mode:
        try:
            os.fchmod(dir_fd, target_dir_mode)
        except OSError as exc:
            LOGGER.warning("unable to tighten a private directory: %s", _error_code(exc))
    try:
        entries = os.listdir(dir_fd)
    except OSError as exc:
        LOGGER.warning("unable to list a private directory: %s", _error_code(exc))
        return
    for name in entries:
        try:
            entry_st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as exc:
            LOGGER.warning("skipping a private entry: %s", _error_code(exc))
            continue
        if stat.S_ISLNK(entry_st.st_mode):
            continue
        if stat.S_ISDIR(entry_st.st_mode):
            try:
                child_fd = _open_child_dir_nofollow(dir_fd, name, create=False, uid=uid)
            except FileNotFoundError:
                continue
            except (OSError, RuntimeError) as exc:
                LOGGER.warning("skipping a private subdirectory: %s", _error_code(exc))
                continue
            try:
                _tighten_dir_fd(child_fd, uid=uid)
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(entry_st.st_mode):
            if entry_st.st_uid != uid:
                LOGGER.warning("skipping a private file: owner mismatch")
                continue
            current = stat.S_IMODE(entry_st.st_mode)
            target = current & 0o600
            if current != target:
                try:
                    os.chmod(name, target, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    LOGGER.warning("unable to tighten a private file: %s", _error_code(exc))


def tighten_secrets_permissions(secrets_dir: Path, *, expected_uid: int | None = None) -> None:
    """Best-effort tighten secrets dirs to <=0700 and files to <=0600 without following symlinks."""
    uid = os.geteuid() if expected_uid is None else expected_uid
    try:
        secrets_fd = _open_dir_nofollow(secrets_dir, uid=uid)
    except FileNotFoundError:
        return
    except (OSError, RuntimeError) as exc:
        LOGGER.warning("skipping private directory permission tightening: %s", _error_code(exc))
        return
    try:
        _tighten_dir_fd(secrets_fd, uid=uid)
    except Exception as exc:
        LOGGER.warning(
            "best-effort private directory permission tightening failed: %s", _error_code(exc)
        )
    finally:
        os.close(secrets_fd)


def _parse_positive_int_env(name: str, default: int, *, max_value: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        LOGGER.warning("invalid %s=%r; using default %d", name, raw, default)
        return default
    if value <= 0:
        LOGGER.warning("non-positive %s=%r; using default %d", name, raw, default)
        return default
    if max_value is not None and value > max_value:
        LOGGER.warning(
            "%s=%d exceeds maximum %d; using default %d",
            name,
            value,
            max_value,
            default,
        )
        return default
    return value


def _describe_file_type(mode: int) -> str:
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISFIFO(mode):
        return "fifo"
    if stat.S_ISDIR(mode):
        return "directory"
    if stat.S_ISSOCK(mode):
        return "socket"
    if stat.S_ISCHR(mode):
        return "character device"
    if stat.S_ISBLK(mode):
        return "block device"
    return "non-regular file"


class PlannedLogTarget:
    """Validated log path bound to its preflight parent directory identity."""

    __slots__ = ("dir_dev", "dir_ino", "path")

    def __init__(self, path: Path, dir_dev: int | None, dir_ino: int | None) -> None:
        self.path = path
        self.dir_dev = dir_dev
        self.dir_ino = dir_ino

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, PlannedLogTarget):
            return NotImplemented
        return (self.path, self.dir_dev, self.dir_ino) == (
            other.path,
            other.dir_dev,
            other.dir_ino,
        )

    def __hash__(self) -> int:
        return hash((self.path, self.dir_dev, self.dir_ino))

    def __repr__(self) -> str:
        return f"PlannedLogTarget(path={self.path!r}, dir_dev={self.dir_dev!r}, dir_ino={self.dir_ino!r})"


class _PlanEntry:
    __slots__ = (
        "active_st",
        "case_sensitive",
        "dir_fd",
        "dir_key",
        "label",
        "slot_inodes",
        "slot_stats",
        "target",
        "tmp_name",
    )

    def __init__(
        self,
        *,
        target: PlannedLogTarget,
        label: str,
        dir_key: tuple[int, int] | tuple[str, str],
        dir_fd: int | None,
        case_sensitive: bool,
        tmp_name: str | None = None,
        active_st: os.stat_result | None = None,
        slot_inodes: dict[int, tuple[int, int]] | None = None,
        slot_stats: dict[int, os.stat_result | OSError | None] | None = None,
    ) -> None:
        self.target = target
        self.label = label
        self.dir_key = dir_key
        self.dir_fd = dir_fd
        self.case_sensitive = case_sensitive
        self.tmp_name = (
            _staged_tmp_name(target.path.name, case_sensitive=case_sensitive)
            if tmp_name is None
            else tmp_name
        )
        self.active_st = active_st
        self.slot_inodes = slot_inodes
        self.slot_stats = slot_stats


def _is_dir_case_sensitive(dir_fd: int) -> bool:
    if sys.platform != "darwin":
        return True
    try:
        return os.fpathconf(dir_fd, 11) == 1
    except OSError:
        return False


def _canonical_entry_name(name: str, *, case_sensitive: bool) -> str:
    if case_sensitive:
        return name
    return unicodedata.normalize("NFD", name).casefold()


def _resolve_log_rotate_keep(keep: int) -> int | None:
    if keep < 1:
        return None
    if keep > MAX_LOG_ROTATE_KEEP:
        LOGGER.warning(
            "log rotation keep=%d exceeds maximum %d; using default %d",
            keep,
            MAX_LOG_ROTATE_KEEP,
            DEFAULT_LOG_ROTATE_KEEP,
        )
        return DEFAULT_LOG_ROTATE_KEEP
    return keep


def _open_log_dir_fd(
    directory: Path,
    *,
    expected_uid: int,
    label: str,
    context: str | None = None,
    expected_dir_id: tuple[int, int] | None = None,
    require_existing_preflight_id: bool = False,
    missing_ok: bool = False,
    summary: dict[str, list[str]] | None = None,
    summary_label: str | None = None,
) -> tuple[int, os.stat_result] | None:
    """Open an existing log directory with O_DIRECTORY|O_NOFOLLOW and verify its fstat identity."""
    tag = summary_label if summary_label is not None else label
    prefix = f"{context}: " if context else ""
    try:
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        if not missing_ok and summary is not None:
            summary["skipped"].append(f"{tag}: missing parent directory")
        return None
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            try:
                lstat_res = os.lstat(directory)
            except FileNotFoundError:
                if not missing_ok and summary is not None:
                    summary["skipped"].append(f"{tag}: missing parent directory")
                return None
            except OSError as lstat_exc:
                LOGGER.warning("skipping %s%s %s: %s", prefix, label, directory, lstat_exc)
                if summary is not None:
                    summary["errors"].append(f"{tag}: {lstat_exc}")
                return None
            if stat.S_ISLNK(lstat_res.st_mode):
                LOGGER.warning("skipping %ssymlinked %s %s", prefix, label, directory)
                if summary is not None:
                    summary["skipped"].append(f"{tag}: symlink")
                return None
            kind = _describe_file_type(lstat_res.st_mode)
            LOGGER.warning("skipping %snon-directory %s %s (%s)", prefix, label, directory, kind)
            if summary is not None:
                summary["skipped"].append(f"{tag}: {kind}")
            return None
        LOGGER.warning("skipping %s%s %s: %s", prefix, label, directory, exc)
        if summary is not None:
            summary["errors"].append(f"{tag}: {exc}")
        return None

    try:
        dir_st = os.fstat(dir_fd)
        if not stat.S_ISDIR(dir_st.st_mode):
            kind = _describe_file_type(dir_st.st_mode)
            LOGGER.warning("skipping %snon-directory %s %s (%s)", prefix, label, directory, kind)
            if summary is not None:
                summary["skipped"].append(f"{tag}: {kind}")
            os.close(dir_fd)
            return None
        if dir_st.st_uid != expected_uid:
            LOGGER.warning(
                "skipping %s%s %s: owner mismatch (uid %d != %d)",
                prefix,
                label,
                directory,
                dir_st.st_uid,
                expected_uid,
            )
            if summary is not None:
                summary["skipped"].append(f"{tag}: owner mismatch")
            os.close(dir_fd)
            return None
        actual_id = (dir_st.st_dev, dir_st.st_ino)
        if require_existing_preflight_id and expected_dir_id is None:
            LOGGER.warning(
                "skipping %s%s %s: directory did not exist during preflight",
                prefix,
                label,
                directory,
            )
            if summary is not None:
                summary["skipped"].append(f"{tag}: missing at preflight")
            os.close(dir_fd)
            return None
        if expected_dir_id is not None and actual_id != expected_dir_id:
            LOGGER.warning(
                "skipping %s%s %s: directory identity changed since preflight",
                prefix,
                label,
                directory,
            )
            if summary is not None:
                summary["skipped"].append(f"{tag}: directory identity changed")
            os.close(dir_fd)
            return None
    except BaseException:
        os.close(dir_fd)
        raise
    return dir_fd, dir_st


def _stat_identities(path: Path) -> set[tuple[int, int]]:
    """Collect both link and target filesystem (st_dev, st_ino) identities for a path."""
    identities: set[tuple[int, int]] = set()
    for stat_fn in (path.lstat, path.stat):
        with suppress(OSError):
            st = stat_fn()
            identities.add((st.st_dev, st.st_ino))
    return identities


def _path_enters_secrets(candidate: Path, state_dir: Path | None) -> bool:
    """Detect whether candidate enters state/secrets via resolved paths, inodes, or APFS aliases."""
    if state_dir is None:
        return False
    secrets_dir = state_dir / "secrets"
    secrets_root = secrets_dir.resolve(strict=False)
    candidate_resolved = candidate.resolve(strict=False)
    if candidate_resolved == secrets_root or secrets_root in candidate_resolved.parents:
        return True

    secrets_ids = _stat_identities(secrets_dir)

    state_id: tuple[int, int] | None = None
    state_case_sensitive = sys.platform != "darwin"
    try:
        state_fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        with suppress(OSError):
            st = state_dir.stat()
            state_id = (st.st_dev, st.st_ino)
    else:
        try:
            st = os.fstat(state_fd)
            state_id = (st.st_dev, st.st_ino)
            state_case_sensitive = _is_dir_case_sensitive(state_fd)
        finally:
            os.close(state_fd)

    ancestors = (candidate, *candidate.parents)
    for idx, ancestor in enumerate(ancestors):
        ancestor_ids = _stat_identities(ancestor)
        if secrets_ids and (ancestor_ids & secrets_ids):
            return True
        if idx > 0 and state_id is not None and state_id in ancestor_ids:
            child_name = ancestors[idx - 1].name
            if child_name == "secrets" or (
                not state_case_sensitive
                and _canonical_entry_name(child_name, case_sensitive=False) == "secrets"
            ):
                return True

    if sys.platform == "darwin" and state_id is None:
        state_parts = state_dir.resolve(strict=False).parts
        cand_parts = candidate_resolved.parts
        if len(cand_parts) > len(state_parts):
            prefix_match = [p.casefold() for p in cand_parts[: len(state_parts)]] == [
                p.casefold() for p in state_parts
            ]
            if (
                prefix_match
                and _canonical_entry_name(cand_parts[len(state_parts)], case_sensitive=False)
                == "secrets"
            ):
                return True
    return False


def _validate_plist_log_target(
    raw_target: object,
    *,
    key: str,
    plist_name: str,
    expected_uid: int,
    state_dir: Path | None = None,
) -> PlannedLogTarget | None:
    if not isinstance(raw_target, str) or not raw_target or "\x00" in raw_target:
        LOGGER.warning("skipping %s in %s: invalid path value", key, plist_name)
        return None
    if "__TRADING_MAX_HOME__" in raw_target:
        LOGGER.warning("skipping %s in %s: unexpanded path %r", key, plist_name, raw_target)
        return None
    posix = PurePosixPath(raw_target)
    if not posix.is_absolute() or raw_target.endswith("/"):
        LOGGER.warning(
            "skipping %s in %s: path must be absolute file (%r)", key, plist_name, raw_target
        )
        return None
    segments = raw_target.split("/")
    if "." in segments or ".." in segments:
        LOGGER.warning(
            "skipping %s in %s: relative traversal segment in %r", key, plist_name, raw_target
        )
        return None
    name = posix.name
    if not name or name.startswith(".") or name.lower().endswith(_DISALLOWED_LOG_SUFFIXES):
        LOGGER.warning(
            "skipping %s in %s: unsupported log filename %r", key, plist_name, raw_target
        )
        return None
    candidate = Path(raw_target)
    if _path_enters_secrets(candidate, state_dir):
        LOGGER.warning(
            "skipping %s in %s: path enters secrets directory %r",
            key,
            plist_name,
            raw_target,
        )
        return None

    opened = _open_log_dir_fd(
        candidate.parent,
        expected_uid=expected_uid,
        label="log directory",
        context=f"{key} in {plist_name}",
        missing_ok=True,
    )
    if opened is None:
        try:
            os.lstat(candidate.parent)
        except FileNotFoundError:
            return PlannedLogTarget(path=candidate, dir_dev=None, dir_ino=None)
        except OSError:
            return None
        return None
    dir_fd, dir_st = opened
    os.close(dir_fd)
    return PlannedLogTarget(path=candidate, dir_dev=dir_st.st_dev, dir_ino=dir_st.st_ino)


def _validate_plist_log_path(
    raw_target: object,
    *,
    key: str,
    plist_name: str,
    expected_uid: int,
    state_dir: Path | None = None,
) -> Path | None:
    target = _validate_plist_log_target(
        raw_target,
        key=key,
        plist_name=plist_name,
        expected_uid=expected_uid,
        state_dir=state_dir,
    )
    return None if target is None else target.path


def _filter_colliding_log_entries(
    entries: Sequence[_PlanEntry],
    *,
    keep: int,
    summary: dict[str, list[str]] | None = None,
) -> list[_PlanEntry]:
    """Deduplicate active path aliases and reject entries whose active path collides with slots."""
    deduped: list[_PlanEntry] = []
    active_by_key: dict[tuple[object, str], int] = {}
    for entry in entries:
        canon = _canonical_entry_name(entry.target.path.name, case_sensitive=entry.case_sensitive)
        key = (entry.dir_key, canon)
        if key in active_by_key:
            continue
        active_by_key[key] = len(deduped)
        deduped.append(entry)

    active_by_inode: dict[tuple[int, int], list[int]] = {}
    for idx, entry in enumerate(deduped):
        if entry.active_st is not None and stat.S_ISREG(entry.active_st.st_mode):
            inode_key = (entry.active_st.st_dev, entry.active_st.st_ino)
            active_by_inode.setdefault(inode_key, []).append(idx)

    colliding: dict[int, str] = {}
    reported_pairs: set[tuple[int, int]] = set()
    tmp_by_key: dict[tuple[object, str], int] = {}
    for idx, entry in enumerate(deduped):
        tmp_key = (
            entry.dir_key,
            _canonical_entry_name(entry.tmp_name, case_sensitive=entry.case_sensitive),
        )
        other_active = active_by_key.get(tmp_key)
        if other_active is not None:
            pair = (min(idx, other_active), max(idx, other_active))
            if pair not in reported_pairs:
                reported_pairs.add(pair)
                LOGGER.warning(
                    "skipping log rotation for colliding paths: %s staging temp %s collides with active log %s",
                    entry.target.path,
                    entry.tmp_name,
                    deduped[other_active].target.path,
                )
            colliding.setdefault(idx, "staging path collision")
            colliding.setdefault(other_active, "staging path collision")
        other_tmp = tmp_by_key.get(tmp_key)
        if other_tmp is not None:
            pair = (min(idx, other_tmp), max(idx, other_tmp))
            if pair not in reported_pairs:
                reported_pairs.add(pair)
                LOGGER.warning(
                    "skipping log rotation for colliding paths: %s and %s share staging temp %s",
                    entry.target.path,
                    deduped[other_tmp].target.path,
                    entry.tmp_name,
                )
            colliding.setdefault(idx, "staging path collision")
            colliding.setdefault(other_tmp, "staging path collision")
        else:
            tmp_by_key[tmp_key] = idx

    for idx, entry in enumerate(deduped):
        for slot_index in range(1, keep + 1):
            slot_name = f"{entry.target.path.name}.{slot_index}"
            slot_key = (
                entry.dir_key,
                _canonical_entry_name(slot_name, case_sensitive=entry.case_sensitive),
            )
            other_idx = active_by_key.get(slot_key)
            if other_idx is not None:
                pair = (min(idx, other_idx), max(idx, other_idx))
                if pair not in reported_pairs:
                    reported_pairs.add(pair)
                    LOGGER.warning(
                        "skipping log rotation for colliding paths: %s archive slot .%d collides with active log %s",
                        entry.target.path,
                        slot_index,
                        deduped[other_idx].target.path,
                    )
                colliding.setdefault(idx, "slot collision")
                colliding.setdefault(other_idx, "slot collision")

            other_tmp_idx = tmp_by_key.get(slot_key)
            if other_tmp_idx is not None:
                pair = (min(idx, other_tmp_idx), max(idx, other_tmp_idx))
                if pair not in reported_pairs:
                    reported_pairs.add(pair)
                    LOGGER.warning(
                        "skipping log rotation for colliding paths: %s archive slot .%d collides with staging temp of %s",
                        entry.target.path,
                        slot_index,
                        deduped[other_tmp_idx].target.path,
                    )
                colliding.setdefault(idx, "staging path collision")
                colliding.setdefault(other_tmp_idx, "staging path collision")

            if entry.slot_inodes:
                slot_inode = entry.slot_inodes.get(slot_index)
                if slot_inode is not None:
                    for other_idx in active_by_inode.get(slot_inode, ()):
                        pair = (min(idx, other_idx), max(idx, other_idx))
                        if pair not in reported_pairs:
                            reported_pairs.add(pair)
                            LOGGER.warning(
                                "skipping log rotation for colliding paths: %s archive slot .%d shares inode with active log %s",
                                entry.target.path,
                                slot_index,
                                deduped[other_idx].target.path,
                            )
                        colliding.setdefault(idx, "slot inode collision")
                        colliding.setdefault(other_idx, "slot inode collision")

    if summary is not None:
        for idx in sorted(colliding):
            summary["skipped"].append(f"{deduped[idx].label}: {colliding[idx]}")

    return [entry for idx, entry in enumerate(deduped) if idx not in colliding]


def resolve_installed_plist_log_plan(
    agents_dir: Path,
    *,
    services: tuple[str, ...] = SERVICES,
    uid: int | None = None,
    state_dir: Path | None = None,
    keep: int = DEFAULT_LOG_ROTATE_KEEP,
) -> tuple[PlannedLogTarget, ...]:
    """Read, validate, and bind installed plist log targets to their parent directory identities."""
    resolved_keep = _resolve_log_rotate_keep(keep)
    if resolved_keep is None:
        return ()
    expected_uid = os.geteuid() if uid is None else uid
    try:
        agents_fd = _open_dir_nofollow(agents_dir, uid=expected_uid)
    except FileNotFoundError:
        LOGGER.warning(
            "skipping launchd log discovery: missing LaunchAgents directory %s", agents_dir
        )
        return ()
    except (OSError, RuntimeError) as exc:
        LOGGER.warning("skipping launchd log discovery for %s: %s", agents_dir, exc)
        return ()

    candidates: list[PlannedLogTarget] = []
    try:
        for service in services:
            expected_label = f"com.engram.trading-max-{service}"
            plist_name = f"{expected_label}.plist"
            try:
                plist_record = _read_regular_file_nofollow(agents_fd, plist_name, uid=expected_uid)
            except (OSError, RuntimeError) as exc:
                LOGGER.warning("skipping launchd log discovery for %s: %s", plist_name, exc)
                continue
            if plist_record is None:
                LOGGER.warning("skipping launchd log discovery for missing plist %s", plist_name)
                continue
            plist_bytes, _ = plist_record
            try:
                data = plistlib.loads(plist_bytes)
            except Exception as exc:
                LOGGER.warning(
                    "skipping launchd log discovery for invalid plist %s: %s", plist_name, exc
                )
                continue
            if not isinstance(data, dict):
                LOGGER.warning("skipping launchd log discovery for non-dict plist %s", plist_name)
                continue
            if data.get("Label") != expected_label:
                LOGGER.warning(
                    "skipping launchd log discovery for %s: label mismatch (%r != %r)",
                    plist_name,
                    data.get("Label"),
                    expected_label,
                )
                continue
            for key in ("StandardOutPath", "StandardErrorPath"):
                raw_target = data.get(key)
                if raw_target is None:
                    LOGGER.warning("skipping %s in %s: missing path", key, plist_name)
                    continue
                target = _validate_plist_log_target(
                    raw_target,
                    key=key,
                    plist_name=plist_name,
                    expected_uid=expected_uid,
                    state_dir=state_dir,
                )
                if target is not None:
                    candidates.append(target)
    finally:
        os.close(agents_fd)

    if not candidates:
        return ()

    open_dirs: dict[tuple[int, int], tuple[int, bool]] = {}
    entries: list[_PlanEntry] = []
    try:
        for target in candidates:
            if target.dir_dev is None or target.dir_ino is None:
                entries.append(
                    _PlanEntry(
                        target=target,
                        label=str(target.path),
                        dir_key=("missing", str(target.path.parent.resolve(strict=False))),
                        dir_fd=None,
                        case_sensitive=sys.platform != "darwin",
                    )
                )
                continue
            dir_id = (target.dir_dev, target.dir_ino)
            if dir_id not in open_dirs:
                opened = _open_log_dir_fd(
                    target.path.parent,
                    expected_uid=expected_uid,
                    expected_dir_id=dir_id,
                    label="log directory",
                )
                if opened is None:
                    continue
                dir_fd, _ = opened
                open_dirs[dir_id] = (dir_fd, _is_dir_case_sensitive(dir_fd))
            dir_fd, case_sensitive = open_dirs[dir_id]
            active_st: os.stat_result | None = None
            with suppress(OSError):
                active_st = os.stat(target.path.name, dir_fd=dir_fd, follow_symlinks=False)
            _, slot_inodes = _collect_slot_stats_in_dir(
                dir_fd, target.path.name, keep=resolved_keep
            )
            entries.append(
                _PlanEntry(
                    target=target,
                    label=str(target.path),
                    dir_key=dir_id,
                    dir_fd=dir_fd,
                    case_sensitive=case_sensitive,
                    active_st=active_st,
                    slot_inodes=slot_inodes,
                )
            )
        filtered = _filter_colliding_log_entries(entries, keep=resolved_keep)
        return tuple(entry.target for entry in filtered)
    finally:
        for dir_fd, _ in open_dirs.values():
            os.close(dir_fd)


def resolve_installed_plist_log_paths(
    agents_dir: Path,
    *,
    services: tuple[str, ...] = SERVICES,
    uid: int | None = None,
    state_dir: Path | None = None,
    keep: int = DEFAULT_LOG_ROTATE_KEEP,
) -> tuple[Path, ...]:
    """Read and validate absolute StandardOutPath/StandardErrorPath targets from installed plists."""
    plan = resolve_installed_plist_log_plan(
        agents_dir,
        services=services,
        uid=uid,
        state_dir=state_dir,
        keep=keep,
    )
    return tuple(target.path for target in plan)


def _is_unsupported_swap_errno(err: int | None) -> bool:
    if err in _UNSUPPORTED_SWAP_ERRNOS:
        return True
    return sys.platform.startswith("linux") and err == errno.EINVAL


def _load_libc() -> ctypes.CDLL | None:
    if sys.platform == "darwin":
        for target in ("/usr/lib/libSystem.B.dylib", None):
            try:
                return ctypes.CDLL(target, use_errno=True)
            except OSError:
                continue
        return None
    if sys.platform.startswith("linux"):
        for target in (None, "libc.so.6"):
            try:
                return ctypes.CDLL(target, use_errno=True)
            except OSError:
                continue
    return None


def _dir_supports_atomic_swap(dir_fd: int) -> bool:
    """Verify whether the directory's filesystem supports atomic same-directory exchange."""
    libc = _load_libc()
    if libc is None:
        return False
    if sys.platform == "darwin":
        if getattr(libc, "renameatx_np", None) is None:
            return False
        fgetattrlist = getattr(libc, "fgetattrlist", None)
        if fgetattrlist is None:
            return True
        fgetattrlist.argtypes = [
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_uint,
        ]
        fgetattrlist.restype = ctypes.c_int
        attrlist = struct.pack(
            "=HHIIIII",
            _DARWIN_ATTR_BIT_MAP_COUNT,
            0,
            0,
            _DARWIN_ATTR_VOL_INFO | _DARWIN_ATTR_VOL_CAPABILITIES,
            0,
            0,
            0,
        )
        buf = ctypes.create_string_buffer(64)
        ctypes.set_errno(0)
        if fgetattrlist(dir_fd, attrlist, buf, ctypes.sizeof(buf), 0) != 0:
            err = ctypes.get_errno()
            if err in _UNSUPPORTED_SWAP_ERRNOS or err == errno.EINVAL:
                return False
            raise OSError(err, os.strerror(err))
        length = struct.unpack("=I", buf.raw[:4])[0]
        if length < 36:
            return False
        _, _cap0, cap1, _cap2, _cap3, _val0, val1, _val2, _val3 = struct.unpack(
            "=I4I4I", buf.raw[:36]
        )
        return bool(
            (val1 & _DARWIN_VOL_CAP_INT_RENAME_SWAP) and (cap1 & _DARWIN_VOL_CAP_INT_RENAME_SWAP)
        )
    if sys.platform.startswith("linux"):
        return getattr(libc, "renameat2", None) is not None
    return False


def _atomic_swap_in_dir(dir_fd: int, first_name: str, second_name: str) -> None:
    """Atomically exchange two names within the validated directory descriptor."""
    libc = _load_libc()
    if libc is None:
        raise OSError(errno.ENOTSUP, "atomic swap library unavailable")
    if sys.platform == "darwin":
        fn = getattr(libc, "renameatx_np", None)
        if fn is None:
            raise OSError(errno.ENOSYS, "renameatx_np is unavailable")
        flags = _DARWIN_RENAME_SWAP
    elif sys.platform.startswith("linux"):
        fn = getattr(libc, "renameat2", None)
        if fn is None:
            raise OSError(errno.ENOSYS, "renameat2 is unavailable")
        flags = _LINUX_RENAME_EXCHANGE
    else:
        raise OSError(errno.ENOTSUP, "atomic swap is unsupported on this platform")
    fn.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    fn.restype = ctypes.c_int
    ctypes.set_errno(0)
    if fn(dir_fd, os.fsencode(first_name), dir_fd, os.fsencode(second_name), flags) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def _collect_slot_stats_in_dir(
    dir_fd: int, name: str, *, keep: int
) -> tuple[dict[int, os.stat_result | OSError | None], dict[int, tuple[int, int]]]:
    slot_stats: dict[int, os.stat_result | OSError | None] = {}
    slot_inodes: dict[int, tuple[int, int]] = {}
    for index in range(1, keep + 1):
        slot_name = f"{name}.{index}"
        try:
            slot_st = os.stat(slot_name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            slot_stats[index] = None
        except OSError as exc:
            slot_stats[index] = exc
        else:
            slot_stats[index] = slot_st
            if stat.S_ISREG(slot_st.st_mode):
                slot_inodes[index] = (slot_st.st_dev, slot_st.st_ino)
    return slot_stats, slot_inodes


def _staged_tmp_hash_tag(name: str, *, case_sensitive: bool) -> str:
    canon = _canonical_entry_name(name, case_sensitive=case_sensitive)
    return "h" + hashlib.sha256(os.fsencode(canon)).hexdigest()[:16]


def _staged_tmp_name(name: str, *, case_sensitive: bool) -> str:
    """Return the single deterministic staging filename for a planned log."""
    direct = f"{_LOG_ROTATE_TMP_PREFIX}{name}{_LOG_ROTATE_TMP_SUFFIX}"
    if len(os.fsencode(direct)) <= 255:
        return direct
    tag = _staged_tmp_hash_tag(name, case_sensitive=case_sensitive)
    return f"{_LOG_ROTATE_TMP_PREFIX}{tag}{_LOG_ROTATE_TMP_SUFFIX}"


@contextmanager
def _defer_termination_signals():
    """Block/defer SIGTERM and SIGINT across a brief post-swap metadata window."""
    sigmask_fn = getattr(signal, "pthread_sigmask", None)
    signals_to_block = {
        sig
        for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None))
        if sig is not None
    }
    if not signals_to_block:
        yield
        return

    old_handlers: dict[int, object] = {}
    deferred_signals: list[tuple[int, object]] = []
    is_main = threading.current_thread() is threading.main_thread()

    if is_main:

        def _defer_handler(signum: int, frame: object) -> None:
            deferred_signals.append((signum, frame))

        for sig in sorted(signals_to_block):
            prev = signal.getsignal(sig)
            if prev is not None and prev != signal.SIG_IGN:
                old_handlers[sig] = prev
                signal.signal(sig, _defer_handler)

    old_mask = sigmask_fn(signal.SIG_BLOCK, signals_to_block) if sigmask_fn is not None else None
    try:
        yield
    finally:
        for sig, prev in old_handlers.items():
            signal.signal(sig, prev)
        if old_mask is not None and sigmask_fn is not None:
            sigmask_fn(signal.SIG_SETMASK, old_mask)
        for signum, frame in deferred_signals:
            prev = old_handlers.get(signum)
            if callable(prev):
                prev(signum, frame)
            elif prev == signal.SIG_DFL:
                os.kill(os.getpid(), signum)


def _inspect_and_validate_slots(
    dir_fd: int,
    *,
    name: str,
    display_path: Path,
    label: str,
    keep: int,
    expected_uid: int,
    summary: dict[str, list[str]],
    prechecked_slot_stats: dict[int, os.stat_result | OSError | None] | None = None,
    protected_active_inodes: dict[tuple[int, int], Path] | None = None,
) -> tuple[dict[int, str], dict[int, bool], dict[int, tuple[int, int]]] | None:
    """Validate every numbered slot 1..keep inside dir_fd before any mutation."""
    slot_names = {index: f"{name}.{index}" for index in range(1, keep + 1)}
    slot_exists: dict[int, bool] = {}
    slot_inodes: dict[int, tuple[int, int]] = {}
    has_slot_anomaly = False
    for index in range(1, keep + 1):
        slot_name = slot_names[index]
        if prechecked_slot_stats is not None and index in prechecked_slot_stats:
            cached_slot = prechecked_slot_stats[index]
            if cached_slot is None:
                slot_exists[index] = False
                continue
            slot_result: os.stat_result | OSError = cached_slot
        else:
            try:
                slot_result = os.stat(slot_name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                slot_exists[index] = False
                continue
            except OSError as exc:
                slot_result = exc
        if isinstance(slot_result, OSError):
            LOGGER.warning(
                "skipping log %s: unable to inspect archive slot %s: %s",
                display_path,
                display_path.with_name(slot_name),
                slot_result,
            )
            summary["errors"].append(f"{label}: {slot_name}: {slot_result}")
            has_slot_anomaly = True
            continue
        slot_st = slot_result
        if not stat.S_ISREG(slot_st.st_mode):
            kind = _describe_file_type(slot_st.st_mode)
            LOGGER.warning(
                "skipping log %s: non-regular archive slot %s (%s)",
                display_path,
                display_path.with_name(slot_name),
                kind,
            )
            summary["skipped"].append(f"{label}: slot .{index} {kind}")
            has_slot_anomaly = True
            continue
        if slot_st.st_uid != expected_uid:
            LOGGER.warning(
                "skipping log %s: archive slot %s owner mismatch (uid %d != %d)",
                display_path,
                display_path.with_name(slot_name),
                slot_st.st_uid,
                expected_uid,
            )
            summary["skipped"].append(f"{label}: slot .{index} owner mismatch")
            has_slot_anomaly = True
            continue
        slot_inode = (slot_st.st_dev, slot_st.st_ino)
        if protected_active_inodes:
            colliding_active = protected_active_inodes.get(slot_inode)
            if colliding_active is not None:
                LOGGER.warning(
                    "skipping log rotation for colliding paths: %s archive slot .%d shares inode with active log %s",
                    display_path,
                    index,
                    colliding_active,
                )
                summary["skipped"].append(f"{label}: slot .{index} inode collision")
                has_slot_anomaly = True
                continue
        slot_exists[index] = True
        slot_inodes[index] = slot_inode

    if has_slot_anomaly:
        return None
    return slot_names, slot_exists, slot_inodes


def _shift_generations_and_place_slot1(
    dir_fd: int,
    *,
    tmp_name: str,
    slot_names: dict[int, str],
    slot_exists: dict[int, bool],
    keep: int,
) -> None:
    """After an atomic swap, shift older generations and move tmp_name (old active log) to .1."""
    free_slot = next((idx for idx in range(1, keep + 1) if not slot_exists[idx]), None)
    if free_slot is None:
        if slot_exists[keep]:
            with suppress(FileNotFoundError):
                os.unlink(slot_names[keep], dir_fd=dir_fd)
        highest_shift = keep - 1
    else:
        highest_shift = free_slot - 1
    for index in range(highest_shift, 0, -1):
        if slot_exists[index]:
            with suppress(FileNotFoundError):
                os.rename(
                    slot_names[index],
                    slot_names[index + 1],
                    src_dir_fd=dir_fd,
                    dst_dir_fd=dir_fd,
                )
    os.rename(tmp_name, slot_names[1], src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


def _unlink_placeholder_if_unswapped(
    dir_fd: int,
    *,
    name: str,
    tmp_name: str,
    active_id: tuple[int, int],
    placeholder_id: tuple[int, int] | None,
    expected_uid: int,
) -> None:
    """Remove tmp_name only when inode checks on both names prove the swap never committed."""
    if placeholder_id is None:
        return
    try:
        tmp_st = os.stat(tmp_name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return
    if (
        not stat.S_ISREG(tmp_st.st_mode)
        or tmp_st.st_uid != expected_uid
        or (tmp_st.st_dev, tmp_st.st_ino) != placeholder_id
        or tmp_st.st_size != 0
    ):
        return
    try:
        active_st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return
    if (
        not stat.S_ISREG(active_st.st_mode)
        or (active_st.st_dev, active_st.st_ino) != active_id
        or (active_st.st_dev, active_st.st_ino) == placeholder_id
    ):
        return
    with suppress(OSError):
        os.unlink(tmp_name, dir_fd=dir_fd)


def _collect_slot_inodes_from_cache(
    dir_fd: int,
    name: str,
    *,
    keep: int,
    prechecked_slot_stats: dict[int, os.stat_result | OSError | None] | None,
) -> set[tuple[int, int]]:
    if prechecked_slot_stats is None:
        _, slot_inodes = _collect_slot_stats_in_dir(dir_fd, name, keep=keep)
        return set(slot_inodes.values())
    inodes: set[tuple[int, int]] = set()
    for index in range(1, keep + 1):
        slot_res = prechecked_slot_stats.get(index)
        if isinstance(slot_res, os.stat_result) and stat.S_ISREG(slot_res.st_mode):
            inodes.add((slot_res.st_dev, slot_res.st_ino))
    return inodes


def _converge_leftover_temp_in_dir(
    dir_fd: int,
    *,
    name: str,
    tmp_name: str,
    display_path: Path,
    label: str,
    keep: int,
    expected_uid: int,
    summary: dict[str, list[str]],
    prechecked_slot_stats: dict[int, os.stat_result | OSError | None] | None = None,
    protected_active_inodes: dict[tuple[int, int], Path] | None = None,
    protected_slot_inodes: set[tuple[int, int]] | None = None,
) -> tuple[bool, bool]:
    """Converge any leftover deterministic staging file for this planned log via dir_fd.

    Returns (can_proceed_with_active_rotation, did_converge_data).
    """
    try:
        cand_st = os.stat(tmp_name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True, False
    except OSError as exc:
        LOGGER.warning(
            "skipping leftover staging file %s: %s",
            display_path.with_name(tmp_name),
            exc,
        )
        summary["errors"].append(f"{label}: {tmp_name}: {exc}")
        return False, False

    if not stat.S_ISREG(cand_st.st_mode):
        kind = _describe_file_type(cand_st.st_mode)
        LOGGER.warning(
            "skipping non-regular leftover staging file %s (%s)",
            display_path.with_name(tmp_name),
            kind,
        )
        summary["skipped"].append(f"{label}: leftover {tmp_name} {kind}")
        return False, False
    if cand_st.st_uid != expected_uid:
        LOGGER.warning(
            "skipping leftover staging file %s: owner mismatch (uid %d != %d)",
            display_path.with_name(tmp_name),
            cand_st.st_uid,
            expected_uid,
        )
        summary["skipped"].append(f"{label}: leftover {tmp_name} owner mismatch")
        return False, False

    cand_id = (cand_st.st_dev, cand_st.st_ino)
    if protected_active_inodes and cand_id in protected_active_inodes:
        LOGGER.warning(
            "skipping leftover staging file %s: shares inode with active log %s",
            display_path.with_name(tmp_name),
            protected_active_inodes[cand_id],
        )
        summary["skipped"].append(f"{label}: leftover {tmp_name} inode collision")
        return False, False

    if cand_st.st_size == 0:
        existing_slot_inodes = _collect_slot_inodes_from_cache(
            dir_fd,
            name,
            keep=keep,
            prechecked_slot_stats=prechecked_slot_stats,
        )
        blocked_slot_inodes = (
            existing_slot_inodes | protected_slot_inodes
            if protected_slot_inodes
            else existing_slot_inodes
        )
        if cand_id in blocked_slot_inodes:
            LOGGER.warning(
                "skipping leftover staging file %s: shares inode with archive slot",
                display_path.with_name(tmp_name),
            )
            summary["skipped"].append(f"{label}: leftover {tmp_name} slot inode collision")
            return False, False
        try:
            cur = os.stat(tmp_name, dir_fd=dir_fd, follow_symlinks=False)
            if (
                stat.S_ISREG(cur.st_mode)
                and cur.st_uid == expected_uid
                and (cur.st_dev, cur.st_ino) == cand_id
                and cur.st_size == 0
            ):
                os.unlink(tmp_name, dir_fd=dir_fd)
            else:
                LOGGER.warning(
                    "skipping leftover staging file %s: changed before cleanup",
                    display_path.with_name(tmp_name),
                )
                summary["skipped"].append(f"{label}: leftover {tmp_name} changed")
                return False, False
        except FileNotFoundError:
            pass
        except OSError as exc:
            LOGGER.warning(
                "failed to remove empty leftover placeholder %s: %s",
                display_path.with_name(tmp_name),
                exc,
            )
            summary["errors"].append(f"{label}: {tmp_name}: {exc}")
            return False, False
        return True, False

    slot_info = _inspect_and_validate_slots(
        dir_fd,
        name=name,
        display_path=display_path,
        label=label,
        keep=keep,
        expected_uid=expected_uid,
        summary=summary,
        prechecked_slot_stats=prechecked_slot_stats,
        protected_active_inodes=protected_active_inodes,
    )
    if slot_info is None:
        return False, False
    slot_names, slot_exists, slot_inodes = slot_info
    blocked_slot_inodes = (
        set(slot_inodes.values()) | protected_slot_inodes
        if protected_slot_inodes
        else set(slot_inodes.values())
    )
    if cand_id in blocked_slot_inodes:
        LOGGER.warning(
            "skipping leftover log temp %s: shares inode with existing archive slot",
            display_path.with_name(tmp_name),
        )
        summary["skipped"].append(f"{label}: leftover {tmp_name} slot inode collision")
        return False, False
    try:
        with _defer_termination_signals():
            _shift_generations_and_place_slot1(
                dir_fd,
                tmp_name=tmp_name,
                slot_names=slot_names,
                slot_exists=slot_exists,
                keep=keep,
            )
    except OSError as exc:
        LOGGER.warning(
            "failed to converge interrupted rotation %s -> %s.1: %s",
            display_path.with_name(tmp_name),
            display_path,
            exc,
        )
        summary["errors"].append(f"{label}: converge {tmp_name}: {exc}")
        return False, False

    if protected_slot_inodes is not None:
        protected_slot_inodes.add(cand_id)
    LOGGER.info(
        "converged interrupted launchd log rotation %s -> %s.1",
        display_path.with_name(tmp_name),
        name,
    )
    return True, True


def _rotate_single_log_in_dir(
    dir_fd: int,
    *,
    name: str,
    display_path: Path,
    label: str,
    threshold_bytes: int,
    keep: int,
    expected_uid: int,
    summary: dict[str, list[str]],
    case_sensitive: bool | None = None,
    tmp_name: str | None = None,
    active_checked: bool = False,
    prechecked_active_st: os.stat_result | None = None,
    prechecked_slot_stats: dict[int, os.stat_result | OSError | None] | None = None,
    protected_active_inodes: dict[tuple[int, int], Path] | None = None,
    protected_slot_inodes: set[tuple[int, int]] | None = None,
) -> None:
    resolved_case_sensitive = (
        _is_dir_case_sensitive(dir_fd) if case_sensitive is None else case_sensitive
    )
    resolved_tmp_name = (
        _staged_tmp_name(name, case_sensitive=resolved_case_sensitive)
        if tmp_name is None
        else tmp_name
    )

    can_proceed, did_converge = _converge_leftover_temp_in_dir(
        dir_fd,
        name=name,
        tmp_name=resolved_tmp_name,
        display_path=display_path,
        label=label,
        keep=keep,
        expected_uid=expected_uid,
        summary=summary,
        prechecked_slot_stats=prechecked_slot_stats,
        protected_active_inodes=protected_active_inodes,
        protected_slot_inodes=protected_slot_inodes,
    )
    if did_converge:
        prechecked_slot_stats = None
    if not can_proceed:
        return

    if not active_checked and prechecked_active_st is None:
        try:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            if did_converge:
                summary["rotated"].append(label)
            return
        except OSError as exc:
            LOGGER.warning("skipping log %s: %s", display_path, exc)
            summary["errors"].append(f"{label}: {exc}")
            return
    elif prechecked_active_st is None:
        if did_converge:
            summary["rotated"].append(label)
        return
    else:
        st = prechecked_active_st

    if not stat.S_ISREG(st.st_mode):
        kind = _describe_file_type(st.st_mode)
        LOGGER.warning("skipping non-regular log path %s (%s)", display_path, kind)
        summary["skipped"].append(f"{label}: {kind}")
        return
    if st.st_uid != expected_uid:
        LOGGER.warning(
            "skipping log %s: owner mismatch (uid %d != %d)",
            display_path,
            st.st_uid,
            expected_uid,
        )
        summary["skipped"].append(f"{label}: owner mismatch")
        return
    if st.st_size <= threshold_bytes:
        if did_converge:
            summary["rotated"].append(label)
        return

    slot_info = _inspect_and_validate_slots(
        dir_fd,
        name=name,
        display_path=display_path,
        label=label,
        keep=keep,
        expected_uid=expected_uid,
        summary=summary,
        prechecked_slot_stats=prechecked_slot_stats,
        protected_active_inodes=protected_active_inodes,
    )
    if slot_info is None:
        return
    slot_names, slot_exists, _ = slot_info

    try:
        swap_supported = _dir_supports_atomic_swap(dir_fd)
    except OSError as exc:
        LOGGER.warning("failed to rotate log %s: %s", display_path, exc)
        summary["errors"].append(f"{label}: {exc}")
        return
    if not swap_supported:
        LOGGER.warning(
            "skipping log %s: filesystem does not support atomic swap (RENAME_SWAP)",
            display_path,
        )
        summary["skipped"].append(f"{label}: atomic swap unsupported")
        return

    active_id = (st.st_dev, st.st_ino)
    rotated_mode = stat.S_IMODE(st.st_mode) & 0o777
    try:
        tmp_fd = os.open(
            resolved_tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            rotated_mode,
            dir_fd=dir_fd,
        )
    except OSError as exc:
        LOGGER.warning(
            "failed to create empty replacement for log %s; keeping original file: %s",
            display_path,
            exc,
        )
        summary["errors"].append(f"{label}: recreate failed: {exc}")
        return

    placeholder_id: tuple[int, int] | None = None
    tmp_fd_open = True
    completed = False
    try:
        try:
            tmp_st = os.fstat(tmp_fd)
            if (
                not stat.S_ISREG(tmp_st.st_mode)
                or tmp_st.st_uid != expected_uid
                or tmp_st.st_size != 0
            ):
                raise RuntimeError("staged replacement log has unexpected type, owner, or size")
            placeholder_id = (tmp_st.st_dev, tmp_st.st_ino)
            if stat.S_IMODE(tmp_st.st_mode) != rotated_mode:
                os.fchmod(tmp_fd, rotated_mode)
                verified_st = os.fstat(tmp_fd)
                if stat.S_IMODE(verified_st.st_mode) != rotated_mode:
                    raise OSError(
                        errno.EPERM,
                        f"unable to enforce mode {rotated_mode:04o} on staged log replacement",
                    )
        except (OSError, RuntimeError) as exc:
            LOGGER.warning(
                "failed to preserve mode %04o on empty replacement for log %s; keeping original file: %s",
                rotated_mode,
                display_path,
                exc,
            )
            summary["errors"].append(f"{label}: recreate chmod failed: {exc}")
            return
        os.close(tmp_fd)
        tmp_fd_open = False

        with _defer_termination_signals():
            _atomic_swap_in_dir(dir_fd, name, resolved_tmp_name)
            _shift_generations_and_place_slot1(
                dir_fd,
                tmp_name=resolved_tmp_name,
                slot_names=slot_names,
                slot_exists=slot_exists,
                keep=keep,
            )
            completed = True
    except OSError as exc:
        if _is_unsupported_swap_errno(exc.errno):
            LOGGER.warning(
                "skipping log %s: filesystem does not support atomic swap: %s",
                display_path,
                exc,
            )
            summary["skipped"].append(f"{label}: atomic swap unsupported")
        else:
            LOGGER.warning("failed to rotate log %s: %s", display_path, exc)
            summary["errors"].append(f"{label}: {exc}")
        return
    finally:
        if tmp_fd_open:
            if placeholder_id is None:
                with suppress(OSError):
                    fallback_st = os.fstat(tmp_fd)
                    if (
                        stat.S_ISREG(fallback_st.st_mode)
                        and fallback_st.st_uid == expected_uid
                        and fallback_st.st_size == 0
                    ):
                        placeholder_id = (fallback_st.st_dev, fallback_st.st_ino)
            with suppress(OSError):
                os.close(tmp_fd)
        if not completed:
            _unlink_placeholder_if_unswapped(
                dir_fd,
                name=name,
                tmp_name=resolved_tmp_name,
                active_id=active_id,
                placeholder_id=placeholder_id,
                expected_uid=expected_uid,
            )

    summary["rotated"].append(label)
    LOGGER.info(
        "rotated launchd log %s (%d bytes) -> %s.1",
        display_path,
        st.st_size,
        name,
    )


def _build_cutover_plan_entry(
    *,
    dir_fd: int,
    target: PlannedLogTarget,
    label: str,
    dir_id: tuple[int, int],
    case_sensitive: bool,
    keep: int,
    summary: dict[str, list[str]],
) -> _PlanEntry:
    active_st: os.stat_result | None = None
    try:
        active_st = os.stat(target.path.name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        active_st = None
    except OSError as exc:
        LOGGER.warning("skipping log %s: %s", target.path, exc)
        summary["errors"].append(f"{label}: {exc}")
    slot_stats, slot_inodes = _collect_slot_stats_in_dir(dir_fd, target.path.name, keep=keep)
    return _PlanEntry(
        target=target,
        label=label,
        dir_key=dir_id,
        dir_fd=dir_fd,
        case_sensitive=case_sensitive,
        tmp_name=_staged_tmp_name(target.path.name, case_sensitive=case_sensitive),
        active_st=active_st,
        slot_inodes=slot_inodes,
        slot_stats=slot_stats,
    )


def _execute_filtered_rotations(
    entries: Sequence[_PlanEntry],
    *,
    threshold_bytes: int,
    keep: int,
    expected_uid: int,
    summary: dict[str, list[str]],
) -> None:
    filtered_entries = _filter_colliding_log_entries(
        entries,
        keep=keep,
        summary=summary,
    )
    protected_inodes: dict[tuple[int, int], Path] = {}
    protected_slot_inodes: set[tuple[int, int]] = set()
    for entry in entries:
        if entry.active_st is not None and stat.S_ISREG(entry.active_st.st_mode):
            protected_inodes[(entry.active_st.st_dev, entry.active_st.st_ino)] = entry.target.path
        if entry.slot_inodes:
            protected_slot_inodes.update(entry.slot_inodes.values())

    for entry in filtered_entries:
        if entry.dir_fd is None:
            continue
        _rotate_single_log_in_dir(
            entry.dir_fd,
            name=entry.target.path.name,
            tmp_name=entry.tmp_name,
            display_path=entry.target.path,
            label=entry.label,
            threshold_bytes=threshold_bytes,
            keep=keep,
            expected_uid=expected_uid,
            summary=summary,
            case_sensitive=entry.case_sensitive,
            active_checked=True,
            prechecked_active_st=entry.active_st,
            prechecked_slot_stats=entry.slot_stats,
            protected_active_inodes=protected_inodes,
            protected_slot_inodes=protected_slot_inodes,
        )


def _tighten_owned_regular_log_in_dir(dir_fd: int, name: str, *, expected_uid: int) -> bool:
    """Tighten an existing exclusive owned regular product log to `<= 0600` via `O_NOFOLLOW` fd."""
    if name not in KNOWN_LAUNCHD_LOGS:
        return False
    try:
        pre_st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(pre_st.st_mode) or pre_st.st_uid != expected_uid:
        return False
    if pre_st.st_nlink != 1:
        LOGGER.warning(
            "skipping log permission tightening for %s: multiple hard links (nlink=%d)",
            name,
            pre_st.st_nlink,
        )
        return False
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    try:
        file_fd = os.open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    try:
        file_st = os.fstat(file_fd)
        if not stat.S_ISREG(file_st.st_mode) or file_st.st_uid != expected_uid:
            return False
        if (file_st.st_dev, file_st.st_ino) != (pre_st.st_dev, pre_st.st_ino):
            LOGGER.warning(
                "skipping log permission tightening for %s: file identity changed during open",
                name,
            )
            return False
        if file_st.st_nlink != 1:
            LOGGER.warning(
                "skipping log permission tightening for %s: multiple hard links (nlink=%d)",
                name,
                file_st.st_nlink,
            )
            return False
        current = stat.S_IMODE(file_st.st_mode)
        target_mode = current & 0o600
        if current != target_mode:
            os.fchmod(file_fd, target_mode)
            return True
        return False
    finally:
        with suppress(OSError):
            os.close(file_fd)


def ensure_private_log_file(path: Path, *, uid: int | None = None) -> bool:
    """Atomically pre-create a missing log at `0600` and tighten known owned active logs.

    Existing non-product entries, symlinks, hard-linked multi-link inodes (`st_nlink != 1`),
    FIFOs, and foreign-owned files are left untouched. Existing contents are never deleted
    or overwritten.
    """
    expected_uid = os.geteuid() if uid is None else uid
    dir_fd = _open_or_create_dir_nofollow(path.parent, mode=0o700, uid=expected_uid)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        try:
            file_fd = os.open(path.name, flags, 0o600, dir_fd=dir_fd)
        except FileExistsError:
            if path.name in KNOWN_LAUNCHD_LOGS:
                _tighten_owned_regular_log_in_dir(dir_fd, path.name, expected_uid=expected_uid)
            return False
        try:
            file_st = os.fstat(file_fd)
            if (
                stat.S_ISREG(file_st.st_mode)
                and file_st.st_nlink == 1
                and stat.S_IMODE(file_st.st_mode) != 0o600
            ):
                os.fchmod(file_fd, 0o600)
        finally:
            with suppress(OSError):
                os.close(file_fd)
        return True
    finally:
        with suppress(OSError):
            os.close(dir_fd)


def rotate_launchd_logs(
    log_dir: Path | None = None,
    *,
    log_paths: Sequence[Path | PlannedLogTarget] | None = None,
    threshold_bytes: int = DEFAULT_LOG_ROTATE_BYTES,
    keep: int = DEFAULT_LOG_ROTATE_KEEP,
    uid: int | None = None,
) -> dict[str, list[str]]:
    """Rotate oversized launchd-owned logs by rename without reading, compressing or truncating."""
    summary: dict[str, list[str]] = {"rotated": [], "skipped": [], "errors": []}
    if (log_dir is None) == (log_paths is None):
        raise ValueError("specify exactly one of log_dir or log_paths")

    resolved_keep = _resolve_log_rotate_keep(keep)
    if threshold_bytes < 0 or resolved_keep is None:
        target_label = str(log_dir) if log_dir is not None else "plist log paths"
        LOGGER.warning(
            "skipping log rotation for %s: invalid threshold=%d or keep=%d",
            target_label,
            threshold_bytes,
            keep,
        )
        summary["errors"].append("invalid threshold or keep")
        return summary

    expected_uid = os.geteuid() if uid is None else uid
    if log_dir is not None:
        opened = _open_log_dir_fd(
            log_dir,
            expected_uid=expected_uid,
            label="log directory",
            missing_ok=True,
            summary=summary,
            summary_label="log_dir",
        )
        if opened is None:
            return summary
        dir_fd, dir_st = opened
        try:
            dir_id = (dir_st.st_dev, dir_st.st_ino)
            case_sensitive = _is_dir_case_sensitive(dir_fd)
            entries = [
                _build_cutover_plan_entry(
                    dir_fd=dir_fd,
                    target=PlannedLogTarget(
                        path=log_dir / name,
                        dir_dev=dir_st.st_dev,
                        dir_ino=dir_st.st_ino,
                    ),
                    label=name,
                    dir_id=dir_id,
                    case_sensitive=case_sensitive,
                    keep=resolved_keep,
                    summary=summary,
                )
                for name in KNOWN_LAUNCHD_LOGS
            ]
            _execute_filtered_rotations(
                entries,
                threshold_bytes=threshold_bytes,
                keep=resolved_keep,
                expected_uid=expected_uid,
                summary=summary,
            )
        finally:
            os.close(dir_fd)
        return summary

    if log_paths is None:
        return summary

    open_dirs: dict[tuple[int, int], tuple[int, os.stat_result, bool]] = {}
    opened_by_parent: dict[Path, tuple[int, int] | None] = {}
    entries = []
    try:
        for raw_item in log_paths:
            if isinstance(raw_item, PlannedLogTarget):
                target = raw_item
                require_preflight = True
                expected_dir_id = (
                    (target.dir_dev, target.dir_ino)
                    if target.dir_dev is not None and target.dir_ino is not None
                    else None
                )
            else:
                target = PlannedLogTarget(path=raw_item, dir_dev=None, dir_ino=None)
                require_preflight = False
                expected_dir_id = None

            path = target.path
            if not path.name:
                LOGGER.warning("skipping invalid log path %s", path)
                summary["skipped"].append(f"{path}: invalid path")
                continue

            parent = path.parent
            if parent in opened_by_parent:
                dir_id = opened_by_parent[parent]
                if dir_id is None:
                    if not (require_preflight and expected_dir_id is None):
                        summary["skipped"].append(f"{path}: invalid parent directory")
                    continue
                dir_fd, dir_st, case_sensitive = open_dirs[dir_id]
            else:
                opened = _open_log_dir_fd(
                    parent,
                    expected_uid=expected_uid,
                    label="log directory",
                    missing_ok=require_preflight and expected_dir_id is None,
                    summary=summary,
                    summary_label=str(path),
                )
                if opened is None:
                    opened_by_parent[parent] = None
                    continue
                dir_fd, dir_st = opened
                dir_id = (dir_st.st_dev, dir_st.st_ino)
                opened_by_parent[parent] = dir_id
                if dir_id in open_dirs:
                    os.close(dir_fd)
                    dir_fd, dir_st, case_sensitive = open_dirs[dir_id]
                else:
                    case_sensitive = _is_dir_case_sensitive(dir_fd)
                    open_dirs[dir_id] = (dir_fd, dir_st, case_sensitive)

            if require_preflight and expected_dir_id is None:
                LOGGER.warning(
                    "skipping log directory %s: directory did not exist during preflight",
                    parent,
                )
                summary["skipped"].append(f"{path}: missing at preflight")
                continue
            if expected_dir_id is not None and (dir_st.st_dev, dir_st.st_ino) != expected_dir_id:
                LOGGER.warning(
                    "skipping log directory %s: directory identity changed since preflight",
                    parent,
                )
                summary["skipped"].append(f"{path}: directory identity changed")
                continue

            entries.append(
                _build_cutover_plan_entry(
                    dir_fd=dir_fd,
                    target=target,
                    label=str(path),
                    dir_id=dir_id,
                    case_sensitive=case_sensitive,
                    keep=resolved_keep,
                    summary=summary,
                )
            )

        _execute_filtered_rotations(
            entries,
            threshold_bytes=threshold_bytes,
            keep=resolved_keep,
            expected_uid=expected_uid,
            summary=summary,
        )
    finally:
        for dir_fd, _, _ in open_dirs.values():
            os.close(dir_fd)
    return summary


def point_app(app: Path, release: Path) -> None:
    """Replace a symlink, never recursively copy over a running build."""
    if not release.is_dir():
        raise FileNotFoundError(f"retained release is missing: {release}")
    temporary = app.parent / (".app-" + uuid.uuid4().hex)
    try:
        temporary.symlink_to(release, target_is_directory=True)
        temporary.replace(app)
    finally:
        temporary.unlink(missing_ok=True)


def _is_real_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except OSError:
        return False


def _read_deploy_record(path: Path) -> tuple[os.stat_result, dict]:
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("not a regular file")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("invalid deployment record")
    phase, candidate = data.get("phase"), data.get("candidate")
    if not isinstance(phase, str) or phase not in _KNOWN_PHASES:
        raise ValueError("unknown deployment phase")
    if not isinstance(candidate, str) or Path(candidate).name != path.stem:
        raise ValueError("candidate does not match record filename")
    return st, data


def _verify_recovery_target(deployment: Deployment) -> bool:
    service, app, state = deployment.service, deployment.app, deployment.state
    deployments, releases = service / "deployments", service / "releases"
    cand, prev = deployment.candidate, deployment.previous
    active_name: str | None = None
    if app.is_symlink():
        try:
            res = app.resolve(strict=True)
            active_name = res.name if res.parent == releases.resolve() else ""
        except OSError:
            active_name = ""
    try:
        if not _is_real_dir(deployments):
            raise OSError("not a directory")
        deployments_resolved = deployments.resolve(strict=True)
        entries = sorted(deployments.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        raise RuntimeError(f"unreadable deployments directory: {deployments.name}") from exc
    latest = None
    for entry in (p for p in entries if _DEPLOY_RECORD_RE.fullmatch(p.name)):
        try:
            st, data = _read_deploy_record(entry)
            if data.get("retiredRuntimePaths"):
                continue
            lc, lp, ra, rs = map(
                Path, (data["candidate"], data["previous"], data["app"], data["state"])
            )
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise RuntimeError(f"unreadable deployment record: {entry.name}") from exc
        phase = data["phase"]
        if phase not in _CUTOVER_PHASES or (ra, rs) != (app, state):
            continue
        rank = 2 if phase in _IN_PROGRESS_PHASES else int(phase == "rolled-back")
        key = (st.st_mtime_ns, rank, entry.name)
        if latest is None or key > latest[0]:
            latest = (key, phase, deployments_resolved / entry.name, lc, lp)
    if (cand.parent, prev.parent) != (releases, releases) or prev.name == "..":
        raise RuntimeError("retained runtimes must belong to this service")
    in_place = (
        prev.name == f"previous-{cand.name}"
        and not (prev.exists() or prev.is_symlink())
        and _is_real_dir(app)
        and app.resolve() == deployment.active
    )
    if deployment.phase == "preflight-backup":
        target_ok = (
            (active_name == prev.name and _is_real_dir(prev)) if app.is_symlink() else in_place
        )
        latest_ok = latest is None or (
            latest[1] == "healthy"
            and latest[3] == prev
            and latest[0][0] <= deployment.record.lstat().st_mtime_ns
        )
        if not (target_ok and latest_ok):
            raise RuntimeError("preflight-backup record does not apply to this active release")
        LOGGER.info("record stopped before cutover; the previous release is still active")
        return False
    if latest is None:
        raise RuntimeError("recovery target is missing or is not the current rollback target")
    _, l_phase, l_rec, l_cand, l_prev = latest
    matched = (
        l_phase in _IN_PROGRESS_PHASES
        and (active_name is None or active_name in {l_cand.name, l_prev.name})
    ) or (bool(active_name) and l_phase == "healthy" and l_cand.name == active_name)
    target_ok = _is_real_dir(prev) or (deployment.phase in _IN_PROGRESS_PHASES and in_place)
    if not matched or (l_rec, l_cand, l_prev) != (deployment.record, cand, prev) or not target_ok:
        raise RuntimeError("recovery target is missing or is not the current rollback target")
    return True


def _remove_trash_dir(path: Path, timeout: float) -> str:
    if timeout <= 0:
        return "timeout"
    cmd = [sys.executable, "-S", "-c", _RMTREE_SCRIPT, str(path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)  # noqa: S603
    except subprocess.TimeoutExpired:
        LOGGER.warning("release cleanup timed out removing %s; deferring", path.name)
        return "timeout"
    except OSError as exc:
        LOGGER.warning("failed to remove staged release %s: %s", path.name, exc)
        return "error"
    if not proc.returncode:
        return "deleted"
    lines = (proc.stderr or proc.stdout).strip().splitlines()
    detail = lines[-1] if lines else f"exit {proc.returncode}"
    LOGGER.warning("failed to remove staged release %s: %s", path.name, detail)
    return "error"


def cleanup_old_releases(
    releases: Path,
    *,
    app: Path,
    rollback_target: Path | None = None,
    keep: int = DEFAULT_RELEASE_KEEP,
    max_delete: int = DEFAULT_RELEASE_CLEANUP_MAX_DELETE,
    max_errors: int = DEFAULT_RELEASE_CLEANUP_MAX_ERRORS,
    budget_seconds: float = DEFAULT_RELEASE_CLEANUP_BUDGET_SECONDS,
) -> dict[str, int]:
    summary = {"deleted": 0, "skipped": 0, "errors": 0, "deferred": 0}
    if not _is_real_dir(releases):
        if releases.is_symlink() or releases.exists():
            LOGGER.warning("skipping release cleanup: not a real directory: %s", releases)
        return summary
    try:
        active = app.resolve(strict=True)
    except OSError as exc:
        LOGGER.warning("skipping release cleanup: unable to resolve %s: %s", app, exc)
        return summary
    releases_resolved = releases.resolve()
    protected = {active.name} if active.parent == releases_resolved else set()
    if rollback_target is not None and rollback_target.parent.resolve() == releases_resolved:
        protected.add(rollback_target.name)
    deadline, timed_out = time.monotonic() + budget_seconds, False
    trash_dirs, release_dirs = [], []

    def bump_error() -> None:
        summary["errors"] += 1
        if summary["errors"] == max_errors:
            LOGGER.warning("stopping release cleanup: reached error limit (%d)", max_errors)

    def at_limit(rem: float) -> bool:
        if timed_out or rem <= 0:
            return True
        return summary["deleted"] >= max_delete or summary["errors"] >= max_errors

    def remove_staged(path: Path, rem: float) -> bool:
        nonlocal timed_out
        outcome = _remove_trash_dir(path, rem)
        if outcome == "deleted":
            summary["deleted"] += 1
        elif outcome == "timeout":
            timed_out = True
        else:
            bump_error()
        return outcome == "timeout"

    for entry in releases.iterdir():
        if time.monotonic() >= deadline:
            LOGGER.warning("release cleanup timed out scanning %s; deferring", releases.name)
            LOGGER.info("release cleanup: %s", summary)
            return summary
        try:
            st = entry.lstat()
        except OSError as exc:
            LOGGER.warning("skipping release entry %s: %s", entry.name, exc)
            bump_error()
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        if entry.name.startswith(_TRASH_PREFIX) and entry.name not in protected:
            trash_dirs.append(entry)
        elif _RELEASE_DIR_RE.fullmatch(entry.name):
            key = (getattr(st, "st_birthtime", st.st_mtime), st.st_mtime_ns, entry.name)
            release_dirs.append((key, entry))
    for index, trash in enumerate(sorted(trash_dirs, key=lambda p: p.name)):
        rem = deadline - time.monotonic()
        if at_limit(rem) or remove_staged(trash, rem):
            summary["deferred"] += len(trash_dirs) - index
            break
    release_dirs.sort(key=lambda item: item[0])
    if keep > 0:
        protected.update(path.name for _, path in release_dirs[-keep:])
    candidates = [path for _, path in release_dirs if path.name not in protected]
    git = shutil.which("git") if candidates else None
    git_env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(releases_resolved)}
    for index, candidate in enumerate(candidates):
        rem = deadline - time.monotonic()
        if at_limit(rem) or git is None:
            if not at_limit(rem) and git is None:
                LOGGER.warning("skipping release cleanup: git executable not found")
            summary["deferred"] += len(candidates) - index
            break
        cmd = [git, "-C", str(candidate), "status", "--porcelain"]
        try:
            status = subprocess.run(cmd, env=git_env, capture_output=True, text=True, timeout=rem)  # noqa: S603
        except (OSError, subprocess.SubprocessError) as exc:
            LOGGER.warning("skipping release %s: git status failed: %s", candidate.name, exc)
            if isinstance(exc, subprocess.TimeoutExpired):
                summary["deferred"] += len(candidates) - index
                break
            summary["skipped"] += 1
            continue
        if status.returncode != 0 or status.stdout.strip():
            LOGGER.warning("skipping release %s: uncommitted or invalid git tree", candidate.name)
            summary["skipped"] += 1
            continue
        if deadline <= time.monotonic():
            summary["deferred"] += len(candidates) - index
            break
        trash = releases / f"{_TRASH_PREFIX}{candidate.name}"
        try:
            if trash.is_symlink() or trash.exists():
                raise FileExistsError("trash path exists")
            candidate.rename(trash)
        except OSError as exc:
            LOGGER.warning("failed to remove release %s: %s", candidate.name, exc)
            bump_error()
            continue
        if remove_staged(trash, max(0.0, deadline - time.monotonic())):
            summary["deferred"] += len(candidates) - index
            break
    LOGGER.info("release cleanup: %s", summary)
    return summary


class Deployment:
    def __init__(self, target: str, service: Path, app: Path, state: Path):
        self.target, self.service, self.app, self.state = target, service, app, state
        self.environment = {
            **os.environ,
            "TRADING_MAX_SERVICE_ROOT": str(service),
            "TRADING_MAX_APP_ROOT": str(app),
            "TRADING_MAX_STATE_ROOT": str(state),
            "NEXT_TELEMETRY_DISABLED": "1",
        }
        self.environment.pop("VIRTUAL_ENV", None)
        self.environment.pop("PYTHONPATH", None)
        self.uid = os.getuid()
        self.active = app.resolve(strict=True)
        self.releases = service / "releases"
        self.releases.mkdir(parents=True, exist_ok=True)
        self.candidate = Path(tempfile.mkdtemp(prefix=target[:12] + "-", dir=self.releases))
        self.transaction = self.candidate.name
        self.record = service / "deployments" / (self.transaction + ".json")
        self.private = state / "secrets" / "deployment-backups" / self.transaction
        self.env_file = state / "secrets" / "trading_max.env"
        self.agents = Path.home() / "Library" / "LaunchAgents"
        self.previous = (
            self.active if app.is_symlink() else self.releases / ("previous-" + self.transaction)
        )
        self.phase = "preparing"
        self.started_services: list[str] = []
        self.sqlite_runtime: dict[str, object] | None = None
        self.build_info: dict[str, object] | None = None
        self._rotation_plan: tuple[tuple[PlannedLogTarget, ...], int, int] | None = None

    def run(
        self,
        *args: str | Path,
        cwd: Path | None = None,
        capture=False,
        check=True,
        live_stderr=False,
    ):
        return subprocess.run(  # noqa: S603
            [str(a) for a in args],
            cwd=cwd or self.service,
            env=self.environment,
            check=check,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture and not live_stderr else None,
        )

    def save_record(self, phase: str) -> None:
        self.phase = phase
        atomic_write(
            self.record,
            (
                json.dumps(
                    {
                        "phase": phase,
                        "target": self.target,
                        "app": str(self.app),
                        "candidate": str(self.candidate),
                        "previous": str(self.previous),
                        "originalActive": str(self.active),
                        "state": str(self.state),
                        "privateBackup": str(self.private),
                        "loadedServices": self.started_services,
                        "sqlite": getattr(self, "sqlite_runtime", None),
                        "build": getattr(self, "build_info", None),
                    },
                    indent=2,
                )
                + "\n"
            ).encode(),
        )
        LOGGER.info("%s: %s", phase, self.target)

    def validate_sqlite_runtime(self) -> None:
        """Fail closed before cutover if the candidate interpreter links an affected SQLite."""
        policy = _load_sqlite_policy(self.candidate)
        info = policy.check_python_sqlite(
            self.candidate / ".venv/bin/python",
            runner=self.run,
        )
        self.sqlite_runtime = info.to_dict()
        LOGGER.info("verified candidate SQLite %s (%s)", info.version, info.source_id)

    def build(self) -> None:
        if self.run("git", "status", "--porcelain", cwd=self.active, capture=True).stdout.strip():
            raise RuntimeError("production checkout has local changes")
        self.run("git", "merge-base", "--is-ancestor", self.target, "origin/main", cwd=self.active)
        origin = self.run(
            "git", "remote", "get-url", "origin", cwd=self.active, capture=True
        ).stdout.strip()
        self.run("git", "clone", "--no-hardlinks", "--no-checkout", self.active, self.candidate)
        self.run("git", "remote", "set-url", "origin", origin, cwd=self.candidate)
        self.run("git", "checkout", "--detach", self.target, cwd=self.candidate)
        self._stamp_build_info()
        node = pin_node_runtime(
            self.candidate,
            node_source(self.active, self.environment.get("TRADING_MAX_NODE_BINARY")),
            shared=self.service / "toolchains/node-blobs",
        )
        self.environment["PATH"] = str(node.parent) + os.pathsep + self.environment.get("PATH", "")
        self.run("uv", "sync", "--all-packages", "--no-dev", "--frozen", cwd=self.candidate)
        self.validate_sqlite_runtime()
        web = self.candidate / "apps" / "web"
        install_web_dependencies(self.run, web)
        self.run("npm", "run", "build", cwd=web)
        self.run(
            self.candidate / ".venv/bin/python",
            "tools/check_version_consistency.py",
            cwd=self.candidate,
        )
        if not (web / ".next/BUILD_ID").is_file():
            raise RuntimeError("candidate build is incomplete")
        if not (self.active / "apps/web/.next/BUILD_ID").is_file():
            raise RuntimeError("previous web build is unavailable for rollback")
        trim_build_dependencies(self.candidate)
        self.run(
            self.candidate / ".venv/bin/python",
            "tools/share_runtime_dependencies.py",
            "--release",
            self.candidate,
            "--pool",
            self.service / "toolchains/package-blobs",
            cwd=self.candidate,
        )

    def _stamp_build_info(self) -> None:
        version_path = self.candidate / "VERSION"
        version = version_path.read_text(encoding="utf-8").strip() if version_path.is_file() else ""
        rev_result = self.run("git", "rev-parse", "HEAD", cwd=self.candidate, capture=True)
        git_commit = (rev_result.stdout or "").strip() or self.target
        build_time = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        payload = {
            "version": version or None,
            "git_commit": git_commit or None,
            "build_time": build_time,
        }
        atomic_write(
            self.candidate / ".build-info.json",
            (json.dumps(payload, indent=2) + "\n").encode("utf-8"),
            mode=0o644,
        )
        self.build_info = payload
        if version:
            self.environment["TRADING_MAX_BUILD_VERSION"] = version
        if git_commit:
            self.environment["TRADING_MAX_BUILD_COMMIT"] = git_commit
        self.environment["TRADING_MAX_BUILD_TIME"] = build_time

    def validate_sensitive_paths(self) -> None:
        validate_sensitive_paths(self.state, uid=self.uid)

    def tighten_secrets(self) -> None:
        try:
            tighten_secrets_permissions(self.state / "secrets", expected_uid=self.uid)
        except Exception as exc:
            LOGGER.warning("best-effort secrets permission tightening failed: %s", exc)

    def _build_log_rotation_plan(self) -> tuple[tuple[PlannedLogTarget, ...], int, int]:
        threshold = _parse_positive_int_env(
            "TRADING_MAX_LOG_ROTATE_BYTES", DEFAULT_LOG_ROTATE_BYTES
        )
        keep = _parse_positive_int_env(
            "TRADING_MAX_LOG_ROTATE_KEEP",
            DEFAULT_LOG_ROTATE_KEEP,
            max_value=MAX_LOG_ROTATE_KEEP,
        )
        targets = resolve_installed_plist_log_plan(
            self.agents,
            uid=self.uid,
            state_dir=self.state,
            keep=keep,
        )
        return targets, threshold, keep

    def prepare_log_rotation(self) -> None:
        try:
            self._rotation_plan = self._build_log_rotation_plan()
        except Exception as exc:
            LOGGER.warning("best-effort pre-stop log rotation validation failed: %s", exc)
            self._rotation_plan = ((), DEFAULT_LOG_ROTATE_BYTES, DEFAULT_LOG_ROTATE_KEEP)

    def tighten_product_logs(self) -> None:
        """Best-effort tighten existing owned product stream logs to `<= 0600` before rotation."""
        plan = self._rotation_plan
        if plan is None:
            return
        targets, _threshold, _keep = plan
        for target in targets:
            if target.path.name not in KNOWN_LAUNCHD_LOGS or target.dir_dev is None:
                continue
            try:
                opened = _open_log_dir_fd(
                    target.path.parent,
                    expected_uid=self.uid,
                    label="log directory",
                    context=target.path.name,
                    missing_ok=True,
                )
                if opened is None:
                    continue
                dir_fd, dir_st = opened
                try:
                    if (dir_st.st_dev, dir_st.st_ino) != (target.dir_dev, target.dir_ino):
                        continue
                    _tighten_owned_regular_log_in_dir(
                        dir_fd, target.path.name, expected_uid=self.uid
                    )
                finally:
                    os.close(dir_fd)
            except (OSError, RuntimeError) as exc:
                LOGGER.warning(
                    "best-effort product log tightening skipped for %s: %s",
                    target.path.name,
                    type(exc).__name__,
                )

    def rotate_logs(self) -> None:
        try:
            plan = self._rotation_plan
            self._rotation_plan = None
            if plan is None:
                plan = self._build_log_rotation_plan()
            targets, threshold, keep = plan
            if not targets:
                return
            rotate_launchd_logs(
                log_paths=targets,
                threshold_bytes=threshold,
                keep=keep,
                uid=self.uid,
            )
        except Exception as exc:
            LOGGER.warning("best-effort launchd log rotation failed: %s", exc)

    def capture_configuration(self) -> None:
        self.validate_sensitive_paths()
        secrets_fd = _open_or_create_dir_nofollow(self.state / "secrets", mode=0o700, uid=self.uid)
        try:
            backups_fd = _open_child_dir_nofollow(
                secrets_fd, "deployment-backups", create=True, mode=0o700, uid=self.uid
            )
            try:
                tx_fd = _open_child_dir_nofollow(
                    backups_fd, self.transaction, create=True, mode=0o700, uid=self.uid
                )
                try:
                    env_record = _read_regular_file_nofollow(
                        secrets_fd, "trading_max.env", uid=self.uid
                    )
                    if env_record is not None:
                        env_bytes, env_mode = env_record
                        _atomic_write_in_dir(
                            tx_fd,
                            "previous.env",
                            env_bytes,
                            mode=env_mode & 0o600,
                            uid=self.uid,
                        )
                finally:
                    os.close(tx_fd)
            finally:
                os.close(backups_fd)
        finally:
            os.close(secrets_fd)
        try:
            agents_fd = _open_dir_nofollow(self.agents, uid=self.uid)
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"pre-provisioned service is missing: com.engram.trading-max-{SERVICES[0]}"
            ) from exc
        try:
            for service in SERVICES:
                label = f"com.engram.trading-max-{service}"
                plist_name = label + ".plist"
                plist_record = _read_regular_file_nofollow(agents_fd, plist_name, uid=self.uid)
                if plist_record is None:
                    raise RuntimeError(f"pre-provisioned service is missing: {label}")
                plist_bytes, _ = plist_record
                atomic_write(self.private / plist_name, plist_bytes)
                result = self.run(
                    "launchctl", "print", f"gui/{self.uid}/{label}", capture=True, check=False
                )
                if result.returncode == 0:
                    self.started_services.append(service)
        finally:
            os.close(agents_fd)
        if not {"api", "web", "worker"}.issubset(self.started_services):
            raise RuntimeError("API, web and worker must already be provisioned and loaded")
        self.save_record("built")

    def stop(self) -> None:
        for service in (LEGACY_BACKUP_SERVICE, *reversed(SERVICES)):
            domain = f"gui/{self.uid}/com.engram.trading-max-{service}"
            status = self.run("launchctl", "print", domain, capture=True, check=False)
            if status.returncode == 0:
                pid = re.search(r"\bpid = (\d+)", status.stdout)
                self.run("launchctl", "bootout", domain)
                if pid:
                    for _ in range(30):
                        try:
                            os.kill(int(pid[1]), 0)
                        except ProcessLookupError:
                            break
                        time.sleep(1)
                    else:
                        raise RuntimeError(f"service did not stop: {service}")
        legacy_plist = self.agents / f"com.engram.trading-max-{LEGACY_BACKUP_SERVICE}.plist"
        try:
            legacy = legacy_plist.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISREG(legacy.st_mode) and legacy.st_uid == self.uid:
            legacy_plist.unlink()
        else:
            LOGGER.warning("left the legacy backup agent in place: %s", legacy_plist)

    def capture_models(self) -> None:
        capture_llm_settings(self.state / "trading_max.db", self.private / "previous-models.json")

    def activate(self) -> None:
        if not self.app.is_symlink():
            self.app.rename(self.previous)
        point_app(self.app, self.candidate)

    def configure(self) -> None:
        self.run(
            self.candidate / ".venv/bin/python",
            self.candidate / "deploy/macos/configure-host.py",
            "--preserve-credentials",
        )

    def migrate(self) -> None:
        self.run(self.candidate / "deploy/macos/migrate.sh", cwd=self.candidate)
        self.validate_state(self.candidate)

    def validate_state(self, release: Path) -> None:
        self.run(
            release / ".venv/bin/python",
            "-c",
            "from pathlib import Path; from trading_max.infrastructure import SnapshotStore; "
            "import sys; s=SnapshotStore(Path(sys.argv[1])).latest(); "
            "assert s is not None, 'no valid immutable snapshot'; "
            "print('Validated snapshot '+s.manifest.run_id)",
            self.state,
            cwd=release,
        )

    def start(self, *, restore=False) -> None:
        for service in self.started_services:
            name = f"com.engram.trading-max-{service}.plist"
            if restore:
                contents = (self.private / name).read_bytes()
            else:
                data = expand_plist_paths(
                    plistlib.loads((self.candidate / "deploy/macos" / name).read_bytes()),
                    self.service,
                    Path.home(),
                )
                data["EnvironmentVariables"] = {
                    **data.get("EnvironmentVariables", {}),
                    "TRADING_MAX_SERVICE_ROOT": str(self.service),
                    "TRADING_MAX_STATE_ROOT": str(self.state),
                }
                for stream_key in ("StandardOutPath", "StandardErrorPath"):
                    target = _validate_plist_log_target(
                        data.get(stream_key),
                        key=stream_key,
                        plist_name=name,
                        expected_uid=self.uid,
                        state_dir=self.state,
                    )
                    if target is not None:
                        try:
                            ensure_private_log_file(target.path, uid=self.uid)
                        except (OSError, RuntimeError) as exc:
                            LOGGER.warning(
                                "best-effort private log pre-creation skipped for %s: %s",
                                stream_key,
                                type(exc).__name__,
                            )
                contents = plistlib.dumps(data)
            destination = self.agents / name
            atomic_write(destination, contents)
            self.run("launchctl", "bootstrap", f"gui/{self.uid}", destination, cwd=self.app)

    def health(self) -> None:
        for url in ("http://127.0.0.1:8421/ready", "http://127.0.0.1:3413/"):
            for _ in range(30):
                try:
                    with urlopen(url, timeout=5) as response:  # noqa: S310
                        if response.status == 200:
                            if not url.endswith("/ready"):
                                break
                            payload = json.load(response)
                            if isinstance(payload, dict) and payload.get("status") == "ready":
                                break
                except (OSError, URLError, ValueError):
                    pass
                time.sleep(2)
            else:
                raise RuntimeError(f"readiness failed: {url}")
        worker = self.run(
            "launchctl", "print", f"gui/{self.uid}/com.engram.trading-max-worker", capture=True
        )
        if "state = running" not in worker.stdout:
            raise RuntimeError("worker is not running")

    def smoke(self) -> None:
        installed = self.app / "deploy/macos/production-smoke.sh"
        self.run(installed, cwd=self.app)
        if self.phase == "checking":
            final = Path(__file__).with_name("production-smoke.sh")
            if final.read_bytes() != installed.read_bytes():
                self.run(final, cwd=self.app)

    def _try_save_record(self, phase: str) -> bool:
        try:
            self.save_record(phase)
        except OSError as error:
            if error.errno != errno.ENOSPC:
                raise
            LOGGER.error("ENOSPC during %s, keeping last journal entry: %s", phase, self.record)
            return False
        return True

    def _stage_rollback_link(self) -> Path:
        link = self.service / (".app-" + uuid.uuid4().hex)
        link.symlink_to(self.previous, target_is_directory=True)
        return link

    def _restore_pointer(self, link: Path) -> None:
        if not self.previous.exists():
            if self.app.resolve() != self.active:
                raise RuntimeError("previous release is unavailable")
            return
        try:
            link.replace(self.app)
        except OSError as error:
            if error.errno != errno.ENOSPC or not self.app.is_symlink():
                raise
            if self.app.resolve() == self.candidate:
                self.app.unlink()
            raise

    def rollback(self, link: Path | None = None) -> None:
        previous_phase = self.phase
        if link is None:
            self.save_record("rolling-back")
            link = self._stage_rollback_link()
        else:
            self._try_save_record("rolling-back")
        if previous_phase not in {
            "stopping",
            "activating",
            "configuring",
            "migrating",
            "starting",
            "rolling-back",
            "rollback-failed",
        }:
            self.tighten_secrets()
        try:
            self.stop()
        except OSError as error:
            if error.errno == errno.ENOSPC:
                self._restore_pointer(link)
            raise
        else:
            self._restore_pointer(link)
        finally:
            with suppress(OSError):
                link.unlink(missing_ok=True)
        tx_fd = _open_dir_nofollow(self.private, uid=self.uid)
        try:
            saved_env = _read_regular_file_nofollow(tx_fd, "previous.env", uid=self.uid)
        finally:
            os.close(tx_fd)
        if saved_env is not None:
            env_bytes, env_mode = saved_env
            secrets_fd = _open_or_create_dir_nofollow(
                self.state / "secrets", mode=0o700, uid=self.uid
            )
            try:
                _atomic_write_in_dir(
                    secrets_fd,
                    "trading_max.env",
                    env_bytes,
                    mode=env_mode & 0o600,
                    uid=self.uid,
                )
            finally:
                os.close(secrets_fd)
        else:
            try:
                secrets_fd = _open_dir_nofollow(self.state / "secrets", uid=self.uid)
            except FileNotFoundError:
                secrets_fd = -1
            if secrets_fd >= 0:
                try:
                    try:
                        st = os.stat("trading_max.env", dir_fd=secrets_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        st = None
                    if st is not None:
                        _validate_regular_stat(st, str(self.env_file), uid=self.uid)
                        os.unlink("trading_max.env", dir_fd=secrets_fd)
                finally:
                    os.close(secrets_fd)
        restore_llm_settings(self.state / "trading_max.db", self.private / "previous-models.json")
        self.start(restore=True)
        self.health()
        self.smoke()
        self.save_record("rolled-back")

    def cleanup_old_releases(self) -> dict[str, int]:
        parse = _parse_positive_int_env
        n = parse("TRADING_MAX_RELEASE_CLEANUP_MAX_DELETE", DEFAULT_RELEASE_CLEANUP_MAX_DELETE)
        sec = parse(
            "TRADING_MAX_RELEASE_CLEANUP_BUDGET_SECONDS", DEFAULT_RELEASE_CLEANUP_BUDGET_SECONDS
        )
        return cleanup_old_releases(
            self.releases,
            app=self.app,
            rollback_target=self.previous,
            max_delete=n,
            budget_seconds=sec,
        )

    def execute(self) -> None:
        rollback_link = None
        try:
            self.save_record("building")
            self.build()
            self.validate_sensitive_paths()
            self.capture_configuration()
            self.tighten_secrets()
            self.prepare_log_rotation()
            self.tighten_product_logs()
            self.save_record("stopping")
            rollback_link = self._stage_rollback_link()
            self.stop()
            self.rotate_logs()
            self.capture_models()
            self.save_record("activating")
            self.activate()
            self.save_record("configuring")
            self.configure()
            self.save_record("migrating")
            self.migrate()
            self.save_record("starting")
            self.start()
            self.save_record("checking")
            self.health()
            self.smoke()
        except BaseException as error:
            failure = f"{_error_code(error)} during {self.phase}"
            if rollback_link is not None:
                try:
                    self.rollback(rollback_link)
                except BaseException as rollback_error:
                    detail = f"{_error_code(rollback_error)} during {self.phase}"
                    if not self._try_save_record("rollback-failed"):
                        detail += ", ENOSPC during rollback-failed"
                    raise RuntimeError(
                        f"{failure}, rollback failed ({detail}). "
                        f"Free space if needed and use --recover {self.record}"
                    ) from rollback_error
            else:
                self._try_save_record("failed-before-cutover")
            if isinstance(error, OSError) and error.errno == errno.ENOSPC:
                raise RuntimeError(failure) from error
            raise
        with suppress(OSError):
            rollback_link.unlink(missing_ok=True)
        if not self._try_save_record("healthy"):
            raise RuntimeError(
                f"ENOSPC during healthy, new release serving, journal at checking: {self.record}"
            )
        try:
            self.cleanup_old_releases()
        except Exception as exc:
            LOGGER.warning("best-effort release cleanup failed: %s", exc)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="[deploy] %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("target", nargs="?")
    parser.add_argument(
        "--recover", type=Path, help="restore the retained runtime from a deployment record"
    )
    args = parser.parse_args()
    home = Path.home()
    service = Path(
        os.environ.get("TRADING_MAX_SERVICE_ROOT", home / "Services/trading-max")
    ).absolute()
    app = Path(os.environ.get("TRADING_MAX_APP_ROOT", service / "app")).absolute()
    state = Path(
        os.environ.get("TRADING_MAX_STATE_ROOT", home / "Library/Application Support/Trading Max")
    ).absolute()
    if app != service / "app":
        raise SystemExit("app must be the pre-provisioned service-root/app path")
    if bool(args.recover) == bool(args.target):
        parser.error("specify either a protected-main SHA or --recover")
    if args.target and not re.fullmatch(r"[0-9a-f]{40}", args.target):
        parser.error("target must be a full lowercase 40-character commit SHA")
    with deployment_lock(service):

        def interrupted(_signum, _frame):
            raise KeyboardInterrupt("deployment interrupted")

        signal.signal(signal.SIGTERM, interrupted)
        if args.recover:
            deployments_dir = service / "deployments"
            if not _is_real_dir(deployments_dir):
                parser.error(f"unreadable deployments directory: {deployments_dir.name}")
            try:
                deployments_resolved = deployments_dir.resolve(strict=True)
                raw_parent = args.recover.parent.resolve(strict=True)
            except OSError as exc:
                parser.error(f"unreadable deployment record: {args.recover.name}: {exc}")
            if raw_parent != deployments_resolved:
                parser.error("recovery record must belong to this service root")
            if not _DEPLOY_RECORD_RE.fullmatch(args.recover.name):
                parser.error(
                    f"recovery record must be a deployer transaction file: {args.recover.name}"
                )
            record = deployments_resolved / args.recover.name
            try:
                _, data = _read_deploy_record(record)
            except (OSError, ValueError) as exc:
                parser.error(f"unreadable deployment record: {record.name}: {exc}")
            if data.get("retiredRuntimePaths"):
                parser.error(
                    "this recovery record was retired by retention; use a retained rollback record"
                )
            if any(
                not isinstance(data.get(k), str) for k in (*_RECORD_FIELDS, *_RECORD_PATH_FIELDS)
            ) or not isinstance(data.get("loadedServices"), list):
                parser.error(f"unreadable deployment record: {record.name}")
            if data["phase"] not in _RECOVERABLE_PHASES | {"preflight-backup"}:
                parser.error("record has no active cutover to recover")
            if Path(data["app"]) != app or Path(data["state"]) != state:
                parser.error("record paths do not match this host")
            deployment = object.__new__(Deployment)
            deployment.target = data["target"]
            deployment.service, deployment.app, deployment.state = service, app, state
            deployment.record = record
            deployment.active = Path(data["originalActive"])
            deployment.candidate = Path(data["candidate"])
            deployment.previous = Path(data["previous"])
            deployment.private = Path(data["privateBackup"])
            if (
                deployment.candidate.parent != service / "releases"
                or deployment.previous.parent != service / "releases"
                or deployment.previous.name == ".."
            ):
                parser.error("retained runtimes must belong to this service")
            if deployment.private.parent != state / "secrets/deployment-backups":
                parser.error("configuration backup must belong to this state root")
            deployment.env_file = state / "secrets/trading_max.env"
            deployment.agents = home / "Library/LaunchAgents"
            deployment.uid = os.getuid()
            deployment._rotation_plan = None
            loaded = data["loadedServices"]
            if not set(loaded).issubset({*SERVICES, LEGACY_BACKUP_SERVICE}):
                parser.error("record contains unknown services")
            deployment.started_services = [service for service in loaded if service in SERVICES]
            deployment.phase = data["phase"]
            deployment.environment = {
                **os.environ,
                "TRADING_MAX_SERVICE_ROOT": str(service),
                "TRADING_MAX_STATE_ROOT": str(state),
            }
            try:
                if not _verify_recovery_target(deployment):
                    return 0
            except RuntimeError as exc:
                parser.error(str(exc))
            try:
                deployment.rollback()
            except OSError as error:
                if error.errno != errno.ENOSPC:
                    raise
                raise RuntimeError(
                    f"ENOSPC during {deployment.phase}. Free space and retry --recover {record}"
                ) from error
        else:
            deployment = Deployment(args.target, service, app, state)
            try:
                deployment.execute()
            except RuntimeError as error:
                if type(error).__name__ in {"SqliteGateError", "SqliteProbeError"}:
                    LOGGER.error("%s", error)
                    return 1
                raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
