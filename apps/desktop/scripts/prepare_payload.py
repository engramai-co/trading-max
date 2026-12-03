"""Bundle existing runtimes and locked product code; no runtime downloads."""
# These are developer-supplied build tool paths, always executed without a shell.
# ruff: noqa: S603, S607

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from verify_distribution import MINIMUM_MACOS

ROOT = Path(__file__).resolve().parents[3]
DESKTOP = ROOT / "apps/desktop"
if str(ROOT / "backend/src") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend/src"))

from trading_max.infrastructure.sqlite_version import (  # noqa: E402 - repo root resolved above
    SqliteGateError,
    SqliteRuntimeInfo,
    check_python_sqlite,
)

# Audited _pi lockfile: @google/genai@2.21.0 (no-op preinstall echo) and
# protobufjs@7.6.6 (stderr version-scheme warning postinstall) need no install scripts.
PI_NPM_REBUILD_ALLOWLIST: tuple[str, ...] = ()


def run(*args, cwd=ROOT, env=None):
    subprocess.run([str(arg) for arg in args], cwd=cwd, env=env, check=True)


def install_python_dependencies(python: Path, site: Path, requirements: Path) -> None:
    # Select wheels for the supported destination, never the build Mac's newer OS.
    # Source builds could silently reintroduce host-only dependencies.
    run(
        "uv",
        "pip",
        "install",
        "--python",
        python,
        "--target",
        site,
        "--python-platform",
        "aarch64-apple-darwin",
        "--only-binary",
        ":all:",
        "--require-hashes",
        "--no-compile-bytecode",
        "-r",
        requirements,
        env={**os.environ, "MACOSX_DEPLOYMENT_TARGET": MINIMUM_MACOS},
    )


def install_pi_dependencies(npm: Path, device_login: Path) -> None:
    """Install _pi OAuth runtime dependencies with scripts disabled and explicit allowlist."""
    run(
        npm,
        "ci",
        "--omit=dev",
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
        cwd=device_login,
    )
    if PI_NPM_REBUILD_ALLOWLIST:
        sys.stdout.write(
            "npm install policy [_pi]: rebuilding allowlisted packages: "
            + ", ".join(PI_NPM_REBUILD_ALLOWLIST)
            + "\n"
        )
        sys.stdout.flush()
        run(npm, "rebuild", "--foreground-scripts", *PI_NPM_REBUILD_ALLOWLIST, cwd=device_login)
    else:
        sys.stdout.write(
            "npm install policy [_pi]: --omit=dev --ignore-scripts; "
            "rebuild allowlist: none (empty allowlist)\n"
        )
        sys.stdout.flush()


def configure_desktop_web(web: Path) -> None:
    """Keep the signed install immutable, including Next fetch/image caches."""
    entry = web / "server.js"
    source = entry.read_text()
    anchor = "process.env.__NEXT_PRIVATE_STANDALONE_CONFIG = JSON.stringify(nextConfig)"
    if source.count(anchor) != 1:
        raise RuntimeError("Unsupported Next standalone entry; cache policy was not applied")
    entry.write_text(
        source.replace(
            anchor,
            "// Desktop preview: bounded memory cache only; never write into the signed app.\n"
            "nextConfig.experimental.isrFlushToDisk = false\n"
            "nextConfig.images.maximumDiskCacheSize = 0\n" + anchor,
        )
    )
    # Builds must not carry caches from an earlier local preview session.
    shutil.rmtree(web / ".next/cache", ignore_errors=True)


def validate_payload_python_sqlite(python_executable: Path) -> SqliteRuntimeInfo:
    """Reject affected or unparsable SQLite interpreters with one clear line."""
    try:
        return check_python_sqlite(python_executable)
    except SqliteGateError as exc:
        raise SystemExit(str(exc)) from None


