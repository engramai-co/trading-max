#!/usr/bin/env bash
set -euo pipefail

APP_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
if [[ "$(uname -s)" == "Darwin" ]]; then
  DEFAULT_STATE_ROOT="$HOME/Library/Application Support/Trading Max"
else
  DEFAULT_STATE_ROOT="${XDG_DATA_HOME:-$HOME/.local/share}/trading-max"
fi
STATE_ROOT="${TRADING_MAX_STATE_ROOT:-$DEFAULT_STATE_ROOT}"
ENV_FILE="$STATE_ROOT/secrets/trading_max.env"

resolve_python() {
  if [[ -x "$APP_ROOT/.venv/bin/python" ]]; then
    printf '%s\n' "$APP_ROOT/.venv/bin/python"
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    command -v python3
    return 0
  fi
  if command -v python >/dev/null 2>&1; then
    command -v python
    return 0
  fi
  echo "Python 3 is required" >&2
  exit 65
}

START_PY="$(resolve_python)"
START_LOCK_PID=""
START_LOCK_TMP_DIR=""
START_LOCK_TOKEN=""

_release_start_locks() {
  if [[ -n "${START_LOCK_PID:-}" ]] && kill -0 "$START_LOCK_PID" 2>/dev/null; then
    kill -TERM "$START_LOCK_PID" 2>/dev/null || true
    wait "$START_LOCK_PID" 2>/dev/null || true
  fi
  START_LOCK_PID=""
  if [[ -n "${START_LOCK_TMP_DIR:-}" && -d "$START_LOCK_TMP_DIR" ]]; then
    rm -rf "$START_LOCK_TMP_DIR"
  fi
  START_LOCK_TMP_DIR=""
}

