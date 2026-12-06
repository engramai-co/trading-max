#!/usr/bin/env python3
"""Install the current checkout as a per-user macOS launchd service."""

from __future__ import annotations

import argparse
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

LABEL_PREFIX = "com.engram.trading-max.local"
# Installers up to 1.97.15 also added a nightly backup agent. Backups were removed.
LEGACY_SERVICES = ("backup",)
KNOWN_LOCAL_LOGS = frozenset(
    f"{LABEL_PREFIX}.{service}.{stream}.log"
    for service in ("api", "worker", "web")
    for stream in ("out", "err")
)


def _plist(
    *,
    label: str,
    program: Path,
    state_root: Path,
    log_root: Path,
    environment: dict[str, str],
    keep_alive: bool = False,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "Label": label,
        "ProgramArguments": [str(program)],
        "EnvironmentVariables": {
            "TRADING_MAX_STATE_ROOT": str(state_root),
            **environment,
        },
        "WorkingDirectory": str(program.parents[2]),
        "Umask": 0o077,
        "StandardOutPath": str(log_root / f"{label}.out.log"),
        "StandardErrorPath": str(log_root / f"{label}.err.log"),
        "ProcessType": "Interactive",
    }
    if keep_alive:
        payload["RunAtLoad"] = True
        payload["KeepAlive"] = {"SuccessfulExit": False}
        payload["ThrottleInterval"] = 10
    return payload


def _run(*arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed system commands and arguments
        list(arguments),
        check=check,
        capture_output=True,
        text=True,
    )


def _ensure_private_log_file(path: Path) -> None:
    """Pre-create a missing LaunchAgent log at `0600` and tighten exclusive owned local logs."""
    expected_uid = os.geteuid()
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(path.parent, dir_flags)
    except OSError:
        return
    try:
        dir_st = os.fstat(dir_fd)
        if not stat.S_ISDIR(dir_st.st_mode) or dir_st.st_uid != expected_uid:
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path.name, flags, 0o600, dir_fd=dir_fd)
        except FileExistsError:
            if path.name not in KNOWN_LOCAL_LOGS:
                return
            try:
                pre_st = os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                return
            if not stat.S_ISREG(pre_st.st_mode) or pre_st.st_uid != expected_uid:
                return
            if pre_st.st_nlink != 1:
                print(
                    f"Skipping log permission tightening for {path.name}: "
                    f"multiple hard links (nlink={pre_st.st_nlink})",
                    file=sys.stderr,
                )
                return
            read_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            try:
                existing_fd = os.open(path.name, read_flags, dir_fd=dir_fd)
            except OSError:
                return
            try:
                existing_st = os.fstat(existing_fd)
                if not stat.S_ISREG(existing_st.st_mode) or existing_st.st_uid != expected_uid:
                    return
                if (existing_st.st_dev, existing_st.st_ino) != (pre_st.st_dev, pre_st.st_ino):
                    print(
                        f"Skipping log permission tightening for {path.name}: "
                        "file identity changed during open",
                        file=sys.stderr,
                    )
                    return
                if existing_st.st_nlink != 1:
                    print(
                        f"Skipping log permission tightening for {path.name}: "
                        f"multiple hard links (nlink={existing_st.st_nlink})",
                        file=sys.stderr,
                    )
                    return
                current = stat.S_IMODE(existing_st.st_mode)
                target_mode = current & 0o600
                if current != target_mode:
                    os.fchmod(existing_fd, target_mode)
            finally:
                with suppress(OSError):
                    os.close(existing_fd)
            return
        try:
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and stat.S_IMODE(st.st_mode) != 0o600:
                os.fchmod(fd, 0o600)
        finally:
            with suppress(OSError):
                os.close(fd)
    finally:
        with suppress(OSError):
            os.close(dir_fd)


def _remove_agent(agents: Path, name: str) -> None:
    label = f"{LABEL_PREFIX}.{name}"
    target = f"gui/{os.getuid()}/{label}"
    if _run("/bin/launchctl", "print", target, check=False).returncode == 0:
        _run("/bin/launchctl", "bootout", target)
    (agents / f"{label}.plist").unlink(missing_ok=True)