def _build_staged_payload(args: argparse.Namespace, staged: Path) -> None:
    """Copy, build, and re-probe the desktop runtime inside a temporary staging directory."""
    (staged / ".build-payload").write_text("generated desktop runtime payload\n")
    shutil.copytree(
        args.python_home,
        staged / "python",
        symlinks=True,
        ignore=shutil.ignore_patterns(
            "__pycache__",
            "*.pyc",
            "*.a",
            "test",
            "tests",
            "idlelib",
            "tkinter",
            "turtledemo",
            "ensurepip",
        ),
    )
    shutil.copy2(args.node, staged / "node")
    node_license = args.node.resolve().parents[1] / "LICENSE"
    if not node_license.is_file():
        raise SystemExit("The Node distribution's LICENSE file is required")
    shutil.copy2(node_license, staged / "NODE-LICENSE.txt")
    requirements = staged / "runtime-requirements.txt"
    run(
        "uv",
        "export",
        "--all-packages",
        "--no-dev",
        "--no-emit-workspace",
        "--frozen",
        "--output-file",
        requirements,
    )
    site = staged / "python/lib/python3.12/site-packages"
    install_python_dependencies(staged / "python/bin/python3.12", site, requirements)
    for source, target in [
        (ROOT / "backend/src/trading_max", staged / "code/backend/src/trading_max"),
        (ROOT / "backend/migrations", staged / "code/backend/migrations"),
        (ROOT / "services/api/trading_max_api", staged / "code/services/api/trading_max_api"),
    ]:
        shutil.copytree(
            source,
            target,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "node_modules", "test"),
        )
    # Model inference ships in the Python runtime. Node only handles device login.
    device_login = staged / "code/backend/src/trading_max/synthesis/_pi"
    install_pi_dependencies(args.node.with_name("npm"), device_login)
    shutil.copy2(ROOT / "services/__init__.py", staged / "code/services/__init__.py")
    shutil.copy2(ROOT / "services/api/__init__.py", staged / "code/services/api/__init__.py")
    shutil.copy2(ROOT / "VERSION", staged / "code/VERSION")
    shutil.copy2(ROOT / "LICENSE", staged / "LICENSE")
    shutil.copy2(DESKTOP / "scripts/supervisor.py", staged / "supervisor.py")
    shutil.copy2(DESKTOP / "scripts/preview_data.py", staged / "preview_data.py")
    shutil.copy2(DESKTOP / "scripts/node-launcher.cjs", staged / "node-launcher.cjs")
    web = ROOT / "apps/web/.next/standalone"
    if not (web / "server.js").is_file():
        raise SystemExit("Build apps/web before preparing the desktop payload")
    shutil.copytree(
        web,
        staged / "web",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("*.map", ".DS_Store"),
    )
    configure_desktop_web(staged / "web")
    seed = staged / "seed"
    run(sys.executable, DESKTOP / "scripts/build_seed.py", seed)
    sqlite_runtime = validate_payload_python_sqlite(staged / "python/bin/python3.12")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    build_time = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    info = {
        "product_version": (ROOT / "VERSION").read_text().strip(),
        "source_revision": revision,
        "build_time": build_time,
        "runtime": "Tauri/WKWebView + Node 22 + Python 3.12",
        "data": "isolated synthetic demo or explicitly selected local workspace",
        "node_sha256": hashlib.sha256(args.node.read_bytes()).hexdigest(),
        "python_version": subprocess.check_output(
            [str(staged / "python/bin/python3.12"), "--version"], text=True
        ).strip(),
        "sqlite_version": sqlite_runtime.version,
        "sqlite_source_id": sqlite_runtime.source_id,
        "sqlite": sqlite_runtime.to_dict(),
        "minimum_macos": MINIMUM_MACOS,
    }
    (staged / "build-info.json").write_text(json.dumps(info, indent=2) + "\n")


def _swap_staged_payload(staged: Path, payload: Path, backup: Path) -> None:
    """Install the validated staged payload with rollback to the previous directory on error."""
    moved_old = False
    try:
        if payload.exists():
            payload.rename(backup)
            moved_old = True
        staged.rename(payload)
    except BaseException:
        if moved_old and backup.exists() and not payload.exists():
            backup.rename(payload)
        raise


@contextmanager
def _payload_lock(payload: Path):
    """Hold an exclusive non-blocking process lock tied to the target payload path."""
    if payload.is_symlink():
        raise SystemExit("Refusing to replace a symlink payload directory")
    lock_parent = payload.parent
    lock_parent.mkdir(parents=True, exist_ok=True)
    lock_path = lock_parent.resolve() / f".{payload.name}.lock"
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        if lock_path.is_symlink():
            raise SystemExit(f"Refusing to use symlink payload lock: {lock_path}") from exc
        raise
    lock_file = os.fdopen(fd, "a+")
    locked = False
    try:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError:
            raise SystemExit(
                f"Another desktop payload build is already in progress for {payload}"
            ) from None
        yield
    finally:
        try:
            if locked:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            lock_file.close()