_acquire_start_locks() {
  START_LOCK_TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/trading-max-start-lock.XXXXXXXX")"
  chmod 700 "$START_LOCK_TMP_DIR"
  local ready_file="$START_LOCK_TMP_DIR/ready"
  local err_file="$START_LOCK_TMP_DIR/err"
  local active_pgids_file="$START_LOCK_TMP_DIR/active-pgids.json"
  START_LOCK_TOKEN="$("$START_PY" -c 'import secrets; print(secrets.token_hex(16))')"

  "$START_PY" - "$APP_ROOT" "$STATE_ROOT" "$$" "$ready_file" "$START_LOCK_TOKEN" "$active_pgids_file" "$START_LOCK_TMP_DIR" </dev/null >/dev/null 2>"$err_file" <<'PY' &
from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

os.setpgid(0, 0)
app_root = Path(sys.argv[1]).resolve(strict=False)
state_root = Path(sys.argv[2]).expanduser().resolve(strict=False)
parent_pid = int(sys.argv[3])
ready_file = Path(sys.argv[4])
own_token = sys.argv[5]
active_pgids_file = Path(sys.argv[6])
lock_tmp_dir = Path(sys.argv[7])
tx_token = os.environ.get("TRADING_MAX_UPGRADE_TX_TOKEN", "").strip()
ps_env = {**os.environ, "LC_ALL": "C"}


def resolve_git_dir(root: Path) -> Path | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--git-dir"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    raw = Path(res.stdout.strip())
    return (raw if raw.is_absolute() else (root / raw)).resolve(strict=False)


def fail(msg: str) -> None:
    print(msg, file=sys.stderr)
    ready_file.write_text("ERR\n", encoding="utf-8")
    raise SystemExit(65)


git_dir = resolve_git_dir(app_root)
ext_lock = state_root.parent / f".{state_root.name}.trading-max-upgrade.lock"
restore_intent = state_root.parent / f".{state_root.name}.trading-max-restore.json"
locks: list[Path] = []
if git_dir is not None and git_dir.is_dir():
    locks.append(git_dir / "trading-max-upgrade.lock")
if state_root.parent.is_dir() and not state_root.parent.is_symlink():
    locks.append(ext_lock)
runtime_dir = state_root / "runtime"
if runtime_dir.is_dir() and not runtime_dir.is_symlink():
    locks.append(runtime_dir / "upgrade.lock")

journals = ([git_dir / "trading-max-upgrade-journal.json"] if git_dir else []) + [
    runtime_dir / "upgrade-journal.json"
]
open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
held_fds: list[int] = []
try:
    for lp in locks:
        if lp.is_symlink():
            fail(f"refusing symlinked upgrade lock file: {lp}")
        try:
            fd = os.open(lp, open_flags, 0o600)
        except OSError as exc:
            fail(f"failed to open upgrade lock {lp}: {exc}")
        os.fchmod(fd, 0o600)
        os.set_inheritable(fd, False)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.lseek(fd, 0, os.SEEK_SET)
            raw = os.read(fd, 4096).decode("utf-8", errors="replace").strip()
            os.close(fd)
            holder_token = ""
            try:
                holder_token = str(json.loads(raw).get("tx_token") or "").strip()
            except ValueError:
                pass
            if not (tx_token and holder_token and tx_token == holder_token):
                fail(
                    f"Trading Max upgrade or launcher startup is already in progress ({lp}); "
                    "cannot start foreground services"
                )
            continue
        payload = (
            json.dumps(
                {
                    "pid": parent_pid,
                    "role": "start.sh",
                    "app_root": str(app_root),
                    "state_root": str(state_root),
                    "tx_token": tx_token,
                    "start_token": own_token,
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
            try:
                intent_token = str(
                    json.loads(restore_intent.read_text(encoding="utf-8")).get("tx_token") or ""
                ).strip()
            except (OSError, ValueError):
                pass
        if not (tx_token and intent_token and tx_token == intent_token):
            fail(
                f"cannot start Trading Max while a backup restore swap is unfinished ({restore_intent}); "
                "run deploy/local/upgrade.sh --restore-backup first"
            )

    for jp in journals:
        if not jp.is_file():
            continue
        try:
            data = json.loads(jp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            fail(f"unreadable upgrade journal at {jp}; resolve upgrade state before starting")
        phase = data.get("phase")
        if phase not in {"completed", "rolled_back", "restored"}:
            j_token = str(data.get("tx_token") or "").strip()
            if not (tx_token and j_token and tx_token == j_token):
                fail(
                    f"cannot start Trading Max while an upgrade is unfinished or blocked "
                    f"(phase={phase}, journal={jp}); run deploy/local/upgrade.sh --recover or --restore-backup first"
                )

    ready_file.write_text("OK\n", encoding="utf-8")

    stop = False
    parent_dead = False

    def _on_sig(_signum: int, _frame: object) -> None:
        global stop
        stop = True

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)

    def _parse_lstart_epoch(val: str) -> float | None:
        try:
            return datetime.strptime(" ".join(val.split()), "%a %b %d %H:%M:%S %Y").timestamp()
        except ValueError:
            return None

    def _read_entries() -> list[dict]:
        if not active_pgids_file.is_file():
            return []
        try:
            data = json.loads(active_pgids_file.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _live_in_entries(entries: list[dict], *, role_filter: str | None = None) -> list[tuple[int, int]] | None:
        pgid_min_epoch: dict[int, float] = {}
        tracked_pids: set[int] = set()
        for entry in entries:
            if role_filter is not None and entry.get("role") != role_filter:
                continue
            raw_pg = entry.get("pgid")
            raw_pid = entry.get("pid")
            ep = float(entry.get("started_epoch") or 0.0)
            if raw_pg:
                pg_i = int(raw_pg)
                if pg_i not in pgid_min_epoch or (ep and (not pgid_min_epoch[pg_i] or ep < pgid_min_epoch[pg_i])):
                    pgid_min_epoch[pg_i] = ep
            if raw_pid:
                tracked_pids.add(int(raw_pid))
        if not pgid_min_epoch and not tracked_pids:
            return []
        ps_proc = subprocess.Popen(
            ["ps", "-axo", "pid=,pgid=,state=,lstart="],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=ps_env,
        )
        ps_pid = ps_proc.pid
        ps_out, _ = ps_proc.communicate()
        if ps_proc.returncode != 0:
            return None
        my_pid = os.getpid()
        live: list[tuple[int, int]] = []
        for raw in ps_out.splitlines():
            parts = raw.strip().split(None, 3)
            if len(parts) < 4:
                continue
            pid_s, pgid_s, state, rest = parts
            if state.startswith("Z") or not (pid_s.isdigit() and pgid_s.isdigit()):
                continue
            pid_i, pgid_i = int(pid_s), int(pgid_s)
            if pid_i in (my_pid, ps_pid):
                continue
            if pgid_i in pgid_min_epoch:
                min_ep = pgid_min_epoch[pgid_i]
                epoch = _parse_lstart_epoch(rest)
                if min_ep and epoch is not None and epoch + 5.0 < min_ep:
                    continue
                live.append((pid_i, pgid_i))
            elif pid_i in tracked_pids:
                live.append((pid_i, pgid_i))
        return live

    def _signal_targets(targets: list[tuple[int, int]], sig: int) -> None:
        my_pg = os.getpgrp()
        my_pid = os.getpid()
        for pgid in {pg for _, pg in targets}:
            if pgid > 1 and pgid != my_pg:
                try:
                    os.killpg(pgid, sig)
                except (ProcessLookupError, PermissionError):
                    pass
        for pid, _ in targets:
            if pid != my_pid:
                try:
                    os.kill(pid, sig)
                except (ProcessLookupError, PermissionError):
                    pass

    def _reap_active_children(*, wait_grace: bool) -> bool:
        if wait_grace:
            # Give _run_supervised_start a brief window to record and reap its child PGID cleanly first.
            grace = time.monotonic() + 0.45
            while time.monotonic() < grace:
                entries = _read_entries()
                if not entries:
                    return True
                live_all = _live_in_entries(entries)
                if live_all == []:
                    return True
                time.sleep(0.03)
        # Reap child groups BEFORE supervisors so a supervisor is never SIGKILLed mid-spawn.
        for role_filter in ("child", None):
            entries = _read_entries()
            live = _live_in_entries(entries, role_filter=role_filter)
            if live == []:
                continue
            if live:
                _signal_targets(live, signal.SIGTERM)
            term_deadline = time.monotonic() + 0.25
            while time.monotonic() < term_deadline:
                entries = _read_entries()
                cur = _live_in_entries(entries, role_filter=role_filter)
                if cur == []:
                    break
                time.sleep(0.03)
            kill_deadline = time.monotonic() + 10.0
            while time.monotonic() < kill_deadline:
                entries = _read_entries()
                cur = _live_in_entries(entries, role_filter=role_filter)
                if cur == []:
                    break
                if cur:
                    _signal_targets(cur, signal.SIGKILL)
                time.sleep(0.03)
            else:
                return False
        return _live_in_entries(_read_entries()) == []

    while not stop:
        if os.getppid() != parent_pid:
            parent_dead = True
            break
        try:
            os.kill(parent_pid, 0)
        except ProcessLookupError:
            parent_dead = True
            break
        time.sleep(0.05)

    reaped_ok = _reap_active_children(wait_grace=parent_dead)
    if parent_dead and reaped_ok:
        shutil.rmtree(lock_tmp_dir, ignore_errors=True)
finally:
    for fd in reversed(held_fds):
        try:
            os.close(fd)
        except OSError:
            pass
PY
  local holder_pid="$!"
  local i=0
  while [[ ! -f "$ready_file" ]]; do
    if ! kill -0 "$holder_pid" 2>/dev/null; then
      break
    fi
    i=$((i + 1))
    if [[ "$i" -ge 100 ]]; then
      kill -TERM "$holder_pid" 2>/dev/null || true
      wait "$holder_pid" 2>/dev/null || true
      _release_start_locks
      echo "timed out acquiring startup lock" >&2
      return 65
    fi
    sleep 0.05
  done
  local status=""
  if [[ -f "$ready_file" ]]; then
    status="$(tr -d '[:space:]' <"$ready_file" 2>/dev/null || true)"
  fi
  if [[ "$status" != "OK" ]]; then
    if [[ -f "$err_file" ]]; then
      cat "$err_file" >&2
    fi
    wait "$holder_pid" 2>/dev/null || true
    _release_start_locks
    return 65
  fi
  START_LOCK_PID="$holder_pid"
}

_run_supervised_start() {
  local active_pgids_file="$START_LOCK_TMP_DIR/active-pgids.json"
  "$START_PY" - "$$" "$active_pgids_file" "$@" <<'PY'
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

parent_pid = int(sys.argv[1])
active_pgids_file = Path(sys.argv[2])
cmd = sys.argv[3:]
ps_env = {**os.environ, "LC_ALL": "C"}

os.setpgid(0, 0)
my_pid = os.getpid()
my_pgid = os.getpgrp()
my_entry = {
    "pid": my_pid,
    "pgid": my_pgid,
    "role": "supervisor",
    "started_epoch": time.time(),
}


def _parse_lstart_epoch(val: str) -> float | None:
    try:
        return datetime.strptime(" ".join(val.split()), "%a %b %d %H:%M:%S %Y").timestamp()
    except ValueError:
        return None


def _update_active(
    *,
    prepend: list[dict] | None = None,
    remove_keys: set[tuple[object, object]] | None = None,
) -> None:
    existing: list[dict] = []
    if active_pgids_file.is_file():
        try:
            raw = json.loads(active_pgids_file.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                existing = raw
        except (OSError, ValueError):
            existing = []
    rm = remove_keys or set()
    merged: list[dict] = []
    seen: set[tuple[object, object]] = set()
    for item in (prepend or []) + existing:
        key = (item.get("pid"), item.get("pgid"))
        if key in rm or key in seen:
            continue
        seen.add(key)
        merged.append(item)
    active_pgids_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = active_pgids_file.with_name(f".{active_pgids_file.name}.{my_pid}.tmp")
    payload = (json.dumps(merged) + "\n").encode("utf-8")
    with tmp.open("wb") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, active_pgids_file)


def _parent_is_dead() -> bool:
    if os.getppid() != parent_pid:
        return True
    try:
        os.kill(parent_pid, 0)
    except ProcessLookupError:
        return True
    return False


def _live_group_members(target_pgid: int, started_epoch: float) -> list[int] | None:
    ps_proc = subprocess.Popen(
        ["ps", "-axo", "pid=,ppid=,pgid=,state=,lstart="],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=ps_env,
    )
    ps_pid = ps_proc.pid
    ps_out, _ = ps_proc.communicate()
    if ps_proc.returncode != 0:
        return None
    by_parent: dict[int, list[int]] = {}
    same_pgid: list[int] = []
    for raw in ps_out.splitlines():
        parts = raw.strip().split(None, 4)
        if len(parts) < 5:
            continue
        pid_s, ppid_s, pgid_s, state, lstart_s = parts
        if state.startswith("Z") or not (pid_s.isdigit() and ppid_s.isdigit() and pgid_s.isdigit()):
            continue
        p, pp, pg = int(pid_s), int(ppid_s), int(pgid_s)
        if p == ps_pid:
            continue
        by_parent.setdefault(pp, []).append(p)
        if target_pgid > 0 and pg == target_pgid and p != my_pid:
            ep = _parse_lstart_epoch(lstart_s)
            if started_epoch and ep is not None and ep + 5.0 < started_epoch:
                continue
            same_pgid.append(p)
    result: list[int] = []
    seen = {my_pid}
    queue = [my_pid]
    while queue:
        cur = queue.pop(0)
        for ch in by_parent.get(cur, []):
            if ch not in seen:
                seen.add(ch)
                result.append(ch)
                queue.append(ch)
    for p in same_pgid:
        if p not in seen:
            seen.add(p)
            result.append(p)
    return result


def _reap_child_group(
    proc_obj: subprocess.Popen[bytes] | None,
    target_pgid: int,
    started_epoch: float,
) -> bool:
    members = _live_group_members(target_pgid, started_epoch)
    if members == [] and (proc_obj is None or proc_obj.poll() is not None):
        return True
    if target_pgid > 1 and target_pgid != my_pgid:
        try:
            os.killpg(target_pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    for cpid in members or []:
        if cpid != my_pid:
            try:
                os.kill(cpid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
    term_deadline = time.monotonic() + 0.2
    while time.monotonic() < term_deadline:
        if proc_obj is not None:
            proc_obj.poll()
        if _live_group_members(target_pgid, started_epoch) == [] and (
            proc_obj is None or proc_obj.poll() is not None
        ):
            return True
        time.sleep(0.02)
    kill_deadline = time.monotonic() + 10.0
    while time.monotonic() < kill_deadline:
        if proc_obj is not None:
            proc_obj.poll()
        cur = _live_group_members(target_pgid, started_epoch)
        if cur == [] and (proc_obj is None or proc_obj.poll() is not None):
            return True
        if target_pgid > 1 and target_pgid != my_pgid:
            try:
                os.killpg(target_pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        for cpid in cur or []:
            if cpid != my_pid:
                try:
                    os.kill(cpid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        time.sleep(0.02)
    return False


stop_sig = 0


def _on_sig(signum: int, _frame: object) -> None:
    global stop_sig
    stop_sig = signum


signal.signal(signal.SIGTERM, _on_sig)
signal.signal(signal.SIGINT, _on_sig)

_update_active(prepend=[my_entry])
proc: subprocess.Popen[bytes] | None = None
child_entry: dict | None = None
child_pgid = 0
child_started = time.time()
rc = 1
try:
    if _parent_is_dead() or stop_sig:
        rc = 128 + (stop_sig or signal.SIGTERM)
    else:
        try:
            proc = subprocess.Popen(cmd, preexec_fn=os.setpgrp)
        except FileNotFoundError:
            print(f"{cmd[0]}: command not found", file=sys.stderr)
            rc = 127
        else:
            child_pgid = proc.pid
            child_entry = {
                "pid": proc.pid,
                "pgid": child_pgid,
                "role": "child",
                "started_epoch": child_started,
            }
            _update_active(prepend=[child_entry])
            while True:
                ret = proc.poll()
                if ret is not None:
                    rc = ret if ret >= 0 else 128 + (-ret)
                    break
                if _parent_is_dead() or stop_sig:
                    rc = 128 + (stop_sig or signal.SIGTERM)
                    break
                time.sleep(0.03)
finally:
    child_clean = True
    if child_entry is not None:
        child_clean = _reap_child_group(proc, child_pgid, child_started)
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                child_clean = False
    rm_keys: set[tuple[object, object]] = {(my_pid, my_pgid)}
    if child_entry is not None and child_clean:
        rm_keys.add((child_entry["pid"], child_entry["pgid"]))
    elif not child_clean and rc == 0:
        rc = 1
    try:
        _update_active(remove_keys=rm_keys)
    except OSError:
        pass
raise SystemExit(rc)
PY
}

_start_lock_and_guard() {
  local mode="$1"
  "$START_PY" - "$mode" "$APP_ROOT" "$STATE_ROOT" "$$" "${PID_FILE:-}" "${META_FILE:-}" "${START_LOCK_TOKEN:-}" <<'PY'
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

mode = sys.argv[1]
app_root = Path(sys.argv[2]).resolve(strict=False)
state_root = Path(sys.argv[3]).expanduser().resolve(strict=False)
bash_pid = sys.argv[4]
pid_file = Path(sys.argv[5]) if sys.argv[5] else None
meta_file = Path(sys.argv[6]) if sys.argv[6] else None
own_start_token = sys.argv[7].strip()
tx_token = os.environ.get("TRADING_MAX_UPGRADE_TX_TOKEN", "").strip()

def resolve_git_dir(root: Path) -> Path | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--git-dir"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    raw = Path(res.stdout.strip())
    return (raw if raw.is_absolute() else (root / raw)).resolve(strict=False)

def check_upgrade_busy() -> None:
    git_dir = resolve_git_dir(app_root)
    ext_lock = state_root.parent / f".{state_root.name}.trading-max-upgrade.lock"
    restore_intent = state_root.parent / f".{state_root.name}.trading-max-restore.json"
    locks = ([git_dir / "trading-max-upgrade.lock"] if git_dir else []) + [
        ext_lock,
        state_root / "runtime" / "upgrade.lock",
    ]
    journals = ([git_dir / "trading-max-upgrade-journal.json"] if git_dir else []) + [
        state_root / "runtime" / "upgrade-journal.json"
    ]
    for lp in locks:
        if not lp.is_file():
            continue
        try:
            fd = os.open(lp, os.O_RDONLY)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                os.lseek(fd, 0, os.SEEK_SET)
                raw = os.read(fd, 4096).decode("utf-8", errors="replace").strip()
                holder_token = ""
                holder_start_token = ""
                try:
                    info = json.loads(raw)
                    holder_token = str(info.get("tx_token") or "").strip()
                    holder_start_token = str(info.get("start_token") or "").strip()
                except ValueError:
                    pass
                is_self = bool(own_start_token and holder_start_token and own_start_token == holder_start_token)
                is_tx = bool(tx_token and holder_token and tx_token == holder_token)
                if not (is_self or is_tx):
                    print(
                        f"Trading Max upgrade is currently in progress ({lp}); cannot start foreground services",
                        file=sys.stderr,
                    )
                    raise SystemExit(65)
        finally:
            os.close(fd)
    if restore_intent.exists() or restore_intent.is_symlink():
        intent_token = ""
        if restore_intent.is_file() and not restore_intent.is_symlink():
            try:
                intent_token = str(
                    json.loads(restore_intent.read_text(encoding="utf-8")).get("tx_token") or ""
                ).strip()
            except (OSError, ValueError):
                pass
        if not (tx_token and intent_token and tx_token == intent_token):
            print(
                f"cannot start Trading Max while a backup restore swap is unfinished ({restore_intent}); "
                "run deploy/local/upgrade.sh --restore-backup first",
                file=sys.stderr,
            )
            raise SystemExit(65)
    for jp in journals:
        if not jp.is_file():
            continue
        try:
            data = json.loads(jp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            print(
                f"unreadable upgrade journal at {jp}; resolve upgrade state before starting",
                file=sys.stderr,
            )
            raise SystemExit(65)
        phase = data.get("phase")
        if phase not in {"completed", "rolled_back", "restored"}:
            j_token = str(data.get("tx_token") or "").strip()
            if not (tx_token and j_token and tx_token == j_token):
                print(
                    f"cannot start Trading Max while an upgrade is unfinished or blocked "
                    f"(phase={phase}, journal={jp}); run deploy/local/upgrade.sh --recover or --restore-backup first",
                    file=sys.stderr,
                )
                raise SystemExit(65)

def ps_proc(pid: str) -> tuple[str, str] | None:
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, ValueError):
        return None
    except PermissionError:
        pass
    res = subprocess.run(
        ["ps", "-p", pid, "-o", "state=,lstart="],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return None
    toks = res.stdout.strip().split(None, 5)
    if len(toks) < 6 or toks[0].startswith("Z"):
        return None
    lstart = " ".join(toks[1:6])
    args_res = subprocess.run(
        ["ps", "-p", pid, "-o", "args="],
        capture_output=True,
        text=True,
        check=False,
    )
    args = args_res.stdout.strip() if args_res.returncode == 0 else ""
    return lstart, args

if mode == "guard":
    check_upgrade_busy()
    raise SystemExit(0)

assert pid_file is not None and meta_file is not None
flock_path = state_root / "runtime" / ".start.init.flock"
flock_fd = os.open(flock_path, os.O_CREAT | os.O_RDWR, 0o600)
try:
    os.set_inheritable(flock_fd, False)
    fcntl.flock(flock_fd, fcntl.LOCK_EX)
    check_upgrade_busy()

    if pid_file.is_file():
        existing_pid = pid_file.read_text(encoding="utf-8").strip()
        if existing_pid.isdigit() and existing_pid != bash_pid:
            live = ps_proc(existing_pid)
            if live is not None:
                existing_lstart, existing_args = live
                meta = {}
                if meta_file.is_file():
                    for line in meta_file.read_text(encoding="utf-8").splitlines():
                        if "=" in line:
                            k, v = line.split("=", 1)
                            meta[k.strip()] = v.strip()
                meta_match = (
                    meta.get("pid") == existing_pid
                    and bool(meta.get("lstart"))
                    and " ".join(meta["lstart"].split()) == existing_lstart
                    and Path(meta.get("state_root", "")).expanduser().resolve(strict=False) == state_root
                )
                args_match = (not meta) and ("deploy/local/start.sh" in existing_args)
                if meta_match or args_match:
                    print(
                        f"Trading Max foreground launcher is already running for {state_root} (pid {existing_pid})",
                        file=sys.stderr,
                    )
                    raise SystemExit(65)

    own = ps_proc(bash_pid)
    my_lstart = own[0] if own else ""
    pid_tmp = pid_file.with_name(f".{pid_file.name}.{os.getpid()}.tmp")
    pid_tmp.write_text(f"{bash_pid}\n", encoding="utf-8")
    os.replace(pid_tmp, pid_file)

    meta_tmp = meta_file.with_name(f".{meta_file.name}.{os.getpid()}.tmp")
    meta_tmp.write_text(
        f"pid={bash_pid}\n"
        f"lstart={my_lstart}\n"
        f"app_root={app_root}\n"
        f"state_root={state_root}\n",
        encoding="utf-8",
    )
    os.replace(meta_tmp, meta_file)
finally:
    os.close(flock_fd)
PY
}

trap _release_start_locks EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
_acquire_start_locks || exit $?

cd "$APP_ROOT"
if [[ ! -f "$ENV_FILE" ]]; then
  _run_supervised_start uv run --package trading-max-backend trading-max setup --state-root "$STATE_ROOT"
fi
set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

if [[ "${TRADING_MAX_DEPLOYMENT_MODE:-local_workstation}" != "local_workstation" ]]; then
  echo "deploy/local/start.sh only supports local_workstation mode" >&2
  exit 64
fi
if [[ ! -f "$APP_ROOT/apps/web/.next/BUILD_ID" || ! -f "$APP_ROOT/apps/web/.next/standalone/server.js" ]]; then
  _run_supervised_start npm --prefix apps/web ci --no-audit --no-fund
  _run_supervised_start npm --prefix apps/web run build
fi
if command -v git >/dev/null 2>&1 && git -C "$APP_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  if git -C "$APP_ROOT" cat-file -e HEAD:hub/backend/src/trading_max/synthesis/_pi/package.json 2>/dev/null \
    && [[ -f "$APP_ROOT/hub/backend/src/trading_max/synthesis/_pi/package.json" && ! -L "$APP_ROOT/hub/backend/src/trading_max/synthesis/_pi/package.json" ]]; then
    PI_HELPER_DIR="$APP_ROOT/hub/backend/src/trading_max/synthesis/_pi"
  else
    PI_HELPER_DIR="$APP_ROOT/backend/src/trading_max/synthesis/_pi"
  fi
elif [[ -f "$APP_ROOT/hub/backend/src/trading_max/synthesis/_pi/package.json" ]]; then
  PI_HELPER_DIR="$APP_ROOT/hub/backend/src/trading_max/synthesis/_pi"
else
  PI_HELPER_DIR="$APP_ROOT/backend/src/trading_max/synthesis/_pi"
fi
if [[ ! -f "$PI_HELPER_DIR/node_modules/@earendil-works/pi-ai/package.json" ]]; then
  _run_supervised_start npm run oauth:install
fi

umask 077
mkdir -m 700 -p "$STATE_ROOT/logs"
mkdir -p "$STATE_ROOT/runtime"
PID_FILE="$STATE_ROOT/runtime/start.pid"
META_FILE="$STATE_ROOT/runtime/start.meta"

_start_lock_and_guard init || exit $?

export TRADING_MAX_STATE_ROOT="$STATE_ROOT"
export HOSTNAME="127.0.0.1"
export PORT="${TRADING_MAX_WEB_PORT:-3413}"
set -m
pids=()
names=(api worker web)
cleanup() {
  trap - EXIT
  trap '' TERM INT
  _release_start_locks
  if [[ -n "${PID_FILE:-}" && -f "$PID_FILE" ]] && [[ "$(tr -d '[:space:]' <"$PID_FILE" 2>/dev/null || true)" == "$$" ]]; then
    rm -f "$PID_FILE"
    if [[ -n "${META_FILE:-}" && -f "$META_FILE" ]] && [[ "$(sed -n 's/^pid=//p' "$META_FILE" 2>/dev/null | head -n 1 || true)" == "$$" ]]; then
      rm -f "$META_FILE"
    fi
  fi
  if [[ ${#pids[@]} -eq 0 ]]; then
    return
  fi
  for pid in "${pids[@]}"; do
    kill -TERM -- "-$pid" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

uv run python -m services.api.trading_max_api \
  >>"$STATE_ROOT/logs/api.log" 2>&1 &
pids+=("$!")
uv run python -m services.api.trading_max_api.worker_main \
  >>"$STATE_ROOT/logs/worker.log" 2>&1 &
pids+=("$!")
"$APP_ROOT/deploy/local/run-web.sh" >>"$STATE_ROOT/logs/web.log" 2>&1 &
pids+=("$!")
_release_start_locks

echo "Trading Max is starting at http://127.0.0.1:${PORT}"
echo "logs: $STATE_ROOT/logs"
while true; do
  for index in "${!pids[@]}"; do
    if ! kill -0 "${pids[$index]}" 2>/dev/null; then
      if wait "${pids[$index]}"; then
        status=1
      else
        status=$?
      fi
      echo "Trading Max ${names[$index]} exited; stopping the other processes. See $STATE_ROOT/logs/${names[$index]}.log" >&2
      exit "$status"
    fi
  done
  sleep 1
done