def install(app_root: Path, state_root: Path) -> None:
    app_root = app_root.expanduser().resolve()
    state_root = state_root.expanduser().resolve()
    checkout = _run("git", "-C", str(app_root), "rev-parse", "--show-toplevel", check=False)
    if checkout.returncode or Path(checkout.stdout.strip()).resolve() != app_root:
        raise ValueError(f"not a Git checkout: {app_root}")
    if not (state_root / "secrets" / "trading_max.env").is_file():
        raise ValueError("state root is not initialized; run trading-max setup first")
    web_build = app_root / "apps" / "web" / ".next"
    if not (web_build / "BUILD_ID").is_file() or not (web_build / "standalone/server.js").is_file():
        raise ValueError("web build is missing; run npm --prefix apps/web run build")
    node = Path(
        os.environ.get("TRADING_MAX_NODE_BINARY") or shutil.which("node") or ""
    ).expanduser()
    if not node.is_file() or not os.access(node, os.X_OK):
        raise ValueError("Node.js 22 is required; set TRADING_MAX_NODE_BINARY")
    node = node.resolve()
    version = _run(str(node), "--version").stdout.strip()
    if not re.fullmatch(r"v22\.\d+\.\d+", version):
        raise ValueError(f"Node.js 22 is required; found {version}")

    agents = Path.home() / "Library" / "LaunchAgents"
    log_root = Path.home() / "Library" / "Logs" / "Trading Max"
    agents.mkdir(parents=True, exist_ok=True)
    log_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    environment = {
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        "TRADING_MAX_NODE_BINARY": str(node),
    }
    definitions = {
        "api": _plist(
            label=f"{LABEL_PREFIX}.api",
            program=app_root / "deploy/local/run-api.sh",
            state_root=state_root,
            log_root=log_root,
            environment=environment,
            keep_alive=True,
        ),
        "worker": _plist(
            label=f"{LABEL_PREFIX}.worker",
            program=app_root / "deploy/local/run-worker.sh",
            state_root=state_root,
            log_root=log_root,
            environment=environment,
            keep_alive=True,
        ),
        "web": _plist(
            label=f"{LABEL_PREFIX}.web",
            program=app_root / "deploy/local/run-web.sh",
            state_root=state_root,
            log_root=log_root,
            environment=environment,
            keep_alive=True,
        ),
    }
    for name in LEGACY_SERVICES:
        _remove_agent(agents, name)
    domain = f"gui/{os.getuid()}"
    for name, payload in definitions.items():
        path = agents / f"{LABEL_PREFIX}.{name}.plist"
        target = f"{domain}/{LABEL_PREFIX}.{name}"
        _run("/bin/launchctl", "bootout", target, check=False)
        with path.open("wb") as stream:
            plistlib.dump(payload, stream, sort_keys=True)
        path.chmod(0o600)
        for stream_key in ("StandardOutPath", "StandardErrorPath"):
            stream_path = payload.get(stream_key)
            if isinstance(stream_path, str):
                _ensure_private_log_file(Path(stream_path))
        _run("/bin/launchctl", "bootstrap", domain, str(path))
        _run("/bin/launchctl", "kickstart", "-k", target)


def uninstall() -> None:
    agents = Path.home() / "Library" / "LaunchAgents"
    for name in ("api", "worker", "web", *LEGACY_SERVICES):
        _remove_agent(agents, name)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("install", "uninstall"))
    parser.add_argument("--app-root", type=Path, default=Path(__file__).parents[2])
    parser.add_argument(
        "--state-root",
        type=Path,
        default=Path.home() / "Library/Application Support/Trading Max",
    )
    args = parser.parse_args()
    if args.command == "install":
        install(args.app_root, args.state_root)
        print("Trading Max local services installed")
    else:
        uninstall()
        print("Trading Max local services removed. State was preserved")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