def _recover_interrupted_payload_locked(desktop: Path, payload: Path) -> bool:
    """Restore an old payload left in previous-payload while holding the payload lock."""
    if payload.is_symlink():
        raise SystemExit("Refusing to replace a symlink payload directory")
    staging_dirs = sorted(
        path
        for path in desktop.glob(".payload-staging-*")
        if not path.is_symlink() and path.is_dir()
    )
    backups = [
        staging_dir / "previous-payload"
        for staging_dir in staging_dirs
        if (staging_dir / "previous-payload").is_dir()
        and not (staging_dir / "previous-payload").is_symlink()
    ]
    payload_empty = payload.is_dir() and not any(payload.iterdir())
    recovered = False
    if not payload.exists() or payload_empty:
        if len(backups) > 1:
            locations = ", ".join(str(path) for path in backups)
            raise SystemExit(
                "Multiple interrupted previous-payload directories exist; "
                f"recover manually before rebuilding: {locations}"
            )
        if len(backups) == 1:
            backup = backups[0]
            marker = backup / ".build-payload"
            if any(backup.iterdir()) and not marker.exists():
                raise SystemExit(
                    f"Refusing to restore unmarked previous-payload directory: {backup}"
                )
            if marker.exists() or not payload.exists():
                backup.rename(payload)
                recovered = True
                sys.stdout.write(
                    f"Recovered interrupted desktop payload from {backup} to {payload}\n"
                )
                sys.stdout.flush()

    payload_installed = (
        payload.is_dir() and not payload.is_symlink() and (payload / ".build-payload").exists()
    )
    payload_clean_empty = (
        payload.is_dir()
        and not payload.is_symlink()
        and not any(payload.iterdir())
        and not any(
            (staging_dir / "previous-payload").exists()
            or (staging_dir / "previous-payload").is_symlink()
            for staging_dir in staging_dirs
        )
    )
    for staging_dir in staging_dirs:
        backup = staging_dir / "previous-payload"
        backup_missing = not backup.exists() and not backup.is_symlink()
        backup_empty_dir = backup.is_dir() and not backup.is_symlink() and not any(backup.iterdir())
        if (
            payload_installed
            or payload_clean_empty
            or backup_missing
            or (payload_empty and backup_empty_dir)
        ):
            shutil.rmtree(staging_dir, ignore_errors=True)
    return recovered


def recover_interrupted_payload(desktop: Path, payload: Path) -> bool:
    """Restore an old payload left in previous-payload if an earlier swap was interrupted."""
    if not desktop.is_dir():
        return False
    with _payload_lock(payload):
        return _recover_interrupted_payload_locked(desktop, payload)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python-home", type=Path, required=True)
    parser.add_argument("--node", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise SystemExit("This preview currently targets Apple Silicon macOS only")
    if not subprocess.check_output([str(args.node), "--version"], text=True).startswith("v22."):
        raise SystemExit("Use the project's supported Node 22 runtime")
    if not subprocess.check_output(
        [str(args.python_home / "bin/python3.12"), "--version"], text=True
    ).startswith("Python 3.12."):
        raise SystemExit("Use a standalone Python 3.12 runtime")
    payload = DESKTOP / "payload"
    with _payload_lock(payload):
        _recover_interrupted_payload_locked(DESKTOP, payload)
        validate_payload_python_sqlite(args.python_home / "bin/python3.12")
        run(sys.executable, ROOT / "tools/check_version_consistency.py")
        if payload.is_symlink():
            raise SystemExit("Refusing to replace a symlink payload directory")
        if payload.exists():
            if not payload.is_dir():
                raise SystemExit("Refusing to replace a non-directory payload path")
            marker = payload / ".build-payload"
            if any(payload.iterdir()) and not marker.exists():
                raise SystemExit("Refusing to replace an unmarked payload directory")
        staging_root = Path(tempfile.mkdtemp(prefix=".payload-staging-", dir=DESKTOP))
        staged = staging_root / "payload"
        staged.mkdir()
        backup = staging_root / "previous-payload"
        try:
            _build_staged_payload(args, staged)
            _swap_staged_payload(staged, payload, backup)
        finally:
            if payload.exists() or not backup.exists():
                shutil.rmtree(staging_root, ignore_errors=True)


if __name__ == "__main__":
    main()
