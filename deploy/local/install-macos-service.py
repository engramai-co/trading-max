#!/usr/bin/env python3
"""Install the current checkout as a per-user macOS launchd service."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path

LABEL_PREFIX = "com.engram.trading-max.local"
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
    return subprocess.run(  # noqa: S603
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


def _launchctl() -> str:
    return os.environ.get("TRADING_MAX_LAUNCHCTL") or "/bin/launchctl"


def _remove_agent(agents: Path, name: str) -> None:
    label = f"{LABEL_PREFIX}.{name}"
    target = f"gui/{os.getuid()}/{label}"
    launchctl = _launchctl()
    if _run(launchctl, "print", target, check=False).returncode == 0:
        _run(launchctl, "bootout", target)
    (agents / f"{label}.plist").unlink(missing_ok=True)


@contextlib.contextmanager
def _hold_upgrade_locks(app_root: Path, state_root: Path) -> Iterator[None]:
    """Hold checkout and external/runtime state locks across installation writes."""
    tx_token = os.environ.get("TRADING_MAX_UPGRADE_TX_TOKEN", "").strip()
    git_dir_res = _run("git", "-C", str(app_root), "rev-parse", "--git-dir", check=False)
    git_dir: Path | None = None
    if git_dir_res.returncode == 0 and git_dir_res.stdout.strip():
        raw = Path(git_dir_res.stdout.strip())
        git_dir = (raw if raw.is_absolute() else (app_root / raw)).resolve(strict=False)

    ext_lock = state_root.parent / f".{state_root.name}.trading-max-upgrade.lock"
    restore_intent = state_root.parent / f".{state_root.name}.trading-max-restore.json"
    locks: list[Path] = []
    if git_dir is not None:
        locks.append(git_dir / "trading-max-upgrade.lock")
    locks.append(ext_lock)
    runtime_dir = state_root / "runtime"
    if state_root.is_dir() and not state_root.is_symlink():
        runtime_dir.mkdir(mode=0o700, exist_ok=True)
        locks.append(runtime_dir / "upgrade.lock")

    journals = ([git_dir / "trading-max-upgrade-journal.json"] if git_dir else []) + [
        runtime_dir / "upgrade-journal.json"
    ]
    open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    held_fds: list[int] = []
    try:
        for lock_path in locks:
            if lock_path.is_symlink():
                raise ValueError(f"refusing symlinked upgrade lock file: {lock_path}")
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(lock_path, open_flags, 0o600)
            os.fchmod(fd, 0o600)
            os.set_inheritable(fd, False)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                os.lseek(fd, 0, os.SEEK_SET)
                raw = os.read(fd, 4096).decode("utf-8", errors="replace").strip()
                os.close(fd)
                holder_token = ""
                with contextlib.suppress(ValueError):
                    holder_token = str(json.loads(raw).get("tx_token") or "").strip()
                if not (tx_token and holder_token and tx_token == holder_token):
                    raise ValueError(
                        f"an upgrade or service installation is already in progress ({lock_path}); wait for it to finish"
                    ) from exc
                continue
            payload = (
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "role": "install-macos-service",
                        "app_root": str(app_root),
                        "state_root": str(state_root),
                        "tx_token": tx_token,
                    }
                ).encode("utf-8")
                + b"\n"
            )
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, payload)
            os.fsync(fd)
            held_fds.append(fd)

        if restore_intent.exists() or restore_intent.is_symlink():
            intent_token = ""
            if restore_intent.is_file() and not restore_intent.is_symlink():
                with contextlib.suppress(OSError, ValueError):
                    intent_token = str(
                        json.loads(restore_intent.read_text(encoding="utf-8")).get("tx_token") or ""
                    ).strip()
            if not (tx_token and intent_token and tx_token == intent_token):
                raise ValueError(
                    f"an upgrade backup restore swap is unfinished ({restore_intent}); "
                    "run deploy/local/upgrade.sh --restore-backup first"
                )

        for journal_path in journals:
            if not journal_path.is_file():
                continue
            try:
                data = json.loads(journal_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValueError(f"unreadable upgrade journal at {journal_path}") from exc
            phase = data.get("phase")
            if phase in {"completed", "rolled_back", "restored"}:
                continue
            journal_token = str(data.get("tx_token") or "").strip()
            if tx_token and journal_token and tx_token == journal_token:
                continue
            raise ValueError(
                f"upgrade journal is unfinished or blocked (phase={phase}, {journal_path}); "
                "run deploy/local/upgrade.sh --recover or --restore-backup first"
            )
        yield
    finally:
        for fd in reversed(held_fds):
            with contextlib.suppress(OSError):
                os.close(fd)


def install(app_root: Path, state_root: Path) -> None:
    app_root = app_root.expanduser().resolve()
    state_root = state_root.expanduser().resolve()
    checkout = _run("git", "-C", str(app_root), "rev-parse", "--show-toplevel", check=False)
    if checkout.returncode or Path(checkout.stdout.strip()).resolve() != app_root:
        raise ValueError(f"not a Git checkout: {app_root}")
    if not (state_root / "secrets" / "trading_max.env").is_file():
        raise ValueError("state root is not initialized; run trading-max setup first")
    with _hold_upgrade_locks(app_root, state_root):
        agents = Path.home() / "Library" / "LaunchAgents"
        _verify_agents_ownership(agents, app_root, state_root)
        web_build = app_root / "apps" / "web" / ".next"
        if (
            not (web_build / "BUILD_ID").is_file()
            or not (web_build / "standalone/server.js").is_file()
        ):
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
        launchctl = _launchctl()
        for name, payload in definitions.items():
            path = agents / f"{LABEL_PREFIX}.{name}.plist"
            target = f"{domain}/{LABEL_PREFIX}.{name}"
            _run(launchctl, "bootout", target, check=False)
            with path.open("wb") as stream:
                plistlib.dump(payload, stream, sort_keys=True)
            path.chmod(0o600)
            for stream_key in ("StandardOutPath", "StandardErrorPath"):
                stream_path = payload.get(stream_key)
                if isinstance(stream_path, str):
                    _ensure_private_log_file(Path(stream_path))
            _run(launchctl, "bootstrap", domain, str(path))
            _run(launchctl, "kickstart", "-k", target)


ALLOWED_LOCAL_SCRIPTS = (
    "deploy/local/start.sh",
    "deploy/local/run-api.sh",
    "deploy/local/run-worker.sh",
    "deploy/local/run-web.sh",
)


def _plist_program_script(prog_args: list[object]) -> Path | None:
    if not prog_args or not isinstance(prog_args[0], str):
        return None
    first = prog_args[0].strip()
    if not first:
        return None
    first_name = Path(first).name
    if first_name in {"sh", "bash", "zsh", "dash", "ash"}:
        for arg in prog_args[1:]:
            if isinstance(arg, str) and arg.strip() and not arg.startswith("-"):
                return Path(arg.strip()).expanduser().resolve(strict=False)
        return None
    return Path(first).expanduser().resolve(strict=False)


def _allowed_web_standalone_dir(app_root: Path) -> Path | None:
    current = app_root
    for part in ("apps", "web", ".next", "standalone"):
        current = current / part
        if current.is_symlink():
            return None
    resolved = current.resolve(strict=False)
    if app_root not in resolved.parents:
        return None
    return resolved


def _is_node_exe(exe: str, expected_node: str | None = None) -> bool:
    if not exe:
        return False
    if expected_node:
        exp = Path(expected_node).expanduser()
        if exe == expected_node or exe == str(exp) or (exe == "node" and exp.name == "node"):
            return True
        if exe.startswith("/"):
            cand = Path(exe)
            try:
                return (
                    cand.is_file()
                    and os.access(cand, os.X_OK)
                    and cand.resolve(strict=False) == exp.resolve(strict=False)
                )
            except OSError:
                return False
        return False
    if exe == "node":
        return True
    if not exe.startswith("/") or Path(exe).name != "node":
        return False
    if not any(ch.isspace() for ch in exe):
        return True
    cand = Path(exe)
    try:
        return cand.is_file() and os.access(cand, os.X_OK)
    except OSError:
        return False


def _web_server_root(
    raw_args: str,
    *,
    expected_node: str | None = None,
    allow_trailing: bool = False,
) -> Path | None:
    text = raw_args.strip()
    suffix = r"(?:\s|$)" if allow_trailing else r"$"
    match = re.search(rf"/apps/web/\.next/standalone/server\.js{suffix}", text)
    if not match:
        return None
    before = text[: match.start()]
    for sep in re.finditer(r"\s+(?=/)", before):
        exe = before[: sep.start()].rstrip()
        if _is_node_exe(exe, expected_node):
            return Path(before[sep.end() :])
    return None


def _is_web_standalone_process(
    pargs: str,
    app_root: Path,
    standalone_dir: Path,
    expected_node: str | None = None,
) -> bool:
    text = pargs.strip()
    if not text:
        return False
    server_js = standalone_dir / "server.js"
    if server_js.is_symlink():
        return False
    if re.fullmatch(
        r"next-server(?:\s+\(v\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?\))?",
        text,
    ):
        return True
    root = _web_server_root(text, expected_node=expected_node)
    if root is None:
        return False
    cand = str(root / "apps" / "web" / ".next" / "standalone" / "server.js")
    return cand in {
        str(server_js),
        str(app_root / "apps" / "web" / ".next" / "standalone" / "server.js"),
    }


def _checkout_from_web_server(raw_args: str) -> Path | None:
    root = _web_server_root(raw_args, allow_trailing=True)
    return root.expanduser().resolve(strict=False) if root is not None else None


def _checkout_from_script(raw_path: str) -> Path | None:
    suffix = re.search(r"/deploy/local/(?:start|run-api|run-worker|run-web)\.sh(?:\s|$)", raw_path)
    if not suffix:
        return None
    prefix_text = raw_path[: suffix.start()]
    script_rel = raw_path[suffix.start() : suffix.end()].strip().lstrip("/")
    starts = [m.start() for m in re.finditer(r"(?:^|(?<=\s))/", prefix_text)]
    if not starts:
        return None
    for pos in starts:
        cand = prefix_text[pos:]
        if (Path(cand) / script_rel).exists():
            return Path(cand).expanduser().resolve(strict=False)
    if len(starts) == 1:
        return Path(prefix_text[starts[0] :]).expanduser().resolve(strict=False)
    cleaned = re.sub(
        r"^\s*(?:(?:/[^\s]+/)?env(?:\s+-[^\s]+)*\s+)?(?:/[^\s]+/)?(?:ba|z|da|a)?sh(?:\s+-[^\s]+)*\s+",
        "",
        prefix_text,
    )
    if cleaned.startswith("/"):
        return Path(cleaned).expanduser().resolve(strict=False)
    return Path(prefix_text[starts[-1] :]).expanduser().resolve(strict=False)


def _proc_cwd(pid: str) -> str:
    lsof_bin = shutil.which("lsof") or "/usr/sbin/lsof"
    try:
        res = _run(lsof_bin, "-a", "-p", pid, "-d", "cwd", "-Fn", check=False)
    except OSError:
        return ""
    if res.returncode != 0:
        return ""
    for line in res.stdout.splitlines():
        if line.startswith("n") and len(line) > 1:
            return str(Path(line[1:]).resolve(strict=False))
    return ""


def _proc_args(pid: str) -> str:
    try:
        res = _run("ps", "-p", pid, "-o", "args=", check=False)
    except OSError:
        return ""
    return res.stdout.strip() if res.returncode == 0 else ""


_LAUNCHCTL_ENV_BLOCK = re.compile(r"(?ms)^([ \t]*)((?:[a-z]+ )?environment) = \{[ \t]*\n(.*?)^\1\}")


def _launchctl_env_value(stdout: str, key: str) -> str | None:
    """Return a variable from `launchctl print`, as launchd resolves it.

    The job's own `environment` block overrides the inherited and default
    blocks that `launchctl print` lists before it.
    """
    blocks: dict[str, str] = {}
    for match in _LAUNCHCTL_ENV_BLOCK.finditer(stdout):
        blocks.setdefault(match.group(2), match.group(3))
    ordered = [blocks.pop("environment", None), *blocks.values()]
    pattern = re.compile(rf"(?m)^[ \t]*{re.escape(key)}[ \t]*=>[ \t]*(.+?)[ \t]*$")
    for block in ordered:
        if block is None:
            continue
        found = pattern.search(block)
        if found:
            value = found.group(1).strip().strip('"')
            return value or None
    return None


def _proc_env_state_root(pid: str) -> str:
    try:
        res = _run("ps", "eww", "-p", pid, "-o", "command=", check=False)
    except OSError:
        return ""
    if res.returncode != 0 or not res.stdout:
        return ""
    for key in ("TRADING_MAX_STATE_ROOT", "TRADING_MAX_DATA_ROOT"):
        match = re.search(rf"(?:^|\s){key}=(.+?)(?=\s+[A-Z0-9_]+=|\s*$)", res.stdout.strip())
        if match and match.group(1).strip():
            return str(Path(match.group(1).strip()).expanduser().resolve(strict=False))
    return ""


def _child_pids(pid: str) -> list[str]:
    try:
        res = _run("ps", "-axo", "pid=,ppid=", check=False)
    except OSError:
        return []
    if res.returncode != 0:
        return []
    out: list[str] = []
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == pid and parts[0].isdigit():
            out.append(parts[0])
    return out


def _verify_agents_ownership(
    agents: Path,
    app_root: Path,
    expected_state_root: Path | None,
) -> None:
    """Verify every matching LaunchAgent plist and loaded job belongs to app_root (and state_root if given)."""
    uid = os.getuid()
    launchctl = _launchctl()
    default_sr = (Path.home() / "Library/Application Support/Trading Max").resolve(strict=False)
    allowed_script_paths = {(app_root / rel).resolve(strict=False) for rel in ALLOWED_LOCAL_SCRIPTS}

    for name in ("api", "worker", "web", *LEGACY_SERVICES):
        label = f"{LABEL_PREFIX}.{name}"
        plist_path = agents / f"{label}.plist"
        is_legacy = name in LEGACY_SERVICES
        plist_verified = False
        plist_node: str | None = None

        if plist_path.exists() or plist_path.is_symlink():
            if plist_path.is_symlink() or not plist_path.is_file():
                raise ValueError(f"installed LaunchAgent {plist_path.name} is not a regular file")
            try:
                payload = plistlib.loads(plist_path.read_bytes())
            except Exception as exc:
                if not is_legacy:
                    raise ValueError(
                        f"unreadable LaunchAgent plist {plist_path.name}: {exc}"
                    ) from exc
                payload = None
            if isinstance(payload, dict):
                wd = payload.get("WorkingDirectory")
                wd_matched = False
                if not isinstance(wd, str) or not wd.strip():
                    if not is_legacy:
                        raise ValueError(
                            f"installed LaunchAgent {plist_path.name} belongs to another checkout "
                            "(missing WorkingDirectory)"
                        )
                else:
                    wd_resolved = Path(wd).expanduser().resolve(strict=False)
                    if wd_resolved != app_root:
                        raise ValueError(
                            f"installed LaunchAgent {plist_path.name} belongs to another checkout "
                            f"({wd_resolved} != {app_root})"
                        )
                    wd_matched = True
                prog_args = payload.get("ProgramArguments")
                prog_script = (
                    _plist_program_script(prog_args) if isinstance(prog_args, list) else None
                )
                if not is_legacy:
                    expected_script = (app_root / f"deploy/local/run-{name}.sh").resolve(
                        strict=False
                    )
                    if prog_script != expected_script:
                        raise ValueError(
                            f"installed LaunchAgent {plist_path.name} program belongs to another "
                            f"checkout ({prog_script} != {expected_script})"
                        )
                elif prog_script is not None and prog_script not in allowed_script_paths:
                    script_co = _checkout_from_script(str(prog_script))
                    if script_co is not None and script_co != app_root:
                        raise ValueError(
                            f"installed LaunchAgent {plist_path.name} program belongs to another "
                            f"checkout ({script_co} != {app_root})"
                        )
                env = payload.get("EnvironmentVariables") or {}
                if isinstance(env, dict):
                    raw_node = env.get("TRADING_MAX_NODE_BINARY")
                    if isinstance(raw_node, str) and raw_node.strip():
                        plist_node = raw_node.strip()
                    if expected_state_root is not None:
                        sr = env.get("TRADING_MAX_STATE_ROOT") or env.get("TRADING_MAX_DATA_ROOT")
                        if isinstance(sr, str) and sr.strip():
                            sr_resolved = Path(sr).expanduser().resolve(strict=False)
                            if sr_resolved != expected_state_root:
                                raise ValueError(
                                    f"installed LaunchAgent {plist_path.name} state root "
                                    f"{sr_resolved} conflicts with expected state root "
                                    f"{expected_state_root}"
                                )
                        elif not is_legacy and expected_state_root != default_sr:
                            raise ValueError(
                                f"installed LaunchAgent {plist_path.name} has no "
                                "TRADING_MAX_STATE_ROOT and conflicts with expected state root "
                                f"{expected_state_root}"
                            )
                plist_verified = (not is_legacy) or wd_matched

        target = f"gui/{uid}/{label}"
        pr = _run(launchctl, "print", target, check=False)
        if pr.returncode != 0:
            continue

        stdout = pr.stdout
        expected_node = _launchctl_env_value(stdout, "TRADING_MAX_NODE_BINARY") or plist_node
        job_verified_app = False
        m_wd = re.search(r"(?m)^\s*working directory\s*=\s*(.+?)\s*$", stdout)
        if m_wd:
            wd_val = m_wd.group(1).strip().strip('"')
            if wd_val:
                if Path(wd_val).expanduser().resolve(strict=False) != app_root:
                    raise ValueError(
                        f"loaded LaunchAgent {label} belongs to another checkout "
                        f"({wd_val} != {app_root})"
                    )
                job_verified_app = True
        m_prog = re.search(r"(?m)^\s*program\s*=\s*(.+?)\s*$", stdout)
        if m_prog:
            prog_val = m_prog.group(1).strip().strip('"')
            if prog_val:
                prog_res = Path(prog_val).expanduser().resolve(strict=False)
                prog_co = _checkout_from_script(prog_val)
                if prog_co is not None:
                    if prog_co != app_root:
                        raise ValueError(
                            f"loaded LaunchAgent {label} belongs to another checkout "
                            f"({prog_co} != {app_root})"
                        )
                    job_verified_app = True
                if not is_legacy:
                    expected_script = (app_root / f"deploy/local/run-{name}.sh").resolve(
                        strict=False
                    )
                    m_script = re.search(
                        r"/deploy/local/(start|run-api|run-worker|run-web)\.sh(?:\s|$)",
                        prog_val,
                    )
                    if m_script and m_script.group(1) != f"run-{name}":
                        raise ValueError(
                            f"loaded LaunchAgent {label} program belongs to another service "
                            f"({prog_val} != {expected_script})"
                        )
                    if prog_res == expected_script:
                        job_verified_app = True
                    elif not (
                        Path(prog_val).name in {"sh", "bash", "zsh", "dash", "ash", "env"}
                        or (m_script is not None and prog_co == app_root)
                    ):
                        raise ValueError(
                            f"loaded LaunchAgent {label} belongs to another checkout "
                            f"({prog_val} != {expected_script})"
                        )
                elif prog_res not in allowed_script_paths and prog_co == app_root:
                    job_verified_app = True
        job_verified_sr = False
        env_val = _launchctl_env_value(stdout, "TRADING_MAX_STATE_ROOT") or _launchctl_env_value(
            stdout, "TRADING_MAX_DATA_ROOT"
        )
        if env_val and expected_state_root is not None:
            if Path(env_val).expanduser().resolve(strict=False) != expected_state_root:
                raise ValueError(
                    f"loaded LaunchAgent {label} serves another state root "
                    f"({env_val} != {expected_state_root})"
                )
            job_verified_sr = True
        m_path = re.search(r"(?m)^\s*path\s*=\s*(.+?)\s*$", stdout)
        if m_path:
            loaded_plist = (
                Path(m_path.group(1).strip().strip('"')).expanduser().resolve(strict=False)
            )
            if loaded_plist != plist_path.resolve(strict=False):
                if loaded_plist.is_file() and not loaded_plist.is_symlink():
                    try:
                        loaded_payload = plistlib.loads(loaded_plist.read_bytes())
                    except Exception:
                        loaded_payload = {}
                    lwd = (
                        loaded_payload.get("WorkingDirectory")
                        if isinstance(loaded_payload, dict)
                        else None
                    )
                    if (
                        isinstance(lwd, str)
                        and Path(lwd).expanduser().resolve(strict=False) != app_root
                    ):
                        raise ValueError(
                            f"loaded LaunchAgent {label} ({loaded_plist}) belongs to another "
                            f"checkout ({lwd} != {app_root})"
                        )
                    lenv = (
                        loaded_payload.get("EnvironmentVariables")
                        if isinstance(loaded_payload, dict)
                        else None
                    )
                    if isinstance(lenv, dict) and expected_state_root is not None:
                        lsr = lenv.get("TRADING_MAX_STATE_ROOT") or lenv.get(
                            "TRADING_MAX_DATA_ROOT"
                        )
                        if (
                            isinstance(lsr, str)
                            and lsr.strip()
                            and Path(lsr).expanduser().resolve(strict=False) != expected_state_root
                        ):
                            raise ValueError(
                                f"loaded LaunchAgent {label} ({loaded_plist}) state root {lsr} "
                                f"conflicts with expected state root {expected_state_root}"
                            )
                else:
                    raise ValueError(
                        f"loaded LaunchAgent {label} uses unrecognized plist path {loaded_plist}"
                    )

        pid_verified_app = False
        pid_verified_sr = False
        m_pid = re.search(r"\bpid = (\d+)", stdout)
        if m_pid:
            pid = m_pid.group(1)
            cwd = _proc_cwd(pid)
            pargs = _proc_args(pid)
            if cwd:
                cwd_resolved = Path(cwd).resolve(strict=False)
                standalone_dir = _allowed_web_standalone_dir(app_root) if name == "web" else None
                if cwd_resolved == app_root or (
                    standalone_dir is not None
                    and (plist_verified or job_verified_app)
                    and cwd_resolved == standalone_dir
                    and _is_web_standalone_process(pargs, app_root, standalone_dir, expected_node)
                ):
                    pid_verified_app = True
                else:
                    raise ValueError(
                        f"loaded LaunchAgent {label} (pid {pid}) belongs to another checkout "
                        f"({cwd} != {app_root})"
                    )
            arg_co = _checkout_from_script(pargs)
            if arg_co is not None and arg_co != app_root:
                raise ValueError(
                    f"loaded LaunchAgent {label} (pid {pid}) belongs to another checkout "
                    f"({arg_co} != {app_root})"
                )
            arg_web_co = _checkout_from_web_server(pargs)
            if arg_web_co is not None and (arg_web_co != app_root or name != "web"):
                raise ValueError(
                    f"loaded LaunchAgent {label} (pid {pid}) belongs to another checkout "
                    f"({arg_web_co} != {app_root})"
                )
            env_sr = _proc_env_state_root(pid)
            if not env_sr:
                for cpid in _child_pids(pid):
                    env_sr = _proc_env_state_root(cpid)
                    if env_sr:
                        break
            if env_sr and expected_state_root is not None:
                if Path(env_sr).resolve(strict=False) != expected_state_root:
                    raise ValueError(
                        f"loaded LaunchAgent {label} (pid {pid}) serves another state root "
                        f"({env_sr} != {expected_state_root})"
                    )
                pid_verified_sr = True

        if not plist_verified:
            sr_ok = (
                expected_state_root is None
                or job_verified_sr
                or pid_verified_sr
                or expected_state_root == default_sr
            )
            if not ((job_verified_app or pid_verified_app) and sr_ok):
                raise ValueError(
                    f"loaded LaunchAgent {label} has no plist on disk and cannot be verified to "
                    f"belong to checkout {app_root}"
                )


def uninstall(app_root: Path | None = None, state_root: Path | None = None) -> None:
    resolved_app = (
        (app_root if app_root is not None else Path(__file__).resolve().parents[2])
        .expanduser()
        .resolve(strict=False)
    )
    resolved_state = (
        state_root.expanduser().resolve(strict=False) if state_root is not None else None
    )
    agents = Path.home() / "Library" / "LaunchAgents"
    _verify_agents_ownership(agents, resolved_app, resolved_state)
    for name in ("api", "worker", "web", *LEGACY_SERVICES):
        _remove_agent(agents, name)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("install", "uninstall"))
    parser.add_argument("--app-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--state-root", type=Path, default=None)
    args = parser.parse_args()
    try:
        if args.command == "install":
            target_state = (
                args.state_root
                if args.state_root is not None
                else Path.home() / "Library/Application Support/Trading Max"
            )
            install(args.app_root, target_state)
            print("Trading Max local services installed")
        else:
            expected_state = args.state_root
            if expected_state is None:
                env_state = os.environ.get("TRADING_MAX_STATE_ROOT", "").strip()
                if env_state:
                    expected_state = Path(env_state)
            uninstall(args.app_root, expected_state)
            print("Trading Max local services removed. State was preserved")
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 65
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
