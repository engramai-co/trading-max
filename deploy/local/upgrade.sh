#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SCRIPT_PATH="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"
SCRIPT_DEFAULT_ROOT=""
if [[ -d "$SCRIPT_DIR/../.." ]]; then
  SCRIPT_DEFAULT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd -P)"
fi
APP_ROOT_OVERRIDE="${TRADING_MAX_APP_ROOT:-}"
APP_ROOT="$SCRIPT_DEFAULT_ROOT"

ACTION="upgrade"
TARGET_TAG=""
RESTORE_BACKUP_DIR=""
ALLOW_ONLINE_BACKUP=0
EXPLICIT_STATE_ROOT=""
CALLER_SET_STATE_ROOT=0
TRUST_LOCAL_TAG="${TRADING_MAX_TRUST_LOCAL_TAG:-0}"
STATE_ROOT=""
MODE=""
GIT_DIR=""
PLIST_STATE_ROOT=""
PLIST_NODE_BINARY=""
PLIST_WEB_PORT=""
PLIST_API_PORT=""
PLIST_API_HOST=""
PREVIOUS_COMMIT=""
PREVIOUS_BRANCH=""
PREVIOUS_TAG=""
PREVIOUS_LABEL=""
CURRENT_VERSION=""
TARGET_COMMIT=""
TARGET_VERSION=""
CANONICAL_REMOTE=""
API_HOST="127.0.0.1"
API_PORT="8421"
WEB_PORT="3413"
ONLINE_BACKUP_DIR=""
BACKUP_DIR=""
SAVED_RUNTIME_DIR=""
SAVED_RUNTIME_COMPLETE=0
PREVIOUS_BACKEND_REL=""
TARGET_BACKEND_REL=""
PREVIOUS_PI_NM_SAVED=0
TARGET_PI_NM_PREEXISTED=1
TARGET_PI_NM_CREATED=0
TARGET_PI_NM_STASH_DIR=""
TARGET_PI_NM_STASHED=0
TARGET_PI_NM_STASH_SHA256=""
TARGET_PI_NM_RESTORING=0
TARGET_PI_NM_RESTORE_TMP_DIR=""
CURRENT_JOURNAL_PHASE=""
PREVIOUS_RUNTIME_VERIFIED=0
PREVIOUS_RUNTIME_SOURCE=""
PREVIOUS_VERIFIED_COMMIT=""
PREVIOUS_VERIFIED_WEB_BUILD_ID=""
SAVED_PLISTS_DIR=""
QUIESCENT_FINGERPRINT_FILE=""
QUIESCENT_FINGERPRINT_SHA256=""
ONLINE_FINGERPRINT_FILE=""
ONLINE_FINGERPRINT_SHA256=""
PREVIOUS_MIGRATIONS_FILE=""
CHECKOUT_LOCK_PID=""
STATE_EXT_LOCK_PID=""
STATE_LOCK_PID=""
STATE_EXT_LOCK_FILE=""
RESTORE_SWAP_FILE=""
RESTORE_SWAP_JSON=""
LAST_RESTORED_SWAP_ID=""
PENDING_TERMINAL_PHASE=""
LEFTOVER_CLEANUP_JSON=""
CHECKOUT_JOURNAL_FILE=""
STATE_JOURNAL_FILE=""
TMP_WORK_DIR=""
TX_ID=""
TX_TOKEN=""
TX_STARTED_EPOCH=""
STOP_STARTED=0
CUTOVER_STARTED=0
ROLLBACK_ACTIVE=0
SETUP_ENTERED=0
SETUP_SUCCEEDED=0
CANDIDATE_WRITERS_STARTED=0
JOURNAL_DIVERGED=0
ACTIVE_SUBPROCESSES_JSON="[]"
FOREGROUND_WAS_RUNNING=0
FOREGROUND_PID=""
FOREGROUND_PID_LSTART=""
FOREGROUND_CHILD_PIDS=""
FOREGROUND_TARGETS_JSON=""
STRAY_WRITERS_TARGETS_JSON=""
STARTED_FG_PID=""
STARTED_FG_TARGETS_JSON=""
VERIFY_MIN_STARTED_EPOCH=""
LOADED_SERVICES=""
STOPPED_SERVICES=""
SERVICE_TARGETS_JSON=""
LAUNCHCTL="${TRADING_MAX_LAUNCHCTL:-/bin/launchctl}"
LABEL_PREFIX="com.engram.trading-max.local"

log() {
  printf '[upgrade %s] %s\n' "$(date -u +%H:%M:%S)" "$*"
}

warn() {
  printf '[upgrade %s] WARNING: %s\n' "$(date -u +%H:%M:%S)" "$*" >&2
}

die() {
  local code="$1"
  shift
  printf '[upgrade %s] ERROR: %s\n' "$(date -u +%H:%M:%S)" "$*" >&2
  exit "$code"
}

usage() {
  cat <<'EOF'
Usage:
  deploy/local/upgrade.sh [--state-root <path>] [--trust-local-tag] <release-tag>
  deploy/local/upgrade.sh [--state-root <path>] --recover
  deploy/local/upgrade.sh [--state-root <path>] --restore-backup <backup-dir> [--allow-online-backup]

Upgrade a local Trading Max workstation checkout to a vMAJOR.MINOR.PATCH tag.
Respects TRADING_MAX_STATE_ROOT and TRADING_MAX_APP_ROOT, and works in both login-service and foreground modes.
Pass --trust-local-tag only in offline/air-gapped checkouts without a canonical remote.
Pass --allow-online-backup with --restore-backup only to intentionally choose an earlier pre-stop online backup.
EOF
}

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
  die 65 "Python 3 is required"
}

resolve_abs_path() {
  local py
  py="$(resolve_python)"
  "$py" - "$1" <<'PY'
import sys
from pathlib import Path

print(Path(sys.argv[1]).expanduser().resolve(strict=False))
PY
}

commit_backend_rel() {
  local commit="${1:-HEAD}"
  local hub_migs
  hub_migs="$(git -C "$APP_ROOT" ls-tree --name-only "$commit" -- hub/backend/migrations/ 2>/dev/null || true)"
  if printf '%s\n' "$hub_migs" | grep -q '\.sql$' \
    && git -C "$APP_ROOT" cat-file -e "${commit}:hub/backend/src/trading_max/__init__.py" 2>/dev/null; then
    if [[ "$commit" != "HEAD" ]] || [[ -f "$APP_ROOT/hub/backend/src/trading_max/__init__.py" && ! -L "$APP_ROOT/hub/backend/src/trading_max/__init__.py" ]]; then
      printf '%s\n' "hub/backend"
      return 0
    fi
  fi
  printf '%s\n' "backend"
}

checkout_backend_rel() {
  commit_backend_rel "HEAD"
}

cleanup_stale_other_layout_pi() {
  local active_backend_rel="$1"
  local cleanup_backend_rel="${2:-}"
  if [[ -z "$cleanup_backend_rel" || "$cleanup_backend_rel" == "$active_backend_rel" ]]; then
    return 0
  fi
  if [[ "$cleanup_backend_rel" != "backend" && "$cleanup_backend_rel" != "hub/backend" ]]; then
    return 0
  fi
  local py
  py="$(resolve_python)"
  "$py" - "$APP_ROOT" "$active_backend_rel" "$cleanup_backend_rel" <<'PY'
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

app_root = Path(sys.argv[1]).resolve(strict=True)
active_rel = sys.argv[2]
cleanup_rel = sys.argv[3]
if cleanup_rel == active_rel or cleanup_rel not in {"backend", "hub/backend"}:
    raise SystemExit(0)

migs = subprocess.run(
    ["git", "-C", str(app_root), "ls-tree", "--name-only", "HEAD", "--", f"{cleanup_rel}/migrations/"],
    capture_output=True,
    text=True,
    check=False,
)
if migs.returncode != 0 or any(line.strip().endswith(".sql") for line in migs.stdout.splitlines()):
    raise SystemExit(0)

init_chk = subprocess.run(
    ["git", "-C", str(app_root), "cat-file", "-e", f"HEAD:{cleanup_rel}/src/trading_max/__init__.py"],
    capture_output=True,
    text=True,
    check=False,
)
if init_chk.returncode == 0:
    raise SystemExit(0)

rel_parts = Path(cleanup_rel).parts + ("src", "trading_max", "synthesis", "_pi", "node_modules")
cur = app_root
for part in rel_parts:
    cur = cur / part
    if not (cur.exists() or cur.is_symlink()):
        raise SystemExit(0)
    if cur.is_symlink():
        raise SystemExit(0)
    try:
        resolved = cur.resolve(strict=True)
    except OSError:
        raise SystemExit(0)
    if resolved != cur or app_root not in resolved.parents:
        raise SystemExit(0)

if not cur.is_dir():
    raise SystemExit(0)

shutil.rmtree(cur)
parent = cur.parent
while parent != app_root:
    if parent.is_symlink() or not parent.is_dir():
        break
    try:
        resolved_parent = parent.resolve(strict=True)
    except OSError:
        break
    if resolved_parent != parent or app_root not in resolved_parent.parents:
        break
    try:
        parent.rmdir()
    except OSError:
        break
    parent = parent.parent
PY
}

rollback_target_pi_cleanup_rel() {
  local active_backend_rel="${1:-}"
  if [[ "$TARGET_PI_NM_PREEXISTED" != "0" || "$TARGET_PI_NM_CREATED" != "1" ]]; then
    return 0
  fi
  if [[ -n "$TARGET_BACKEND_REL" && "$TARGET_BACKEND_REL" != "$active_backend_rel" ]]; then
    printf '%s\n' "$TARGET_BACKEND_REL"
  fi
}

target_pi_nm_stash_pending() {
  if [[ -z "$TARGET_PI_NM_STASH_DIR" ]]; then
    [[ "$TARGET_PI_NM_STASHED" == "1" || "$TARGET_PI_NM_RESTORING" == "1" ]]
    return $?
  fi
  if [[ -f "$TARGET_PI_NM_STASH_DIR/restored.ok" && ! -L "$TARGET_PI_NM_STASH_DIR/restored.ok" ]]; then
    return 1
  fi
  if [[ -e "$TARGET_PI_NM_STASH_DIR/node_modules" || -L "$TARGET_PI_NM_STASH_DIR/node_modules" || "$TARGET_PI_NM_STASHED" == "1" || "$TARGET_PI_NM_RESTORING" == "1" ]]; then
    return 0
  fi
  return 1
}

cleanup_owned_target_pi_restore_tmp_bash() {
  if [[ -z "$TARGET_PI_NM_RESTORE_TMP_DIR" ]]; then
    return 0
  fi
  local py
  py="$(resolve_python)"
  if "$py" - "$APP_ROOT" "$TARGET_BACKEND_REL" "$TX_ID" "$TARGET_PI_NM_STASH_SHA256" "$TARGET_PI_NM_RESTORE_TMP_DIR" "$TMP_WORK_DIR" <<'PY'
import sys
from pathlib import Path

fp_lib_dir = sys.argv[6]
if fp_lib_dir not in sys.path:
    sys.path.insert(0, fp_lib_dir)
import tm_fp_lib

ok = tm_fp_lib.cleanup_owned_target_pi_restore_tmp(
    Path(sys.argv[1]),
    sys.argv[2],
    sys.argv[3],
    sys.argv[4],
    sys.argv[5],
)
raise SystemExit(0 if ok else 1)
PY
  then
    TARGET_PI_NM_RESTORE_TMP_DIR=""
    return 0
  fi
  warn "Refusing to remove unverified target helper restore temp path: $TARGET_PI_NM_RESTORE_TMP_DIR"
  return 1
}

stash_preexisting_target_pi_nm() {
  if [[ "$TARGET_PI_NM_PREEXISTED" != "1" || -z "$TARGET_BACKEND_REL" || "$TARGET_BACKEND_REL" == "$PREVIOUS_BACKEND_REL" ]]; then
    return 0
  fi
  if [[ "$TARGET_BACKEND_REL" != "backend" && "$TARGET_BACKEND_REL" != "hub/backend" ]]; then
    return 1
  fi
  local target_pi_nm="$APP_ROOT/${TARGET_BACKEND_REL}/src/trading_max/synthesis/_pi/node_modules"
  if [[ ! -e "$target_pi_nm" && ! -L "$target_pi_nm" ]]; then
    return 0
  fi
  local py
  py="$(resolve_python)"
  if ! "$py" - "$APP_ROOT" "$TARGET_BACKEND_REL" <<'PY'
import sys
from pathlib import Path

app_root = Path(sys.argv[1]).resolve(strict=True)
target_backend_rel = sys.argv[2]
parent_parts = Path(target_backend_rel).parts + ("src", "trading_max", "synthesis", "_pi")
cur = app_root
for part in parent_parts:
    cur = cur / part
    if cur.is_symlink() or not cur.is_dir():
        raise SystemExit(f"unsafe target helper parent path: {cur}")
    resolved = cur.resolve(strict=True)
    if resolved != cur or app_root not in resolved.parents:
        raise SystemExit(f"target helper parent escapes checkout: {cur}")
PY
  then
    return 1
  fi
  local stash_dir="$GIT_DIR/upgrade-target-pi-${TX_ID}"
  if [[ -L "$stash_dir" ]]; then
    warn "Refusing symlink target helper stash path: $stash_dir"
    return 1
  fi
  mkdir -p "$stash_dir" || return 1
  chmod 700 "$stash_dir" || return 1
  TARGET_PI_NM_STASH_DIR="$stash_dir"
  TARGET_PI_NM_STASHED=0
  TARGET_PI_NM_STASH_SHA256=""
  TARGET_PI_NM_RESTORING=0
  TARGET_PI_NM_RESTORE_TMP_DIR=""
  write_journal "building" "" || {
    TARGET_PI_NM_STASH_DIR=""
    return 1
  }
  local script_file="$TMP_WORK_DIR/stash-target-helper.py"
  cat >"$script_file" <<'PY'
from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

fp_lib_dir = sys.argv[5]
if fp_lib_dir not in sys.path:
    sys.path.insert(0, fp_lib_dir)
import tm_fp_lib

app_root = Path(sys.argv[1]).resolve(strict=True)
target_backend_rel = sys.argv[2]
stash_dir = Path(sys.argv[3])
is_macos_host = sys.argv[4] == "1"

if target_backend_rel not in {"backend", "hub/backend"}:
    raise SystemExit(1)
if stash_dir.is_symlink() or not stash_dir.is_dir():
    raise SystemExit(1)

parent_parts = Path(target_backend_rel).parts + ("src", "trading_max", "synthesis", "_pi")
cur = app_root
for part in parent_parts:
    cur = cur / part
    if cur.is_symlink() or not cur.is_dir():
        raise SystemExit(f"unsafe target helper parent path: {cur}")
    resolved = cur.resolve(strict=True)
    if resolved != cur or app_root not in resolved.parents:
        raise SystemExit(f"target helper parent escapes checkout: {cur}")

src = cur / "node_modules"
if not (src.exists() or src.is_symlink()):
    raise SystemExit(1)

if src.is_symlink():
    kind = "symlink"
elif src.is_dir():
    kind = "dir"
elif src.is_file():
    kind = "file"
else:
    raise SystemExit(f"unsupported target helper entry type: {src}")

content_entries = tm_fp_lib.collect_entry_identity(src)
content_sha256 = tm_fp_lib.digest_entry_identity(content_entries)

stash_item = stash_dir / "node_modules"
partial_item = stash_dir / ".partial-node_modules"
manifest_path = stash_dir / "manifest.json"
if stash_item.exists() or stash_item.is_symlink():
    raise SystemExit(f"stash destination already exists: {stash_item}")
if partial_item.is_symlink() or partial_item.is_file():
    partial_item.unlink()
elif partial_item.is_dir():
    shutil.rmtree(partial_item)


def fsync_dir(path: Path) -> None:
    try:
        dfd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def write_manifest() -> None:
    payload = (
        json.dumps(
            {
                "complete": True,
                "backend_rel": target_backend_rel,
                "rel_path": f"{target_backend_rel}/src/trading_max/synthesis/_pi/node_modules",
                "kind": kind,
                "content_sha256": content_sha256,
                "entries": content_entries,
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8")
    tmp = stash_dir / f".manifest.{os.getpid()}.tmp"
    with tmp.open("wb") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, manifest_path)
    fsync_dir(stash_dir)
    fsync_dir(cur)


def copy_tree(src_dir: Path, dst_dir: Path) -> None:
    if is_macos_host and sys.platform == "darwin":
        res = subprocess.run(
            ["/bin/cp", "-cRp", str(src_dir), str(dst_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            return
        if dst_dir.is_symlink() or dst_dir.is_file():
            dst_dir.unlink()
        elif dst_dir.is_dir():
            shutil.rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir, symlinks=True)


try:
    os.rename(src, stash_item)
except OSError as exc:
    if exc.errno != errno.EXDEV:
        raise
    if kind == "symlink":
        os.symlink(os.readlink(src), partial_item)
        shutil.copystat(src, partial_item, follow_symlinks=False)
    elif kind == "dir":
        copy_tree(src, partial_item)
    else:
        shutil.copy2(src, partial_item, follow_symlinks=False)
    copied_entries = tm_fp_lib.collect_entry_identity(partial_item)
    if copied_entries != content_entries or tm_fp_lib.digest_entry_identity(copied_entries) != content_sha256:
        raise SystemExit(f"stashed target helper copy digest mismatch: {partial_item}")
    os.rename(partial_item, stash_item)
    write_manifest()
    if kind == "dir":
        shutil.rmtree(src)
    else:
        src.unlink()
    fsync_dir(cur)
else:
    write_manifest()
PY
  local macos_flag="0"
  if is_macos; then
    macos_flag="1"
  fi
  if ! run_supervised "stash-target-helper" "$APP_ROOT" "$py" "$script_file" "$APP_ROOT" "$TARGET_BACKEND_REL" "$stash_dir" "$macos_flag" "$TMP_WORK_DIR"; then
    rm -f "$script_file"
    return 1
  fi
  rm -f "$script_file"
  local stash_sha=""
  stash_sha="$("$py" - "$stash_dir/manifest.json" <<'PY' 2>/dev/null || true
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
if p.is_file() and not p.is_symlink():
    data = json.loads(p.read_text(encoding="utf-8"))
    print(str(data.get("content_sha256") or "").strip())
PY
)"
  if [[ -z "$stash_sha" ]]; then
    warn "Saved target helper manifest is missing content_sha256: $stash_dir/manifest.json"
    return 1
  fi
  TARGET_PI_NM_STASH_SHA256="$stash_sha"
  TARGET_PI_NM_STASHED=1
  write_journal "building" "" || return 1
  log "Saved preexisting target helper directory to $TARGET_PI_NM_STASH_DIR"
  return 0
}

restore_stashed_target_pi_nm() {
  if [[ -z "$TARGET_PI_NM_STASH_DIR" ]]; then
    if [[ "$TARGET_PI_NM_STASHED" == "1" || "$TARGET_PI_NM_RESTORING" == "1" ]]; then
      warn "Journal records stashed target helper directory, but stash path is missing"
      return 1
    fi
    return 0
  fi
  if [[ -L "$TARGET_PI_NM_STASH_DIR" ]]; then
    warn "Refusing symlink target helper stash path: $TARGET_PI_NM_STASH_DIR"
    return 1
  fi
  if [[ ! -d "$TARGET_PI_NM_STASH_DIR" ]]; then
    if [[ "$TARGET_PI_NM_STASHED" != "1" && "$TARGET_PI_NM_RESTORING" != "1" ]]; then
      return 0
    fi
    if [[ "$TARGET_PI_NM_RESTORING" != "1" || -z "$TARGET_PI_NM_STASH_SHA256" ]]; then
      warn "Saved preexisting target helper directory is missing: $TARGET_PI_NM_STASH_DIR"
      return 1
    fi
  fi
  if [[ -d "$TARGET_PI_NM_STASH_DIR" && -f "$TARGET_PI_NM_STASH_DIR/restored.ok" && ! -L "$TARGET_PI_NM_STASH_DIR/restored.ok" ]]; then
    if [[ -n "$TARGET_PI_NM_RESTORE_TMP_DIR" ]]; then
      cleanup_owned_target_pi_restore_tmp_bash || true
    fi
    return 0
  fi
  local active_backend_rel journal_phase py macos_flag
  active_backend_rel="$(checkout_backend_rel)"
  journal_phase="${CURRENT_JOURNAL_PHASE:-${RECOVER_PHASE:-rolling_back}}"
  py="$(resolve_python)"
  macos_flag="0"
  if is_macos; then
    macos_flag="1"
  fi
  local script_file="$TMP_WORK_DIR/restore-target-helper.py"
  local result_file="$TMP_WORK_DIR/restore-target-helper-result.json"
  rm -f "$result_file"
  cat >"$script_file" <<'PY'
from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

mode = sys.argv[1]
app_root = Path(sys.argv[2]).resolve(strict=True)
git_dir = Path(sys.argv[3]).resolve(strict=True)
active_backend_rel = sys.argv[4]
target_backend_rel = sys.argv[5]
stash_dir = Path(sys.argv[6])
stashed_recorded = sys.argv[7] == "1"
restoring_recorded = sys.argv[8] == "1"
recorded_sha256 = sys.argv[9].strip()
tx_id = sys.argv[10].strip()
recorded_restore_tmp_dir = sys.argv[11].strip()
is_macos_host = sys.argv[12] == "1"
fp_lib_dir = sys.argv[13]
result_file = Path(sys.argv[14])

if fp_lib_dir not in sys.path:
    sys.path.insert(0, fp_lib_dir)
import tm_fp_lib

if stash_dir.is_symlink():
    raise SystemExit(1)

restored_marker = stash_dir / "restored.ok"
if stash_dir.is_dir() and restored_marker.is_file() and not restored_marker.is_symlink():
    result_file.write_text(
        json.dumps(
            {
                "status": "done",
                "content_sha256": recorded_sha256,
                "target_backend_rel": target_backend_rel,
                "tmp_cleaned": True,
            }
        ),
        encoding="utf-8",
    )
    raise SystemExit(0)

manifest_path = stash_dir / "manifest.json"
manifest = {}
if stash_dir.is_dir() and manifest_path.is_file() and not manifest_path.is_symlink():
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise SystemExit(1)

manifest_backend_rel = str(manifest.get("backend_rel") or "").strip()
if manifest_backend_rel:
    if target_backend_rel and manifest_backend_rel != target_backend_rel:
        raise SystemExit(1)
    target_backend_rel = manifest_backend_rel

if target_backend_rel not in {"backend", "hub/backend"}:
    raise SystemExit(1)
if target_backend_rel == active_backend_rel:
    raise SystemExit(1)

manifest_sha256 = str(manifest.get("content_sha256") or "").strip()
if recorded_sha256 and manifest_sha256 and recorded_sha256 != manifest_sha256:
    raise SystemExit("target helper digest mismatch between journal and manifest")
expected_sha256 = recorded_sha256 or manifest_sha256
expected_entries: list[dict[str, object]] | None = None
if "entries" in manifest:
    raw_entries = manifest.get("entries")
    if not isinstance(raw_entries, list):
        raise SystemExit("invalid target helper identity manifest entries")
    entries_sha256 = tm_fp_lib.digest_entry_identity(raw_entries)
    if expected_sha256 and entries_sha256 != expected_sha256:
        raise SystemExit("target helper identity manifest digest mismatch")
    expected_sha256 = expected_sha256 or entries_sha256
    expected_entries = raw_entries

stash_item = stash_dir / "node_modules"
partial_item = stash_dir / ".partial-node_modules"
parent_parts = Path(target_backend_rel).parts + ("src", "trading_max", "synthesis", "_pi")


def fsync_dir(path: Path) -> None:
    try:
        dfd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def ensure_stash_dir_exists() -> None:
    if stash_dir.is_symlink():
        raise SystemExit(f"refusing symlink stash dir: {stash_dir}")
    if stash_dir.is_dir():
        return
    if stash_dir.exists():
        raise SystemExit(f"invalid non-directory stash path: {stash_dir}")
    if stash_dir.parent.resolve(strict=True) != git_dir:
        raise SystemExit(f"refusing to recreate stash dir outside git dir: {stash_dir}")
    os.mkdir(stash_dir, 0o700)
    fsync_dir(stash_dir.parent)


def mark_restored() -> None:
    ensure_stash_dir_exists()
    if partial_item.is_symlink() or partial_item.is_file():
        partial_item.unlink()
    elif partial_item.is_dir():
        shutil.rmtree(partial_item)
    tmp = stash_dir / f".restored.{os.getpid()}.tmp"
    with tmp.open("wb") as fh:
        fh.write(b"restored\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, restored_marker)
    fsync_dir(stash_dir)


def validate_existing_parent() -> Path | None:
    cur = app_root
    for part in parent_parts:
        cur = cur / part
        if cur.is_symlink():
            raise SystemExit(f"unsafe symlink in target helper restore path: {cur}")
        if not cur.exists():
            return None
        if not cur.is_dir():
            raise SystemExit(f"non-directory in target helper restore path: {cur}")
        resolved = cur.resolve(strict=True)
        if resolved != cur or app_root not in resolved.parents:
            raise SystemExit(f"target helper restore parent escapes checkout: {cur}")
    return cur


def ensure_safe_parent() -> Path:
    cur = app_root
    for part in parent_parts:
        cur = cur / part
        if cur.is_symlink():
            raise SystemExit(f"unsafe symlink in target helper restore path: {cur}")
        if cur.exists():
            if not cur.is_dir():
                raise SystemExit(f"non-directory in target helper restore path: {cur}")
            resolved = cur.resolve(strict=True)
            if resolved != cur or app_root not in resolved.parents:
                raise SystemExit(f"target helper restore parent escapes checkout: {cur}")
    cur.mkdir(parents=True, exist_ok=True)
    resolved_parent = cur.resolve(strict=True)
    if resolved_parent != cur or app_root not in resolved_parent.parents:
        raise SystemExit(f"target helper restore parent escapes checkout: {cur}")
    return cur


def entry_matches_expected(path: Path, sha_hex: str) -> bool:
    actual_entries = tm_fp_lib.collect_entry_identity(path)
    if tm_fp_lib.digest_entry_identity(actual_entries) != sha_hex:
        return False
    if expected_entries is not None and actual_entries != expected_entries:
        return False
    return True


def dst_matches_expected(sha_hex: str) -> bool:
    if not sha_hex:
        return False
    cur = validate_existing_parent()
    if cur is None:
        return False
    dst = cur / "node_modules"
    if not (dst.exists() or dst.is_symlink()):
        return False
    if not dst.is_symlink() and dst.is_dir():
        resolved_dst = dst.resolve(strict=True)
        if resolved_dst != dst or app_root not in resolved_dst.parents:
            raise SystemExit(f"target helper path escapes checkout: {dst}")
    try:
        return entry_matches_expected(dst, sha_hex)
    except OSError:
        return False


def remove_existing_dst(dst: Path) -> None:
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    elif dst.is_dir():
        resolved_dst = dst.resolve(strict=True)
        if resolved_dst != dst or app_root not in resolved_dst.parents:
            raise SystemExit(f"target helper path escapes checkout: {dst}")
        shutil.rmtree(dst)


def remove_stash_item() -> None:
    if not stash_dir.is_dir():
        return
    if stash_item.is_symlink() or stash_item.is_file():
        stash_item.unlink()
    elif stash_item.is_dir():
        shutil.rmtree(stash_item)


def copy_tree(src_dir: Path, dst_dir: Path) -> None:
    if is_macos_host and sys.platform == "darwin":
        res = subprocess.run(
            ["/bin/cp", "-cRp", str(src_dir), str(dst_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            return
        if dst_dir.is_symlink() or dst_dir.is_file():
            dst_dir.unlink()
        elif dst_dir.is_dir():
            shutil.rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir, symlinks=True)


def write_owner_marker(stage_dir: Path, sha_hex: str) -> None:
    payload = (
        json.dumps(
            {
                "transaction_id": tx_id,
                "backend_rel": target_backend_rel,
                "stash_sha256": sha_hex,
                "dir_name": stage_dir.name,
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8")
    tmp = stage_dir / f".owner.{os.getpid()}.tmp"
    with tmp.open("wb") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, stage_dir / ".tm-upgrade-owner.json")
    fsync_dir(stage_dir)


if mode == "prepare":
    if restoring_recorded and expected_sha256 and dst_matches_expected(expected_sha256):
        remove_stash_item()
        tmp_cleaned = tm_fp_lib.cleanup_owned_target_pi_restore_tmp(
            app_root,
            target_backend_rel,
            tx_id,
            expected_sha256,
            recorded_restore_tmp_dir,
        )
        mark_restored()
        result_file.write_text(
            json.dumps(
                {
                    "status": "done",
                    "content_sha256": expected_sha256,
                    "target_backend_rel": target_backend_rel,
                    "tmp_cleaned": tmp_cleaned,
                }
            ),
            encoding="utf-8",
        )
        raise SystemExit(0)

    if not stash_dir.is_dir() or not (stash_item.exists() or stash_item.is_symlink()):
        if stashed_recorded or restoring_recorded:
            raise SystemExit(f"stashed target helper is missing: {stash_item}")
        tmp_cleaned = tm_fp_lib.cleanup_owned_target_pi_restore_tmp(
            app_root,
            target_backend_rel,
            tx_id,
            expected_sha256,
            recorded_restore_tmp_dir,
        )
        mark_restored()
        result_file.write_text(
            json.dumps(
                {
                    "status": "done",
                    "content_sha256": "",
                    "target_backend_rel": target_backend_rel,
                    "tmp_cleaned": tmp_cleaned,
                }
            ),
            encoding="utf-8",
        )
        raise SystemExit(0)

    actual_entries = tm_fp_lib.collect_entry_identity(stash_item)
    actual_sha = tm_fp_lib.digest_entry_identity(actual_entries)
    if expected_sha256 and actual_sha != expected_sha256:
        raise SystemExit(f"stashed target helper digest mismatch: {stash_item}")
    if expected_entries is not None and actual_entries != expected_entries:
        raise SystemExit(f"stashed target helper identity mismatch: {stash_item}")
    result_file.write_text(
        json.dumps(
            {
                "status": "ready",
                "content_sha256": actual_sha,
                "target_backend_rel": target_backend_rel,
                "tmp_cleaned": False,
            }
        ),
        encoding="utf-8",
    )
    raise SystemExit(0)

if mode == "rename":
    if not stash_dir.is_dir() or not (stash_item.exists() or stash_item.is_symlink()):
        raise SystemExit(f"stashed target helper is missing: {stash_item}")
    tm_fp_lib.cleanup_owned_target_pi_restore_tmp(
        app_root,
        target_backend_rel,
        tx_id,
        expected_sha256,
        recorded_restore_tmp_dir,
    )
    cur = ensure_safe_parent()
    dst = cur / "node_modules"
    remove_existing_dst(dst)
    try:
        os.rename(stash_item, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        result_file.write_text(
            json.dumps({"status": "exdev", "parent_dir": str(cur)}),
            encoding="utf-8",
        )
        raise SystemExit(0)
    fsync_dir(cur)
    mark_restored()
    result_file.write_text(json.dumps({"status": "done"}), encoding="utf-8")
    raise SystemExit(0)

if mode == "cross_device":
    if not expected_sha256 or not recorded_restore_tmp_dir or not tx_id:
        raise SystemExit("missing required cross-device restore metadata")
    if not stash_dir.is_dir() or not (stash_item.exists() or stash_item.is_symlink()):
        raise SystemExit(f"stashed target helper is missing: {stash_item}")
    cur = ensure_safe_parent()
    stage_dir = Path(recorded_restore_tmp_dir)
    expected_prefix = f".tm-upgrade-restore-{tx_id}-"
    if stage_dir.parent.resolve(strict=True) != cur or not stage_dir.name.startswith(expected_prefix):
        raise SystemExit(f"invalid cross-device restore temp dir: {stage_dir}")
    os.mkdir(stage_dir, 0o700)
    write_owner_marker(stage_dir, expected_sha256)
    fsync_dir(cur)
    staged_item = stage_dir / "node_modules"
    dst = cur / "node_modules"
    try:
        if stash_item.is_symlink():
            os.symlink(os.readlink(stash_item), staged_item)
            shutil.copystat(stash_item, staged_item, follow_symlinks=False)
        elif stash_item.is_dir():
            copy_tree(stash_item, staged_item)
        elif stash_item.is_file():
            shutil.copy2(stash_item, staged_item, follow_symlinks=False)
        else:
            raise SystemExit(f"unsupported stashed target helper entry type: {stash_item}")
        if not entry_matches_expected(staged_item, expected_sha256):
            raise SystemExit(f"cross-device staged target helper digest mismatch: {staged_item}")
        remove_existing_dst(dst)
        os.rename(staged_item, dst)
        fsync_dir(cur)
    except BaseException:
        if not dst_matches_expected(expected_sha256):
            tm_fp_lib.cleanup_owned_target_pi_restore_tmp(
                app_root,
                target_backend_rel,
                tx_id,
                expected_sha256,
                str(stage_dir),
            )
        raise
    remove_stash_item()
    tm_fp_lib.cleanup_owned_target_pi_restore_tmp(
        app_root,
        target_backend_rel,
        tx_id,
        expected_sha256,
        str(stage_dir),
    )
    mark_restored()
    result_file.write_text(json.dumps({"status": "done"}), encoding="utf-8")
    raise SystemExit(0)

raise SystemExit(f"unsupported restore target helper mode: {mode}")
PY
  if ! run_supervised "restore-target-helper-prepare" "$APP_ROOT" "$py" "$script_file" "prepare" \
    "$APP_ROOT" "$GIT_DIR" "$active_backend_rel" "$TARGET_BACKEND_REL" "$TARGET_PI_NM_STASH_DIR" \
    "$TARGET_PI_NM_STASHED" "$TARGET_PI_NM_RESTORING" "$TARGET_PI_NM_STASH_SHA256" "$TX_ID" \
    "$TARGET_PI_NM_RESTORE_TMP_DIR" "$macos_flag" "$TMP_WORK_DIR" "$result_file"; then
    rm -f "$script_file" "$result_file"
    return 1
  fi
  local prep_json prep_status prep_sha prep_rel prep_tmp_cleaned
  prep_json="$(cat "$result_file")"
  prep_status="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("status",""))' "$prep_json")"
  prep_sha="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("content_sha256",""))' "$prep_json")"
  prep_rel="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("target_backend_rel",""))' "$prep_json")"
  prep_tmp_cleaned="$("$py" -c 'import json,sys; print("1" if json.loads(sys.argv[1]).get("tmp_cleaned") else "0")' "$prep_json")"
  if [[ -n "$prep_rel" && -z "$TARGET_BACKEND_REL" ]]; then
    TARGET_BACKEND_REL="$prep_rel"
  fi
  if [[ "$prep_status" == "done" ]]; then
    if [[ "$prep_tmp_cleaned" == "1" ]]; then
      TARGET_PI_NM_RESTORE_TMP_DIR=""
    fi
    rm -f "$script_file" "$result_file"
    log "Restored preexisting target helper directory from $TARGET_PI_NM_STASH_DIR"
    return 0
  fi
  if [[ "$prep_status" != "ready" || -z "$prep_sha" ]]; then
    rm -f "$script_file" "$result_file"
    return 1
  fi
  TARGET_PI_NM_STASH_SHA256="$prep_sha"
  TARGET_PI_NM_RESTORING=1
  if ! write_journal "$journal_phase" ""; then
    rm -f "$script_file" "$result_file"
    return 1
  fi
  rm -f "$result_file"
  if ! run_supervised "restore-target-helper" "$APP_ROOT" "$py" "$script_file" "rename" \
    "$APP_ROOT" "$GIT_DIR" "$active_backend_rel" "$prep_rel" "$TARGET_PI_NM_STASH_DIR" \
    "$TARGET_PI_NM_STASHED" "$TARGET_PI_NM_RESTORING" "$TARGET_PI_NM_STASH_SHA256" "$TX_ID" \
    "$TARGET_PI_NM_RESTORE_TMP_DIR" "$macos_flag" "$TMP_WORK_DIR" "$result_file"; then
    rm -f "$script_file" "$result_file"
    return 1
  fi
  local rename_json rename_status parent_dir
  rename_json="$(cat "$result_file")"
  rename_status="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("status",""))' "$rename_json")"
  if [[ "$rename_status" == "done" ]]; then
    TARGET_PI_NM_RESTORE_TMP_DIR=""
    rm -f "$script_file" "$result_file"
    log "Restored preexisting target helper directory from $TARGET_PI_NM_STASH_DIR"
    return 0
  fi
  if [[ "$rename_status" != "exdev" ]]; then
    rm -f "$script_file" "$result_file"
    return 1
  fi
  parent_dir="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("parent_dir",""))' "$rename_json")"
  local stage_dir=""
  stage_dir="$("$py" - "$parent_dir" "$TX_ID" <<'PY'
import secrets
import sys
from pathlib import Path

parent = Path(sys.argv[1])
tx_id = sys.argv[2]
for _ in range(64):
    cand = parent / f".tm-upgrade-restore-{tx_id}-{secrets.token_hex(8)}"
    if not (cand.exists() or cand.is_symlink()):
        print(str(cand))
        raise SystemExit(0)
raise SystemExit("failed to allocate unique cross-device restore temp dir")
PY
)" || {
    rm -f "$script_file" "$result_file"
    return 1
  }
  TARGET_PI_NM_RESTORE_TMP_DIR="$stage_dir"
  if ! write_journal "$journal_phase" ""; then
    rm -f "$script_file" "$result_file"
    return 1
  fi
  rm -f "$result_file"
  if ! run_supervised "restore-target-helper-cross-device" "$APP_ROOT" "$py" "$script_file" "cross_device" \
    "$APP_ROOT" "$GIT_DIR" "$active_backend_rel" "$prep_rel" "$TARGET_PI_NM_STASH_DIR" \
    "$TARGET_PI_NM_STASHED" "$TARGET_PI_NM_RESTORING" "$TARGET_PI_NM_STASH_SHA256" "$TX_ID" \
    "$TARGET_PI_NM_RESTORE_TMP_DIR" "$macos_flag" "$TMP_WORK_DIR" "$result_file"; then
    rm -f "$script_file" "$result_file"
    return 1
  fi
  TARGET_PI_NM_RESTORE_TMP_DIR=""
  rm -f "$script_file" "$result_file"
  log "Restored preexisting target helper directory from $TARGET_PI_NM_STASH_DIR"
  return 0
}

verify_checkout_runtime_for_commit() {
  local expected_commit="$1"
  local saved_dir="${2:-}"
  local runtime_source="${3:-}"
  local expected_web_build_id="${4:-}"
  if [[ -z "$expected_commit" ]]; then
    return 1
  fi
  local py
  py="$(resolve_python)"
  "$py" - "$APP_ROOT" "$expected_commit" "$saved_dir" "$runtime_source" "$expected_web_build_id" <<'PY'
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

app_root = Path(sys.argv[1]).resolve(strict=True)
expected_commit = sys.argv[2].strip()
saved_dir = Path(sys.argv[3]) if sys.argv[3].strip() else None
runtime_source = sys.argv[4].strip()
expected_web_build_id = sys.argv[5].strip()

head_res = subprocess.run(
    ["git", "-C", str(app_root), "rev-parse", "HEAD"],
    capture_output=True,
    text=True,
    check=False,
)
if head_res.returncode != 0 or head_res.stdout.strip() != expected_commit:
    raise SystemExit(1)

def commit_backend_rel(root: Path, commit: str) -> str:
    migs = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "--name-only", commit, "--", "hub/backend/migrations/"],
        capture_output=True,
        text=True,
        check=False,
    )
    init_chk = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", f"{commit}:hub/backend/src/trading_max/__init__.py"],
        capture_output=True,
        text=True,
        check=False,
    )
    if (
        migs.returncode == 0
        and any(line.strip().endswith(".sql") for line in migs.stdout.splitlines())
        and init_chk.returncode == 0
    ):
        return "hub/backend"
    return "backend"

backend_rel = commit_backend_rel(app_root, expected_commit)
tm_init = app_root / backend_rel / "src/trading_max/__init__.py"
if tm_init.is_symlink() or not tm_init.is_file():
    raise SystemExit(1)

build_id_path = app_root / "apps/web/.next/BUILD_ID"
server_js_path = app_root / "apps/web/.next/standalone/server.js"
legacy_helper = app_root / backend_rel / "src/trading_max/synthesis/_pi"
pi_marker_path = legacy_helper / "node_modules/@earendil-works/pi-ai/package.json"
venv_python = app_root / ".venv/bin/python"

if build_id_path.is_symlink() or not build_id_path.is_file():
    raise SystemExit(1)
build_id_val = build_id_path.read_text(encoding="utf-8").strip()
if not build_id_val:
    raise SystemExit(1)
if server_js_path.is_symlink() or not server_js_path.is_file():
    raise SystemExit(1)
if (legacy_helper / "package.json").is_file() and (pi_marker_path.is_symlink() or not pi_marker_path.is_file()):
    raise SystemExit(1)
if not venv_python.exists() or not os.access(venv_python, os.X_OK):
    raise SystemExit(1)

bid_verified = False

build_info_path = app_root / ".build-info.json"
if build_info_path.exists() or build_info_path.is_symlink():
    if build_info_path.is_symlink() or not build_info_path.is_file():
        raise SystemExit(1)
    try:
        binfo = json.loads(build_info_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise SystemExit(1)
    if not isinstance(binfo, dict):
        raise SystemExit(1)
    recorded_commit = str(binfo.get("git_commit") or "").strip()
    if recorded_commit and recorded_commit != expected_commit:
        raise SystemExit(1)
    if runtime_source == "rebuilt" and recorded_commit != expected_commit:
        raise SystemExit(1)
    recorded_bid = str(binfo.get("web_build_id") or "").strip()
    if recorded_bid:
        if recorded_bid != build_id_val:
            raise SystemExit(1)
        if recorded_commit == expected_commit:
            bid_verified = True
    elif runtime_source == "rebuilt":
        raise SystemExit(1)
elif runtime_source == "rebuilt":
    raise SystemExit(1)

if expected_web_build_id:
    if build_id_val != expected_web_build_id:
        raise SystemExit(1)
    bid_verified = True

if runtime_source != "rebuilt" and saved_dir is not None and not saved_dir.is_symlink() and (saved_dir / "manifest.json").is_file():
    try:
        smanifest = json.loads((saved_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise SystemExit(1)
    if not isinstance(smanifest, dict):
        raise SystemExit(1)
    if smanifest.get("complete"):
        saved_map = smanifest.get("saved") or {}
        if saved_map.get("apps/web/node_modules") and not (app_root / "apps/web/node_modules").is_dir():
            raise SystemExit(1)
        saved_bid_path = saved_dir / "apps/web/.next/BUILD_ID"
        if saved_bid_path.is_symlink() or not saved_bid_path.is_file():
            raise SystemExit(1)
        saved_bid_val = saved_bid_path.read_text(encoding="utf-8").strip()
        if not saved_bid_val or saved_bid_val != build_id_val:
            raise SystemExit(1)
        manifest_bid = str(smanifest.get("web_build_id") or "").strip()
        if manifest_bid and manifest_bid != saved_bid_val:
            raise SystemExit(1)
        bid_verified = True

if not bid_verified:
    raise SystemExit(1)

run_api = subprocess.run(
    ["git", "-C", str(app_root), "show", f"{expected_commit}:deploy/local/run-api.sh"],
    capture_output=True,
    text=True,
    check=False,
)
api_mod = ""
if run_api.returncode == 0:
    if re.search(r"(?:^|\s)-m\s+services\.api\.trading_max_api(?:\s|$)", run_api.stdout):
        api_mod = "services.api.trading_max_api"
    elif re.search(r"(?:^|\s)-m\s+trading_max_api(?:\s|$)", run_api.stdout):
        api_mod = "trading_max_api"

probe_env = os.environ.copy()
probe_env.pop("PYTHONPATH", None)
probe_code = (
    "import importlib, sys\n"
    "from pathlib import Path\n"
    "app_root = Path(sys.argv[1]).resolve()\n"
    "expected_src = (app_root / sys.argv[2] / 'src').resolve()\n"
    "api_mod = sys.argv[3]\n"
    "import trading_max\n"
    "tm_file = Path(trading_max.__file__).resolve()\n"
    "if expected_src not in tm_file.parents:\n"
    "    raise SystemExit(1)\n"
    "if api_mod:\n"
    "    mod = importlib.import_module(api_mod)\n"
    "    mod_file = Path(mod.__file__).resolve()\n"
    "    if app_root not in mod_file.parents:\n"
    "        raise SystemExit(1)\n"
)
probe = subprocess.run(
    [str(venv_python), "-c", probe_code, str(app_root), backend_rel, api_mod],
    cwd=str(app_root),
    env=probe_env,
    capture_output=True,
    text=True,
    check=False,
)
if probe.returncode != 0:
    raise SystemExit(1)
PY
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -h|--help)
        usage
        exit 0
        ;;
      --recover)
        if [[ "$ACTION" != "upgrade" && "$ACTION" != "recover" ]]; then
          printf 'Cannot combine --recover with --restore-backup\n' >&2
          usage >&2
          exit 64
        fi
        ACTION="recover"
        shift
        ;;
      --restore-backup)
        if [[ "$ACTION" != "upgrade" && "$ACTION" != "restore" ]]; then
          printf 'Cannot combine --restore-backup with --recover\n' >&2
          usage >&2
          exit 64
        fi
        if [[ $# -lt 2 || -z "$2" ]]; then
          usage >&2
          exit 64
        fi
        ACTION="restore"
        RESTORE_BACKUP_DIR="$2"
        shift 2
        ;;
      --restore-backup=*)
        if [[ "$ACTION" != "upgrade" && "$ACTION" != "restore" ]]; then
          printf 'Cannot combine --restore-backup with --recover\n' >&2
          usage >&2
          exit 64
        fi
        ACTION="restore"
        RESTORE_BACKUP_DIR="${1#--restore-backup=}"
        if [[ -z "$RESTORE_BACKUP_DIR" ]]; then
          usage >&2
          exit 64
        fi
        shift
        ;;
      --allow-online-backup)
        ALLOW_ONLINE_BACKUP=1
        shift
        ;;
      --trust-local-tag)
        TRUST_LOCAL_TAG="1"
        shift
        ;;
      --state-root)
        if [[ $# -lt 2 || -z "$2" ]]; then
          usage >&2
          exit 64
        fi
        EXPLICIT_STATE_ROOT="$2"
        shift 2
        ;;
      --state-root=*)
        EXPLICIT_STATE_ROOT="${1#--state-root=}"
        if [[ -z "$EXPLICIT_STATE_ROOT" ]]; then
          usage >&2
          exit 64
        fi
        shift
        ;;
      -*)
        printf 'Unknown option: %s\n' "$1" >&2
        usage >&2
        exit 64
        ;;
      *)
        if [[ -n "$TARGET_TAG" ]]; then
          printf 'Unexpected extra argument: %s\n' "$1" >&2
          usage >&2
          exit 64
        fi
        TARGET_TAG="$1"
        shift
        ;;
    esac
  done
  if [[ -n "$EXPLICIT_STATE_ROOT" || -n "${TRADING_MAX_STATE_ROOT:-}" ]]; then
    CALLER_SET_STATE_ROOT=1
  fi
  if [[ "$ALLOW_ONLINE_BACKUP" -eq 1 && "$ACTION" != "restore" ]]; then
    printf '%s\n' "--allow-online-backup can only be used with --restore-backup" >&2
    usage >&2
    exit 64
  fi
  if [[ "$ACTION" == "recover" || "$ACTION" == "restore" ]]; then
    if [[ -n "$TARGET_TAG" ]]; then
      printf 'Do not pass a release tag with --%s\n' "$ACTION" >&2
      usage >&2
      exit 64
    fi
  elif [[ -z "$TARGET_TAG" ]]; then
    usage >&2
    exit 64
  fi
}

is_macos() {
  [[ "$(uname -s)" == "Darwin" ]]
}

default_state_root() {
  if is_macos; then
    printf '%s\n' "$HOME/Library/Application Support/Trading Max"
  else
    printf '%s\n' "${XDG_DATA_HOME:-$HOME/.local/share}/trading-max"
  fi
}

state_ext_paths() {
  local sr_parent sr_name
  sr_parent="$(dirname "$STATE_ROOT")"
  sr_name="$(basename "$STATE_ROOT")"
  STATE_EXT_LOCK_FILE="${sr_parent}/.${sr_name}.trading-max-upgrade.lock"
  RESTORE_SWAP_FILE="${sr_parent}/.${sr_name}.trading-max-restore.json"
}

acquire_state_locks() {
  state_ext_paths
  if [[ -z "$STATE_EXT_LOCK_PID" ]]; then
    acquire_lock_file "$STATE_EXT_LOCK_FILE" "state-ext" STATE_EXT_LOCK_PID
  fi
  if [[ -d "$STATE_ROOT" && ! -L "$STATE_ROOT" && -z "$STATE_LOCK_PID" ]]; then
    mkdir -p "$STATE_ROOT/runtime"
    acquire_lock_file "$STATE_ROOT/runtime/upgrade.lock" "state" STATE_LOCK_PID
  fi
}

check_pending_restore_swap() {
  state_ext_paths
  if [[ -z "$RESTORE_SWAP_FILE" || ( ! -e "$RESTORE_SWAP_FILE" && ! -L "$RESTORE_SWAP_FILE" ) ]]; then
    return 0
  fi
  local py
  py="$(resolve_python)"
  local info=""
  if ! info="$("$py" - "$RESTORE_SWAP_FILE" "$CHECKOUT_JOURNAL_FILE" "$STATE_JOURNAL_FILE" "$STATE_ROOT" <<'PY'
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

swap_file = Path(sys.argv[1])
cj_path = Path(sys.argv[2]) if sys.argv[2] else None
sj_path = Path(sys.argv[3]) if sys.argv[3] else None
state_root = Path(sys.argv[4]).resolve(strict=False)

if swap_file.is_symlink() or not swap_file.is_file():
    raise SystemExit(f"invalid restore swap intent file: {swap_file}")
try:
    intent = json.loads(swap_file.read_text(encoding="utf-8"))
except (OSError, ValueError) as exc:
    raise SystemExit(f"unreadable restore swap intent file {swap_file}: {exc}") from exc

swap_id = str(intent.get("swap_id") or "")
stage = Path(str(intent.get("restore_stage") or "")) if intent.get("restore_stage") else None

def is_closed(jp: Path | None) -> bool:
    if jp is None or not jp.is_file():
        return False
    try:
        doc = json.loads(jp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return doc.get("phase") == "restored" and bool(swap_id) and doc.get("last_restored_swap_id") == swap_id

if is_closed(cj_path) and is_closed(sj_path) and state_root.is_dir() and (stage is None or not stage.exists()):
    swap_file.unlink(missing_ok=True)
    try:
        dfd = os.open(swap_file.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass
    print("CLEANED")
    raise SystemExit(0)

backup_dir = str(intent.get("backup_dir") or "<backup-dir>")
raise SystemExit(
    f"unfinished --restore-backup swap found ({swap_file}); "
    f"re-run: deploy/local/upgrade.sh --state-root {state_root!s} --restore-backup {backup_dir!s}"
)
PY
  )"; then
    die 65 "resolve the unfinished restore swap first"
  fi
}

acquire_lock_file() {
  local lock_path="$1"
  local label="$2"
  local pid_out_var="$3"
  local py
  py="$(resolve_python)"
  local stamp
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  local ready_file="$TMP_WORK_DIR/lock-${label}-ready"
  local err_file="$TMP_WORK_DIR/lock-${label}-err"
  local active_pgids_file="$TMP_WORK_DIR/active-pgids.json"
  rm -f "$ready_file" "$err_file"

  "$py" - "$lock_path" "$$" "$ready_file" "$TARGET_TAG" "$APP_ROOT" "$STATE_ROOT" "$stamp" "$TX_TOKEN" "$active_pgids_file" </dev/null >/dev/null 2>"$err_file" <<'PY' &
from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

lock_path = Path(sys.argv[1])
parent_pid = int(sys.argv[2])
ready_file = Path(sys.argv[3])
target_tag = sys.argv[4]
app_root = sys.argv[5]
state_root = sys.argv[6]
started_at = sys.argv[7]
tx_token = sys.argv[8]
active_pgids_file = Path(sys.argv[9])

if lock_path.is_symlink():
    print(f"refusing symlinked lock file ({lock_path})", file=sys.stderr)
    ready_file.write_text("ERR\n", encoding="utf-8")
    raise SystemExit(65)

lock_path.parent.mkdir(parents=True, exist_ok=True)
open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
fd = os.open(lock_path, open_flags, 0o600)
try:
    os.fchmod(fd, 0o600)
    os.set_inheritable(fd, False)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        holder = ""
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            holder = os.read(fd, 4096).decode("utf-8", errors="replace").strip()
        except OSError:
            pass
        print(f"another upgrade is already in progress ({lock_path}): {holder or 'locked'}", file=sys.stderr)
        ready_file.write_text("BUSY\n", encoding="utf-8")
        raise SystemExit(65)

    payload = json.dumps(
        {
            "pid": parent_pid,
            "role": "upgrade.sh",
            "started_at": started_at,
            "target_tag": target_tag,
            "app_root": app_root,
            "state_root": state_root,
            "tx_token": tx_token,
        }
    ).encode("utf-8")
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, payload + b"\n")
    os.fsync(fd)
    ready_file.write_text("OK\n", encoding="utf-8")

    stop = False
    def on_sig(_signum, _frame):
        global stop
        stop = True

    signal.signal(signal.SIGTERM, on_sig)
    signal.signal(signal.SIGINT, on_sig)

    def _parse_lstart_epoch(val: str) -> float | None:
        try:
            return datetime.strptime(" ".join(val.split()), "%a %b %d %H:%M:%S %Y").timestamp()
        except ValueError:
            return None

    def _live_in_pgids(entries: list[dict]) -> list[tuple[int, int]]:
        if not entries:
            return []
        pgid_min_epoch: dict[int, float] = {}
        for e in entries:
            raw_pg = e.get("pgid")
            if not raw_pg:
                continue
            pg_i = int(raw_pg)
            ep = float(e.get("started_epoch") or 0.0)
            if pg_i not in pgid_min_epoch or (ep and (not pgid_min_epoch[pg_i] or ep < pgid_min_epoch[pg_i])):
                pgid_min_epoch[pg_i] = ep
        if not pgid_min_epoch:
            return []
        res = subprocess.run(
            ["ps", "-axo", "pid=,pgid=,state=,lstart="],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            return []
        live: list[tuple[int, int]] = []
        for raw in res.stdout.splitlines():
            parts = raw.strip().split(None, 3)
            if len(parts) < 4:
                continue
            pid_s, pgid_s, state, rest = parts
            if state.startswith("Z") or not pid_s.isdigit() or not pgid_s.isdigit():
                continue
            pgid_i = int(pgid_s)
            if pgid_i not in pgid_min_epoch:
                continue
            min_ep = pgid_min_epoch[pgid_i]
            epoch = _parse_lstart_epoch(rest)
            if min_ep and epoch is not None and epoch + 5.0 < min_ep:
                continue
            live.append((int(pid_s), pgid_i))
        return live

    def _reap_active_children(*, wait_grace: bool) -> None:
        if not active_pgids_file.is_file():
            return
        try:
            entries = json.loads(active_pgids_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(entries, list) or not entries:
            return
        if wait_grace:
            # Give run_supervised a brief window to kill its child PGID first.
            time.sleep(0.15)
        live = _live_in_pgids(entries)
        if not live:
            return
        my_pg = os.getpgrp()
        for pgid in {pg for _, pg in live}:
            try:
                if pgid > 1 and pgid != my_pg:
                    os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for pid, _ in live:
            if pid != os.getpid():
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        deadline = time.monotonic() + 0.4
        while time.monotonic() < deadline:
            if not _live_in_pgids(entries):
                return
            time.sleep(0.05)
        deadline2 = time.monotonic() + 5.0
        while time.monotonic() < deadline2:
            cur_live = _live_in_pgids(entries)
            if not cur_live:
                return
            for pgid in {pg for _, pg in cur_live}:
                try:
                    if pgid > 1 and pgid != my_pg:
                        os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            for pid, _ in cur_live:
                if pid != os.getpid():
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            time.sleep(0.05)

    while not stop:
        if os.getppid() != parent_pid:
            _reap_active_children(wait_grace=True)
            break
        try:
            os.kill(parent_pid, 0)
        except ProcessLookupError:
            _reap_active_children(wait_grace=True)
            break
        time.sleep(0.1)
    if stop:
        _reap_active_children(wait_grace=False)
finally:
    os.close(fd)
PY
  local holder_pid="$!"
  local i=0
  local status=""
  until [[ -f "$ready_file" ]] && IFS= read -r status <"$ready_file"; do
    status=""
    if ! kill -0 "$holder_pid" 2>/dev/null; then
      break
    fi
    i=$((i + 1))
    if [[ "$i" -ge 100 ]]; then
      kill -TERM "$holder_pid" 2>/dev/null || true
      die 65 "timed out acquiring $label lock ($lock_path)"
    fi
    sleep 0.05
  done
  if [[ "$status" != "OK" ]]; then
    local err_msg=""
    if [[ -f "$err_file" ]]; then
      err_msg="$(cat "$err_file" 2>/dev/null || true)"
    fi
    wait "$holder_pid" 2>/dev/null || true
    die 65 "${err_msg:-failed to acquire $label lock ($lock_path)}"
  fi
  eval "$pid_out_var=\$holder_pid"
}

release_locks() {
  local pid
  for pid in "$STATE_LOCK_PID" "$STATE_EXT_LOCK_PID" "$CHECKOUT_LOCK_PID"; do
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      kill -TERM "$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null || true
    fi
  done
  STATE_LOCK_PID=""
  STATE_EXT_LOCK_PID=""
  CHECKOUT_LOCK_PID=""
}

run_supervised() {
  local role="$1"
  local work_cwd="$2"
  shift 2
  local py
  py="$(resolve_python)"
  local active_pgids_file="$TMP_WORK_DIR/active-pgids.json"
  "$py" - "$role" "$work_cwd" "$$" "$active_pgids_file" \
    "$CHECKOUT_JOURNAL_FILE" "$STATE_JOURNAL_FILE" "$@" <<'PY' || return $?
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

role = sys.argv[1]
work_cwd = sys.argv[2]
parent_pid = int(sys.argv[3])
active_pgids_file = Path(sys.argv[4])
sys.path.insert(0, str(active_pgids_file.parent))
import tm_fp_lib

journal_paths = [Path(p) for p in sys.argv[5:7] if p]
cmd = sys.argv[7:]

os.setpgid(0, 0)
my_pid = os.getpid()
my_pgid = os.getpgrp()
my_started_epoch = time.time()


def _proc_lstart(pid: int) -> str:
    res = subprocess.run(
        ["ps", "-p", str(pid), "-o", "lstart="],
        capture_output=True,
        text=True,
        check=False,
    )
    return " ".join(res.stdout.strip().split()) if res.returncode == 0 else ""


def _parse_lstart_epoch(val: str) -> float | None:
    try:
        return datetime.strptime(" ".join(val.split()), "%a %b %d %H:%M:%S %Y").timestamp()
    except ValueError:
        return None


my_entry = {
    "pid": my_pid,
    "pgid": my_pgid,
    "lstart": _proc_lstart(my_pid),
    "role": f"{role}-supervisor",
    "started_epoch": my_started_epoch,
}


def _atomic_write_json(dest: Path, data: object) -> None:
    raw = (json.dumps(data, indent=2) + "\n").encode("utf-8")
    tm_fp_lib.write_atomic(dest, raw)


def _read_active() -> list[dict]:
    if not active_pgids_file.is_file():
        return []
    try:
        data = json.loads(active_pgids_file.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _write_active(entries: list[dict], *, strict: bool) -> None:
    try:
        _atomic_write_json(active_pgids_file, entries)
    except OSError:
        if strict:
            raise
    for jp in journal_paths:
        if not jp.is_file():
            continue
        try:
            payload = json.loads(jp.read_text(encoding="utf-8"))
            payload["active_subprocesses"] = entries
            _atomic_write_json(jp, payload)
        except (OSError, ValueError):
            if strict:
                raise


def _update_active(
    *,
    prepend: list[dict] | None = None,
    remove_keys: set[tuple[object, object]] | None = None,
    strict: bool,
) -> None:
    existing = _read_active()
    rm = remove_keys or set()
    merged: list[dict] = []
    seen: set[tuple[object, object]] = set()
    for item in (prepend or []) + existing:
        key = (item.get("pid"), item.get("pgid"))
        if key in rm or key in seen:
            continue
        seen.add(key)
        merged.append(item)
    _write_active(merged, strict=strict)


def _parent_is_dead() -> bool:
    if os.getppid() != parent_pid:
        return True
    try:
        os.kill(parent_pid, 0)
    except ProcessLookupError:
        return True
    return False


def _live_group_members(target_pgid: int, started_epoch: float) -> list[int] | None:
    """Return all live non-zombie PIDs in target_pgid or attached under my_pid, or None if ps fails."""
    ps_proc = subprocess.Popen(
        ["ps", "-axo", "pid=,ppid=,pgid=,state=,lstart="],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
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
    """Ensure every process in target_pgid and child tree has exited. Returns True only if verified empty."""
    members = _live_group_members(target_pgid, started_epoch)
    if members == [] and (proc_obj is None or proc_obj.poll() is not None):
        return True

    if target_pgid > 1 and target_pgid != my_pgid:
        try:
            os.killpg(target_pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    if proc_obj is not None and proc_obj.poll() is None:
        try:
            os.kill(proc_obj.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    for cpid in members or []:
        if cpid != my_pid:
            try:
                os.kill(cpid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    grace_deadline = time.monotonic() + 0.25
    while time.monotonic() < grace_deadline:
        if proc_obj is not None and proc_obj.poll() is None:
            pass
        cur = _live_group_members(target_pgid, started_epoch)
        if cur == [] and (proc_obj is None or proc_obj.poll() is not None):
            return True
        if _parent_is_dead():
            break
        time.sleep(0.025)

    kill_deadline = time.monotonic() + 5.0
    while time.monotonic() < kill_deadline:
        if target_pgid > 1 and target_pgid != my_pgid:
            try:
                os.killpg(target_pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if proc_obj is not None and proc_obj.poll() is None:
            try:
                proc_obj.kill()
            except ProcessLookupError:
                pass
        cur = _live_group_members(target_pgid, started_epoch)
        if cur is not None:
            for cpid in cur:
                if cpid != my_pid:
                    try:
                        os.kill(cpid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        if proc_obj is not None and proc_obj.poll() is None:
            try:
                proc_obj.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                pass
        if cur == [] and (proc_obj is None or proc_obj.poll() is not None):
            return True
        time.sleep(0.05)

    if proc_obj is not None and proc_obj.poll() is None:
        try:
            proc_obj.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
    final = _live_group_members(target_pgid, started_epoch)
    return final == [] and (proc_obj is None or proc_obj.poll() is not None)


try:
    _update_active(prepend=[my_entry], strict=True)
except Exception as exc:
    print(f"failed to record active subprocess metadata before {role}: {exc}", file=sys.stderr)
    raise SystemExit(1)

proc: subprocess.Popen[bytes] | None = None
child_entry: dict | None = None
child_pgid = 0
child_started_epoch = my_started_epoch
child_cleared = False


def _on_sig(signum, _frame):
    global child_cleared
    if proc is not None:
        child_cleared = _reap_child_group(proc, child_pgid or proc.pid, child_started_epoch)
    raise SystemExit(128 + signum)


signal.signal(signal.SIGTERM, _on_sig)
signal.signal(signal.SIGINT, _on_sig)

try:
    child_started_epoch = time.time()
    journal_gate = subprocess.PIPE if role.startswith("backup-") or role == "restore-swap" else None
    proc = subprocess.Popen(cmd, cwd=work_cwd, preexec_fn=os.setpgrp, stdin=journal_gate)
    child_pgid = proc.pid
    child_entry = {
        "pid": proc.pid,
        "pgid": child_pgid,
        "lstart": _proc_lstart(proc.pid),
        "role": role,
        "started_epoch": child_started_epoch,
    }
    try:
        _update_active(prepend=[child_entry, my_entry], strict=True)
        if proc.stdin is not None:
            with proc.stdin:
                proc.stdin.write(b"ready\n")
    except Exception as exc:
        child_cleared = _reap_child_group(proc, child_pgid, child_started_epoch)
        print(f"failed to record child process group for {role}: {exc}", file=sys.stderr)
        raise SystemExit(1)

    while True:
        rc = proc.poll()
        if rc is not None:
            child_cleared = _reap_child_group(proc, child_pgid, child_started_epoch)
            if not child_cleared:
                print(
                    f"supervised subprocess {role} exited ({rc}) while processes remained active in pgid {child_pgid}; keeping record",
                    file=sys.stderr,
                )
                raise SystemExit(rc if rc != 0 else 1)
            raise SystemExit(rc)
        if _parent_is_dead():
            child_cleared = _reap_child_group(proc, child_pgid, child_started_epoch)
            raise SystemExit(137)
        time.sleep(0.05)
finally:
    if proc is not None and not child_cleared:
        child_cleared = _reap_child_group(proc, child_pgid or proc.pid, child_started_epoch)
    remove_set: set[tuple[object, object]] = {(my_entry["pid"], my_entry["pgid"])}
    if child_entry is not None and child_cleared:
        remove_set.add((child_entry["pid"], child_entry["pgid"]))
    _update_active(remove_keys=remove_set, strict=False)
PY
}

verify_recorded_subprocesses_exited() {
  local entries_json="$1"
  local tx_epoch="${2:-0}"
  local py
  py="$(resolve_python)"
  "$py" - "$entries_json" "$tx_epoch" <<'PY'
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

entries = json.loads(sys.argv[1] or "[]")
tx_epoch = float(sys.argv[2] or 0)
if not entries:
    raise SystemExit(0)

res = subprocess.run(
    ["ps", "-axo", "pid=,pgid=,state=,lstart=,comm="],
    capture_output=True,
    text=True,
    check=False,
)
if res.returncode != 0:
    raise SystemExit("failed to inspect running processes before recovery")

def parse_lstart(val: str) -> float | None:
    try:
        return datetime.strptime(" ".join(val.split()), "%a %b %d %H:%M:%S %Y").timestamp()
    except ValueError:
        return None

procs = []
for raw in res.stdout.splitlines():
    parts = raw.strip().split(None, 3)
    if len(parts) < 4:
        continue
    pid_s, pgid_s, state, rest = parts[0], parts[1], parts[2], parts[3]
    if state.startswith("Z"):
        continue
    toks = rest.split(None, 5)
    if len(toks) < 6:
        continue
    procs.append({
        "pid": pid_s,
        "pgid": pgid_s,
        "lstart": " ".join(toks[:5]),
        "comm": Path(toks[5]).name,
    })

active = []
for entry in entries:
    rec_pid = str(entry.get("pid") or "")
    rec_pgid = str(entry.get("pgid") or "")
    rec_lstart = " ".join(str(entry.get("lstart") or "").split())
    rec_epoch = float(entry.get("started_epoch") or tx_epoch or 0)
    for proc in procs:
        if rec_pid and proc["pid"] == rec_pid:
            if not rec_lstart or proc["lstart"] == rec_lstart:
                active.append(proc)
                continue
        if rec_pgid and proc["pgid"] == rec_pgid:
            p_epoch = parse_lstart(proc["lstart"])
            if rec_epoch and p_epoch is not None and p_epoch + 5.0 < rec_epoch:
                continue
            active.append(proc)

if active:
    desc = ", ".join(f"pid {p['pid']} (pgid {p['pgid']}, {p['comm']})" for p in active)
    raise SystemExit(f"previous upgrade subprocesses are still active: {desc}")
PY
}

write_journal() {
  local phase="$1"
  local last_error="${2:-}"
  local py
  py="$(resolve_python)"
  local active_pgids_file="${TMP_WORK_DIR:+$TMP_WORK_DIR/active-pgids.json}"
  local state_journal_arg="$STATE_JOURNAL_FILE"
  if [[ "$phase" == "restoring" && ! -d "$STATE_ROOT" ]]; then
    state_journal_arg=""
  fi
  local py_rc=0
  "$py" - "$phase" "$last_error" "$TX_ID" "$TX_TOKEN" "$TX_STARTED_EPOCH" \
    "$APP_ROOT" "$STATE_ROOT" "$MODE" "$LOADED_SERVICES" "$SAVED_PLISTS_DIR" \
    "$PREVIOUS_COMMIT" "$PREVIOUS_BRANCH" "$PREVIOUS_TAG" "$PREVIOUS_LABEL" "$CURRENT_VERSION" \
    "$TARGET_TAG" "$TARGET_COMMIT" "$TARGET_VERSION" "$ONLINE_BACKUP_DIR" "$BACKUP_DIR" \
    "$SAVED_RUNTIME_DIR" "$SAVED_RUNTIME_COMPLETE" "$SETUP_ENTERED" "$SETUP_SUCCEEDED" \
    "$CANDIDATE_WRITERS_STARTED" "$FOREGROUND_WAS_RUNNING" "$QUIESCENT_FINGERPRINT_FILE" \
    "$PREVIOUS_MIGRATIONS_FILE" "$ACTIVE_SUBPROCESSES_JSON" \
    "$CHECKOUT_JOURNAL_FILE" "$state_journal_arg" \
    "$QUIESCENT_FINGERPRINT_SHA256" "$ONLINE_FINGERPRINT_FILE" "$ONLINE_FINGERPRINT_SHA256" \
    "$RESTORE_SWAP_JSON" "$LAST_RESTORED_SWAP_ID" "$active_pgids_file" \
    "$PREVIOUS_BACKEND_REL" "$TARGET_BACKEND_REL" "$PREVIOUS_PI_NM_SAVED" "$PREVIOUS_RUNTIME_VERIFIED" \
    "$TARGET_PI_NM_PREEXISTED" "$TARGET_PI_NM_CREATED" "$PREVIOUS_RUNTIME_SOURCE" \
    "$PREVIOUS_VERIFIED_COMMIT" "$PREVIOUS_VERIFIED_WEB_BUILD_ID" \
    "$TARGET_PI_NM_STASH_DIR" "$TARGET_PI_NM_STASHED" \
    "$TARGET_PI_NM_STASH_SHA256" "$TARGET_PI_NM_RESTORING" "$TARGET_PI_NM_RESTORE_TMP_DIR" <<'PY' || py_rc=$?
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

(
    phase,
    last_error,
    tx_id,
    tx_token,
    tx_started_epoch,
    app_root,
    state_root,
    mode,
    loaded_services,
    saved_plists_dir,
    prev_commit,
    prev_branch,
    prev_tag,
    prev_label,
    current_version,
    target_tag,
    target_commit,
    target_version,
    online_backup_dir,
    backup_dir,
    saved_runtime_dir,
    saved_runtime_complete,
    setup_entered,
    setup_succeeded,
    candidate_writers_started,
    fg_was_running,
    quiescent_fp_file,
    prev_migrations_file,
    active_subprocesses_json,
    checkout_journal,
    state_journal,
    quiescent_fp_sha256,
    online_fp_file,
    online_fp_sha256,
    restore_swap_json,
    last_restored_swap_id,
    active_pgids_path_str,
    prev_backend_rel,
    target_backend_rel,
    prev_pi_nm_saved,
    prev_runtime_verified,
    target_pi_nm_preexisted,
    target_pi_nm_created,
    prev_runtime_source,
    prev_verified_commit,
    prev_verified_web_build_id,
    target_pi_nm_stash_dir,
    target_pi_nm_stashed,
    target_pi_nm_stash_sha256,
    target_pi_nm_restoring,
    target_pi_nm_restore_tmp_dir,
) = sys.argv[1:52]

sys.path.insert(0, str(Path(active_pgids_path_str).parent))
import tm_fp_lib

try:
    active_subprocesses = json.loads(active_subprocesses_json or "[]")
    if not isinstance(active_subprocesses, list):
        active_subprocesses = []
except ValueError:
    active_subprocesses = []

if active_pgids_path_str:
    ap_path = Path(active_pgids_path_str)
    if ap_path.is_file():
        try:
            disk_entries = json.loads(ap_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            disk_entries = []
        if isinstance(disk_entries, list) and disk_entries:
            seen_keys = {(item.get("pid"), item.get("pgid")) for item in active_subprocesses if isinstance(item, dict)}
            for item in disk_entries:
                if isinstance(item, dict):
                    k = (item.get("pid"), item.get("pgid"))
                    if k not in seen_keys:
                        seen_keys.add(k)
                        active_subprocesses.append(item)

restore_swap_obj = None
if restore_swap_json:
    try:
        restore_swap_obj = json.loads(restore_swap_json)
    except ValueError:
        restore_swap_obj = None

payload = {
    "transaction_id": tx_id,
    "tx_token": tx_token,
    "tx_started_epoch": float(tx_started_epoch) if tx_started_epoch else None,
    "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    "phase": phase,
    "last_error": last_error or None,
    "app_root": app_root,
    "state_root": state_root,
    "mode": mode,
    "loaded_services": loaded_services.split() if loaded_services else [],
    "saved_plists_dir": saved_plists_dir,
    "previous_commit": prev_commit,
    "previous_branch": prev_branch,
    "previous_tag": prev_tag,
    "previous_label": prev_label,
    "current_version": current_version,
    "target_tag": target_tag,
    "target_commit": target_commit,
    "target_version": target_version,
    "online_backup_dir": online_backup_dir,
    "backup_dir": backup_dir,
    "saved_runtime_dir": saved_runtime_dir,
    "saved_runtime_complete": saved_runtime_complete == "1",
    "previous_backend_rel": prev_backend_rel or None,
    "target_backend_rel": target_backend_rel or None,
    "previous_pi_nm_saved": prev_pi_nm_saved == "1",
    "target_pi_nm_preexisted": target_pi_nm_preexisted != "0",
    "target_pi_nm_created": target_pi_nm_created == "1",
    "target_pi_nm_stash_dir": target_pi_nm_stash_dir,
    "target_pi_nm_stashed": target_pi_nm_stashed == "1",
    "target_pi_nm_stash_sha256": target_pi_nm_stash_sha256 or "",
    "target_pi_nm_restoring": target_pi_nm_restoring == "1",
    "target_pi_nm_restore_tmp_dir": target_pi_nm_restore_tmp_dir or "",
    "previous_runtime_verified": prev_runtime_verified == "1",
    "previous_runtime_source": prev_runtime_source or None,
    "previous_verified_commit": prev_verified_commit or None,
    "previous_verified_web_build_id": prev_verified_web_build_id or None,
    "setup_entered": setup_entered == "1",
    "setup_succeeded": setup_succeeded == "1",
    "candidate_writers_started": candidate_writers_started == "1",
    "foreground_was_running": fg_was_running == "1",
    "quiescent_fingerprint_file": quiescent_fp_file,
    "quiescent_fingerprint_sha256": quiescent_fp_sha256 or None,
    "online_fingerprint_file": online_fp_file,
    "online_fingerprint_sha256": online_fp_sha256 or None,
    "previous_migrations_file": prev_migrations_file,
    "active_subprocesses": active_subprocesses,
    "restore_swap": restore_swap_obj,
    "last_restored_swap_id": last_restored_swap_id or None,
}
raw = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
for dest_str in (checkout_journal, state_journal):
    if not dest_str:
        continue
    dest = Path(dest_str)
    tm_fp_lib.write_atomic(dest, raw)
    try:
        dir_fd = os.open(dest.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass
PY
  if [[ "$py_rc" -ne 0 ]]; then
    return "$py_rc"
  fi
  CURRENT_JOURNAL_PHASE="$phase"
  return 0
}

cleanup_transaction_artifacts() {
  if [[ -n "$SAVED_RUNTIME_DIR" && -d "$SAVED_RUNTIME_DIR" ]]; then
    rm -rf "$SAVED_RUNTIME_DIR" || warn "Failed to remove temporary runtime backup $SAVED_RUNTIME_DIR (re-run --recover to retry cleanup)"
    if [[ ! -e "$SAVED_RUNTIME_DIR" ]]; then
      SAVED_RUNTIME_DIR=""
      SAVED_RUNTIME_COMPLETE=0
    fi
  fi
  if [[ -n "$SAVED_PLISTS_DIR" && -d "$SAVED_PLISTS_DIR" ]]; then
    rm -rf "$SAVED_PLISTS_DIR" || warn "Failed to remove temporary saved plists $SAVED_PLISTS_DIR (re-run --recover to retry cleanup)"
    if [[ ! -e "$SAVED_PLISTS_DIR" ]]; then
      SAVED_PLISTS_DIR=""
    fi
  fi
  if [[ -n "$TARGET_PI_NM_RESTORE_TMP_DIR" ]]; then
    cleanup_owned_target_pi_restore_tmp_bash || true
  fi
  if [[ -n "$TARGET_PI_NM_STASH_DIR" && ! -L "$TARGET_PI_NM_STASH_DIR" && -d "$TARGET_PI_NM_STASH_DIR" ]]; then
    rm -rf "$TARGET_PI_NM_STASH_DIR" || warn "Failed to remove temporary target helper backup $TARGET_PI_NM_STASH_DIR (re-run --recover to retry cleanup)"
    if [[ ! -e "$TARGET_PI_NM_STASH_DIR" ]]; then
      TARGET_PI_NM_STASH_DIR=""
      TARGET_PI_NM_STASHED=0
      TARGET_PI_NM_STASH_SHA256=""
      TARGET_PI_NM_RESTORING=0
    fi
  fi
  if [[ -n "$QUIESCENT_FINGERPRINT_FILE" && -f "$QUIESCENT_FINGERPRINT_FILE" ]]; then
    rm -f "$QUIESCENT_FINGERPRINT_FILE" || warn "Failed to remove quiescent fingerprint $QUIESCENT_FINGERPRINT_FILE"
  fi
  if [[ -n "$ONLINE_FINGERPRINT_FILE" && -f "$ONLINE_FINGERPRINT_FILE" ]]; then
    rm -f "$ONLINE_FINGERPRINT_FILE" || warn "Failed to remove online fingerprint $ONLINE_FINGERPRINT_FILE"
  fi
}

_write_fingerprint_lib() {
  local dest="$1"
  cat >"$dest" <<'PY'
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

SQLITE_MAGIC = b"SQLite format 3\x00"
SQLITE_SUFFIXES = {".db", ".sqlite", ".sqlite3"}
CHUNK_SIZE = 65536
INTERRUPTED_JOURNAL_TMP_RE = re.compile(r"^\.upgrade-journal\.json\.[1-9][0-9]*\.tmp\Z")

TRANSIENT_REL_PATHS = {
    Path("runtime/start.pid"),
    Path("runtime/start.meta"),
    Path("runtime/upgrade.lock"),
    Path("runtime/upgrade-journal.json"),
    Path("runtime/upgrade-history.jsonl"),
    Path("runtime/.start.init.flock"),
    Path("runtime/.start.init.lock"),
    Path(".publication.lock"),
}
EPHEMERAL_RUNTIME_FILES = {
    Path("runtime/worker-runtime.json"),
    Path("runtime/worker-sqlite.json"),
    Path("runtime/web-runtime.json"),
}


def write_atomic(dest: Path, raw: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    number = os.getpid()
    while True:
        tmp = dest.with_name(f".{dest.name}.{number}.tmp")
        try:
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            number += 1
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def sync_directory(path: Path, *, barrier: bool = True) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
        if barrier and sys.platform == "darwin":
            import fcntl
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    finally:
        os.close(fd)


def sync_replica(root: Path) -> None:
    for directory, _, names in os.walk(root, topdown=False, onerror=raise_walk_error):
        for name in names:
            file = Path(directory) / name
            if stat.S_ISREG(file.lstat().st_mode):
                with file.open("rb") as stream:
                    os.fsync(stream.fileno())
        sync_directory(Path(directory), barrier=False)
    sync_directory(root.parent)


def raise_walk_error(exc: OSError) -> None:
    raise exc


def is_transient(rel_path: Path) -> bool:
    if rel_path in TRANSIENT_REL_PATHS:
        return True
    if len(rel_path.parts) >= 2 and rel_path.parts[0] == "runtime" and rel_path.parts[1] == ".start.init.lock":
        return True
    return False


def is_interrupted_journal_tmp(root_dir: Path, rel_path: Path) -> bool:
    if len(rel_path.parts) != 2 or rel_path.parts[0] != "runtime":
        return False
    if INTERRUPTED_JOURNAL_TMP_RE.match(rel_path.name) is None:
        return False
    try:
        parent_st = os.lstat(root_dir / "runtime")
        st = os.lstat(root_dir / rel_path)
    except OSError:
        return False
    return stat.S_ISDIR(parent_st.st_mode) and stat.S_ISREG(st.st_mode)


def is_ephemeral_for_fingerprint(rel_path: Path) -> bool:
    if is_transient(rel_path) or rel_path in EPHEMERAL_RUNTIME_FILES:
        return True
    if rel_path.parts and rel_path.parts[0] == "logs":
        return True
    return False


def looks_like_sqlite_name(path: Path) -> bool:
    return path.name == "trading_max.db" or path.suffix.lower() in SQLITE_SUFFIXES


def has_sqlite_magic(path: Path) -> bool:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size < len(SQLITE_MAGIC):
            return False
        with path.open("rb") as handle:
            return handle.read(len(SQLITE_MAGIC)) == SQLITE_MAGIC
    except OSError:
        return False


def is_sqlite_db(path: Path) -> bool:
    return looks_like_sqlite_name(path) and has_sqlite_magic(path)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _feed_bytes(h: hashlib._Hash, tag: bytes, data: bytes) -> None:
    h.update(tag)
    h.update(len(data).to_bytes(8, "big"))
    if len(data) <= CHUNK_SIZE:
        h.update(data)
    else:
        mv = memoryview(data)
        for off in range(0, len(mv), CHUNK_SIZE):
            h.update(mv[off : off + CHUNK_SIZE])


def _identity_record(rel_path: str, path: Path, st: os.stat_result) -> dict[str, object]:
    mode = f"{stat.S_IMODE(st.st_mode):04o}"
    if stat.S_ISLNK(st.st_mode):
        return {
            "path": rel_path,
            "type": "symlink",
            "mode": mode,
            "target": os.readlink(path),
        }
    if stat.S_ISREG(st.st_mode):
        return {
            "path": rel_path,
            "type": "file",
            "mode": mode,
            "size": st.st_size,
            "sha256": sha256_file(path),
        }
    if stat.S_ISDIR(st.st_mode):
        return {
            "path": rel_path,
            "type": "dir",
            "mode": mode,
        }
    raise SystemExit(f"unsupported target helper entry type: {path}")


def collect_entry_identity(root: Path) -> list[dict[str, object]]:
    root_st = os.lstat(root)
    entries: list[dict[str, object]] = [_identity_record(".", root, root_st)]
    if not stat.S_ISDIR(root_st.st_mode):
        return entries
    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        cur_dir, rel_prefix = stack.pop()
        for name in sorted(os.listdir(cur_dir)):
            child = cur_dir / name
            rel_path = f"{rel_prefix}/{name}" if rel_prefix else name
            child_st = os.lstat(child)
            entries.append(_identity_record(rel_path, child, child_st))
            if stat.S_ISDIR(child_st.st_mode):
                stack.append((child, rel_path))
    entries[1:] = sorted(entries[1:], key=lambda item: os.fsencode(str(item["path"])))
    return entries


def digest_entry_identity(entries: list[dict[str, object]]) -> str:
    h = hashlib.sha256()
    _feed_bytes(h, b"V", b"identity-manifest-v1")
    for entry in entries:
        if not isinstance(entry, dict):
            raise SystemExit("invalid target helper identity entry")
        rel_path = entry.get("path")
        kind = entry.get("type")
        mode = entry.get("mode")
        if not isinstance(rel_path, str) or not isinstance(kind, str) or not isinstance(mode, str):
            raise SystemExit("invalid target helper identity entry fields")
        _feed_bytes(h, b"P", os.fsencode(rel_path))
        _feed_bytes(h, b"K", kind.encode("ascii"))
        _feed_bytes(h, b"M", mode.encode("ascii"))
        if kind == "file":
            size = entry.get("size")
            file_sha = entry.get("sha256")
            if not isinstance(size, int) or isinstance(size, bool) or not isinstance(file_sha, str):
                raise SystemExit("invalid target helper file identity entry")
            _feed_bytes(h, b"S", str(size).encode("ascii"))
            _feed_bytes(h, b"H", file_sha.encode("ascii"))
        elif kind == "symlink":
            target = entry.get("target")
            if not isinstance(target, str):
                raise SystemExit("invalid target helper symlink identity entry")
            _feed_bytes(h, b"T", os.fsencode(target))
        elif kind == "dir":
            pass
        else:
            raise SystemExit(f"unsupported target helper identity type: {kind}")
    return h.hexdigest()


def compute_entry_digest(root: Path) -> str:
    return digest_entry_identity(collect_entry_identity(root))


def cleanup_owned_target_pi_restore_tmp(
    app_root: Path,
    target_backend_rel: str,
    tx_id: str,
    expected_sha256: str,
    recorded_tmp_dir: str,
) -> bool:
    if not recorded_tmp_dir:
        return True
    tmp_path = Path(recorded_tmp_dir)
    if not (tmp_path.exists() or tmp_path.is_symlink()):
        return True
    if not tx_id or target_backend_rel not in {"backend", "hub/backend"}:
        return False
    try:
        resolved_root = app_root.resolve(strict=True)
    except OSError:
        return False
    parent_parts = Path(target_backend_rel).parts + ("src", "trading_max", "synthesis", "_pi")
    cur = resolved_root
    for part in parent_parts:
        cur = cur / part
        if cur.is_symlink() or not cur.is_dir():
            return False
        resolved_cur = cur.resolve(strict=True)
        if resolved_cur != cur or resolved_root not in resolved_cur.parents:
            return False
    if tmp_path.is_symlink() or not tmp_path.is_dir():
        return False
    try:
        if tmp_path.parent.resolve(strict=True) != cur:
            return False
        resolved_tmp = tmp_path.resolve(strict=True)
    except OSError:
        return False
    if resolved_tmp != cur / tmp_path.name or resolved_root not in resolved_tmp.parents:
        return False
    if not tmp_path.name.startswith(f".tm-upgrade-restore-{tx_id}-"):
        return False
    owner_path = resolved_tmp / ".tm-upgrade-owner.json"
    if owner_path.is_symlink() or not owner_path.is_file():
        return False
    try:
        owner = json.loads(owner_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(owner, dict):
        return False
    if owner.get("transaction_id") != tx_id:
        return False
    if owner.get("backend_rel") != target_backend_rel:
        return False
    if owner.get("dir_name") != tmp_path.name:
        return False
    if expected_sha256 and owner.get("stash_sha256") != expected_sha256:
        return False
    shutil.rmtree(resolved_tmp)
    try:
        dfd = os.open(cur, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass
    return True


def _feed_cell(h: hashlib._Hash, val: object) -> None:
    if val is None:
        h.update(b"N")
    elif isinstance(val, int):
        _feed_bytes(h, b"I", str(val).encode("ascii"))
    elif isinstance(val, float):
        _feed_bytes(h, b"F", repr(val).encode("ascii"))
    elif isinstance(val, str):
        _feed_bytes(h, b"S", val.encode("utf-8"))
    elif isinstance(val, (bytes, bytearray, memoryview)):
        mv = memoryview(val).cast("B")
        h.update(b"B")
        h.update(len(mv).to_bytes(8, "big"))
        for off in range(0, len(mv), CHUNK_SIZE):
            h.update(mv[off : off + CHUNK_SIZE])
    else:
        _feed_bytes(h, b"O", f"{type(val).__name__}:{val}".encode("utf-8"))


def hash_sqlite_tables(conn: sqlite3.Connection) -> dict[str, str]:
    """Stream-hash every non-system table deterministically with O(1)-row memory usage."""
    table_names = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    hashes: dict[str, str] = {}
    for tbl in table_names:
        quoted = '"' + tbl.replace('"', '""') + '"'
        try:
            cur = conn.execute(f"SELECT * FROM {quoted} ORDER BY rowid")
        except sqlite3.OperationalError:
            # WITHOUT ROWID (or virtual) table: order by PRIMARY KEY columns to stream along B-tree index.
            tinfo = conn.execute(f"PRAGMA table_info({quoted})").fetchall()
            pk_cols = [row[1] for row in sorted((r for r in tinfo if r[5] > 0), key=lambda r: r[5])]
            if pk_cols:
                order_expr = ", ".join('"' + c.replace('"', '""') + '"' for c in pk_cols)
                cur = conn.execute(f"SELECT * FROM {quoted} ORDER BY {order_expr}")
            elif tinfo:
                order_expr = ", ".join(str(idx) for idx in range(1, len(tinfo) + 1))
                cur = conn.execute(f"SELECT * FROM {quoted} ORDER BY {order_expr}")
            else:
                cur = conn.execute(f"SELECT * FROM {quoted}")
        cols = [d[0] for d in (cur.description or [])]
        h = hashlib.sha256()
        h.update(b"C")
        h.update(len(cols).to_bytes(4, "big"))
        for col in cols:
            _feed_bytes(h, b"K", col.encode("utf-8"))
        row_count = 0
        for row in cur:
            h.update(b"R")
            for cell in row:
                _feed_cell(h, cell)
            row_count += 1
        cur.close()
        h.update(b"E")
        h.update(row_count.to_bytes(8, "big"))
        hashes[tbl] = h.hexdigest()
    return hashes


def checkout_backend_rel(app_root: Path) -> str:
    migs = subprocess.run(
        ["git", "-C", str(app_root), "ls-tree", "--name-only", "HEAD", "--", "hub/backend/migrations/"],
        capture_output=True,
        text=True,
        check=False,
    )
    init_chk = subprocess.run(
        ["git", "-C", str(app_root), "cat-file", "-e", "HEAD:hub/backend/src/trading_max/__init__.py"],
        capture_output=True,
        text=True,
        check=False,
    )
    hub_init = app_root / "hub/backend/src/trading_max/__init__.py"
    if (
        migs.returncode == 0
        and any(item.strip().endswith(".sql") for item in migs.stdout.splitlines())
        and init_chk.returncode == 0
        and hub_init.is_file()
        and not hub_init.is_symlink()
    ):
        return "hub/backend"
    return "backend"


def commit_migrations(app_root: Path, commit: str) -> set[str]:
    for rel in ("hub/backend/migrations/", "backend/migrations/"):
        files = subprocess.check_output(
            ["git", "-C", str(app_root), "ls-tree", "--name-only", commit, "--", rel],
            text=True,
        ).splitlines()
        migs = {Path(item).name for item in files if item.strip().endswith(".sql")}
        if migs:
            return migs
    return set()


def verify_snapshot_readonly(root_dir: Path, app_root: Path, env_values: dict[str, str]) -> None:
    """Verify latest.json, snapshot manifest, and referenced artifacts without creating .publication.lock."""
    latest_path = root_dir / "latest.json"
    if not latest_path.is_file():
        snapshots = root_dir / "snapshots"
        if snapshots.is_dir():
            for run in snapshots.iterdir():
                if (run / "manifest.json").is_file() and not (run / ".pending-publication").exists():
                    raise SystemExit(f"missing snapshot pointer latest.json despite published snapshot {run.name}")
        return
    backend_rel = checkout_backend_rel(app_root)
    for candidate in (
        app_root / backend_rel / "src",
        app_root / "hub/backend/src",
        app_root / "backend/src",
    ):
        if (candidate / "trading_max" / "__init__.py").is_file():
            backend_src = str(candidate)
            if backend_src not in sys.path:
                sys.path.insert(0, backend_src)
            break
    from trading_max.domain import SnapshotManifest
    from trading_max.infrastructure import ContentAddressedArtifactStore, compressed_json

    latest_raw = latest_path.read_bytes()
    latest_ptr = json.loads(latest_raw.decode("utf-8"))
    run_id = latest_ptr.get("run_id") if isinstance(latest_ptr, dict) else None
    if not isinstance(run_id, str) or not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
        raise SystemExit(f"invalid run_id in latest.json: {run_id!r}")
    run_dir = root_dir / "snapshots" / run_id
    if (run_dir / ".pending-publication").exists():
        raise SystemExit(f"snapshot {run_id} has incomplete publication marker")
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        raise SystemExit(f"snapshot manifest missing: {manifest_path}")
    decoded_bytes = compressed_json.decode(manifest_path.read_bytes())
    manifest = SnapshotManifest.model_validate_json(decoded_bytes)
    if manifest.run_id != run_id:
        raise SystemExit("snapshot manifest run_id mismatch")
    canonical = json.dumps(
        manifest.model_dump(mode="json", by_alias=False),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    expected_digest = latest_ptr.get("manifest_sha256")
    if not expected_digest:
        raise SystemExit("snapshot pointer latest.json is missing manifest_sha256")
    if hashlib.sha256(canonical).hexdigest() != expected_digest:
        raise SystemExit("snapshot manifest sha256 mismatch")

    art_mode = env_values.get("TRADING_MAX_ARTIFACT_STORAGE") or None
    hist_mode = env_values.get("TRADING_MAX_HISTORY_STORAGE") or None
    art_store = ContentAddressedArtifactStore(
        root_dir / "artifacts",
        history_mode=hist_mode,
        storage_mode=art_mode,
    )
    for ref in manifest.artifacts:
        art_store.get_ref(ref.artifact_id)


def compute_backup_fingerprint(root_dir: Path) -> dict:
    """Compute a complete streaming fingerprint of all SQLite DBs and protected files in a backup directory."""
    dbs_fp: dict[str, dict] = {}
    files_fp: dict[str, str] = {}
    for r_str, d_names, f_names in os.walk(root_dir, followlinks=False, onerror=raise_walk_error):
        rp = Path(r_str)
        for dn in sorted(d_names):
            if (rp / dn).is_symlink():
                raise SystemExit(f"refusing symlinked directory in backup: {rp / dn}")
        for fn in sorted(f_names):
            p = rp / fn
            if p.is_symlink():
                raise SystemExit(f"refusing symlink in backup: {p}")
            st = p.lstat()
            if not stat.S_ISREG(st.st_mode):
                continue
            rel_p = p.relative_to(root_dir)
            if looks_like_sqlite_name(p):
                if not has_sqlite_magic(p):
                    raise SystemExit(f"corrupt or non-SQLite database file in backup: {rel_p}")
                for suf in ("-wal", "-shm", "-journal"):
                    side = p.with_name(p.name + suf)
                    if side.exists():
                        raise SystemExit(f"backup contains uncheckpointed SQLite sidecar: {side}")
                rel_db = str(rel_p)
                with closing(sqlite3.connect(f"{p.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
                    integrity = conn.execute("PRAGMA integrity_check").fetchall()
                    if integrity != [("ok",)]:
                        raise RuntimeError(f"backup SQLite integrity failed for {rel_db}: {integrity}")
                    ddl = [
                        list(r)
                        for r in conn.execute(
                            "SELECT type, name, tbl_name, coalesce(sql, '') FROM sqlite_master ORDER BY type, name"
                        ).fetchall()
                    ]
                    user_ver = conn.execute("PRAGMA user_version").fetchone()[0]
                    migrations = []
                    has_mig = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
                    ).fetchone()
                    if has_mig:
                        migrations = [
                            r[0]
                            for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
                        ]
                    tables = hash_sqlite_tables(conn)
                dbs_fp[rel_db] = {
                    "ddl": ddl,
                    "user_version": user_ver,
                    "migrations": migrations,
                    "tables": tables,
                    "file_sha256": sha256_file(p),
                    "size": st.st_size,
                }
            elif not is_ephemeral_for_fingerprint(rel_p):
                files_fp[str(rel_p)] = sha256_file(p)
    latest_path = root_dir / "latest.json"
    env_p = root_dir / "secrets/trading_max.env"
    return {
        "format": "streaming-v1",
        "dbs": dbs_fp,
        "files": files_fp,
        "latest_sha256": sha256_file(latest_path) if latest_path.is_file() else None,
        "env_sha256": sha256_file(env_p) if env_p.is_file() else None,
    }


def verify_dir_against_fingerprint(root_dir: Path, expected_fp: dict, *, label: str = "backup") -> None:
    """Strictly verify root_dir matches every DB, table digest, file digest, latest.json, and env digest in expected_fp."""
    actual_fp = compute_backup_fingerprint(root_dir)
    exp_dbs = expected_fp.get("dbs") or {}
    act_dbs = actual_fp.get("dbs") or {}
    for rel_db, exp_info in sorted(exp_dbs.items()):
        if rel_db not in act_dbs:
            raise SystemExit(f"{label} is missing committed SQLite database: {rel_db}")
        act_info = act_dbs[rel_db]
        if exp_info.get("file_sha256") and act_info.get("file_sha256") != exp_info["file_sha256"]:
            raise SystemExit(f"{label} SQLite database content hash mismatch: {rel_db}")
        if act_info["ddl"] != exp_info["ddl"] or act_info["user_version"] != exp_info["user_version"]:
            raise SystemExit(f"{label} SQLite database schema mismatch: {rel_db}")
        if act_info["migrations"] != exp_info["migrations"]:
            raise SystemExit(f"{label} SQLite database migrations mismatch: {rel_db}")
        if act_info["tables"] != exp_info["tables"]:
            raise SystemExit(f"{label} SQLite database table rows mismatch: {rel_db}")
    for rel_db in sorted(act_dbs):
        if rel_db not in exp_dbs:
            raise SystemExit(f"{label} contains unexpected SQLite database: {rel_db}")

    exp_files = expected_fp.get("files") or {}
    act_files = actual_fp.get("files") or {}
    for rel_f, exp_sha in sorted(exp_files.items()):
        if rel_f not in act_files:
            raise SystemExit(f"{label} is missing committed protected file: {rel_f}")
        if act_files[rel_f] != exp_sha:
            raise SystemExit(f"{label} protected file hash mismatch: {rel_f}")
    for rel_f in sorted(act_files):
        if rel_f not in exp_files:
            raise SystemExit(f"{label} contains unexpected protected file: {rel_f}")

    if actual_fp.get("latest_sha256") != expected_fp.get("latest_sha256"):
        if expected_fp.get("latest_sha256") is not None and actual_fp.get("latest_sha256") is None:
            raise SystemExit(f"{label} is missing committed snapshot pointer latest.json")
        raise SystemExit(f"{label} latest.json snapshot pointer does not match committed backup manifest")
    if actual_fp.get("env_sha256") != expected_fp.get("env_sha256"):
        raise SystemExit(f"{label} secrets/trading_max.env does not match committed backup manifest")
PY
}

append_audit_record() {
  local action="$1"
  local details_json="${2:-}"
  if [[ -z "$details_json" ]]; then
    details_json="{}"
  fi
  local py
  py="$(resolve_python)"
  local checkout_hist=""
  local state_hist=""
  if [[ -n "$GIT_DIR" ]]; then
    checkout_hist="$GIT_DIR/trading-max-upgrade-history.jsonl"
  fi
  if [[ -n "$STATE_ROOT" ]]; then
    state_hist="$STATE_ROOT/runtime/upgrade-history.jsonl"
  fi
  "$py" - "$action" "$details_json" "$TX_ID" "$APP_ROOT" "$STATE_ROOT" "$MODE" \
    "$PREVIOUS_LABEL" "$PREVIOUS_COMMIT" "$TARGET_TAG" "$TARGET_COMMIT" \
    "$checkout_hist" "$state_hist" <<'PY'
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

(
    action,
    details_json,
    tx_id,
    app_root,
    state_root,
    mode,
    prev_label,
    prev_commit,
    target_tag,
    target_commit,
    checkout_hist,
    state_hist,
) = sys.argv[1:13]

details_obj = json.loads(details_json or "{}")
dedup_swap_id = details_obj.get("swap_id") if isinstance(details_obj, dict) else None
record = {
    "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    "action": action,
    "transaction_id": tx_id or None,
    "app_root": app_root,
    "state_root": state_root,
    "mode": mode,
    "previous_label": prev_label or None,
    "previous_commit": prev_commit or None,
    "target_tag": target_tag or None,
    "target_commit": target_commit or None,
    "details": details_obj,
}
line = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
for dest_str in (checkout_hist, state_hist):
    if not dest_str:
        continue
    dest = Path(dest_str)
    if dedup_swap_id and dest.is_file():
        already = False
        try:
            for existing_line in dest.read_text(encoding="utf-8").splitlines():
                if not existing_line.strip():
                    continue
                try:
                    existing_rec = json.loads(existing_line)
                except ValueError:
                    continue
                if (
                    existing_rec.get("action") == action
                    and isinstance(existing_rec.get("details"), dict)
                    and existing_rec["details"].get("swap_id") == dedup_swap_id
                ):
                    already = True
                    break
        except OSError:
            pass
        if already:
            continue
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(dest, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)
PY
}

check_unfinished_journal() {
  local journal_path="$1"
  if [[ -z "$journal_path" || ! -f "$journal_path" ]]; then
    return 0
  fi
  local py
  py="$(resolve_python)"
  if ! "$py" - "$journal_path" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
data = json.loads(path.read_text(encoding="utf-8"))
phase = data.get("phase")
if phase in {"completed", "rolled_back", "restored"}:
    raise SystemExit(0)
print(
    f"unfinished or blocked upgrade journal found ({path}):\n"
    f"  transaction_id: {data.get('transaction_id')}\n"
    f"  phase:          {phase}\n"
    f"  previous:       {data.get('previous_label')} ({data.get('previous_commit')})\n"
    f"  target:         {data.get('target_tag')} ({data.get('target_commit')})\n"
    f"  state_root:     {data.get('state_root')}\n"
    f"  backup_dir:     {data.get('backup_dir') or 'none'}\n"
    f"  online_backup:  {data.get('online_backup_dir') or 'none'}\n"
    f"  error:          {data.get('last_error') or 'interrupted'}",
    file=sys.stderr,
)
raise SystemExit(1)
PY
  then
    die 65 "resolve the unfinished upgrade first (run deploy/local/upgrade.sh --recover or --restore-backup <backup-dir>)"
  fi
}

is_trading_max_checkout_root() {
  local dir="$1"
  [[ -d "$dir" && -f "$dir/pyproject.toml" && -f "$dir/VERSION" && -d "$dir/deploy/local" ]] || return 1
  grep -Eq '^[[:space:]]*name[[:space:]]*=[[:space:]]*"trading-max"[[:space:]]*$' "$dir/pyproject.toml" || return 1
  if [[ -f "$dir/hub/backend/src/trading_max/__init__.py" && -d "$dir/hub/backend/migrations" ]]; then
    return 0
  fi
  if [[ -f "$dir/backend/src/trading_max/__init__.py" && -d "$dir/backend/migrations" ]]; then
    return 0
  fi
  return 1
}

check_checkout_root() {
  if ! command -v git >/dev/null 2>&1; then
    die 65 "git is required"
  fi
  local in_checkout_root=""
  local script_git_top=""
  if script_git_top="$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel 2>/dev/null)"; then
    script_git_top="$(cd "$script_git_top" && pwd -P)"
    if [[ "$SCRIPT_PATH" == "$script_git_top/deploy/local/upgrade.sh" ]] && is_trading_max_checkout_root "$script_git_top"; then
      in_checkout_root="$script_git_top"
    fi
  fi

  local top_level=""
  if [[ -n "$APP_ROOT_OVERRIDE" ]]; then
    if [[ ! -d "$APP_ROOT_OVERRIDE" ]]; then
      die 65 "TRADING_MAX_APP_ROOT is not a directory: $APP_ROOT_OVERRIDE"
    fi
    local cand_root
    cand_root="$(cd "$APP_ROOT_OVERRIDE" && pwd -P)"
    if ! top_level="$(git -C "$cand_root" rev-parse --show-toplevel 2>/dev/null)"; then
      die 65 "not a Git checkout: $cand_root"
    fi
    top_level="$(cd "$top_level" && pwd -P)"
    if [[ "$top_level" != "$cand_root" ]]; then
      die 65 "TRADING_MAX_APP_ROOT must point to the repository root checkout: $top_level"
    fi
    if ! is_trading_max_checkout_root "$cand_root"; then
      die 65 "not a Trading Max checkout: $cand_root"
    fi
    if [[ -n "$in_checkout_root" && "$cand_root" != "$in_checkout_root" ]]; then
      die 65 "TRADING_MAX_APP_ROOT ($cand_root) conflicts with checkout script root ($in_checkout_root); unset TRADING_MAX_APP_ROOT or run a standalone copy of upgrade.sh"
    fi
    APP_ROOT="$cand_root"
  else
    if [[ -z "$APP_ROOT" || ! -d "$APP_ROOT" ]]; then
      die 65 "not a Git checkout: ${APP_ROOT:-$SCRIPT_DIR}"
    fi
    APP_ROOT="$(cd "$APP_ROOT" && pwd -P)"
    if ! top_level="$(git -C "$APP_ROOT" rev-parse --show-toplevel 2>/dev/null)"; then
      die 65 "not a Git checkout: $APP_ROOT"
    fi
    top_level="$(cd "$top_level" && pwd -P)"
    if [[ "$top_level" != "$APP_ROOT" ]]; then
      die 65 "run upgrade.sh from the repository root checkout: $top_level"
    fi
    if ! is_trading_max_checkout_root "$APP_ROOT"; then
      die 65 "not a Trading Max checkout: $APP_ROOT"
    fi
  fi

  local raw_git_dir
  raw_git_dir="$(git -C "$APP_ROOT" rev-parse --git-dir)"
  if [[ "$raw_git_dir" == /* ]]; then
    GIT_DIR="$(cd "$raw_git_dir" && pwd -P)"
  else
    GIT_DIR="$(cd "$APP_ROOT/$raw_git_dir" && pwd -P)"
  fi
  CHECKOUT_JOURNAL_FILE="$GIT_DIR/trading-max-upgrade-journal.json"
}

verify_launch_agents_ownership() {
  local expected_mode="${1:-$MODE}"
  local expected_sr="${2:-$STATE_ROOT}"
  if ! is_macos; then
    if [[ "$expected_mode" == "service" ]]; then
      warn "macOS login-service mode requires macOS (launchctl is unavailable on $(uname -s))"
      return 1
    fi
    return 0
  fi
  local agents_dir="$HOME/Library/LaunchAgents"
  local uid
  uid="$(id -u)"
  local default_sr
  default_sr="$(default_state_root)"
  local py
  py="$(resolve_python)"
  "$py" - "$agents_dir" "$LABEL_PREFIX" "$APP_ROOT" "$expected_sr" "$expected_mode" "$LAUNCHCTL" "$uid" "$default_sr" <<'PY'
from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

agents_dir = Path(sys.argv[1])
prefix = sys.argv[2]
app_root = Path(sys.argv[3]).resolve(strict=False)
rec_sr = Path(sys.argv[4]).expanduser().resolve(strict=False) if sys.argv[4].strip() else None
rec_mode = sys.argv[5].strip()
launchctl = sys.argv[6]
uid = sys.argv[7]
default_sr = Path(sys.argv[8]).expanduser().resolve(strict=False)
lsof_bin = shutil.which("lsof") or "/usr/sbin/lsof"


ALLOWED_LOCAL_SCRIPTS = (
    "deploy/local/start.sh",
    "deploy/local/run-api.sh",
    "deploy/local/run-worker.sh",
    "deploy/local/run-web.sh",
)
allowed_script_paths = {(app_root / rel).resolve(strict=False) for rel in ALLOWED_LOCAL_SCRIPTS}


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
    try:
        res = subprocess.run(
            [lsof_bin, "-a", "-p", pid, "-d", "cwd", "-Fn"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return ""
    if res.returncode != 0:
        return ""
    for line in res.stdout.splitlines():
        if line.startswith("n") and len(line) > 1:
            return str(Path(line[1:]).resolve(strict=False))
    return ""


def _proc_args(pid: str) -> str:
    res = subprocess.run(
        ["ps", "-p", pid, "-o", "args="],
        capture_output=True,
        text=True,
        check=False,
    )
    return res.stdout.strip() if res.returncode == 0 else ""


_LAUNCHCTL_ENV_BLOCK = re.compile(r"(?ms)^([ \t]*)((?:[a-z]+ )?environment) = \{[ \t]*\n(.*?)^\1\}")


def _launchctl_env_value(stdout: str, key: str) -> str | None:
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
    res = subprocess.run(
        ["ps", "eww", "-p", pid, "-o", "command="],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout:
        return ""
    for key in ("TRADING_MAX_STATE_ROOT", "TRADING_MAX_DATA_ROOT"):
        m = re.search(rf"(?:^|\s){key}=(.+?)(?=\s+[A-Z0-9_]+=|\s*$)", res.stdout.strip())
        if m and m.group(1).strip():
            return str(Path(m.group(1).strip()).expanduser().resolve(strict=False))
    return ""


def _child_pids(pid: str) -> list[str]:
    res = subprocess.run(
        ["ps", "-axo", "pid=,ppid="],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return []
    out: list[str] = []
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == pid and parts[0].isdigit():
            out.append(parts[0])
    return out


for name in ("api", "worker", "web", "backup"):
    label = f"{prefix}.{name}"
    plist_path = agents_dir / f"{label}.plist"
    is_legacy = name == "backup"
    plist_verified = False
    plist_node: str | None = None

    if plist_path.exists() or plist_path.is_symlink():
        if plist_path.is_symlink() or not plist_path.is_file():
            raise SystemExit(f"installed LaunchAgent {plist_path.name} is not a regular file")
        try:
            payload = plistlib.loads(plist_path.read_bytes())
        except Exception as exc:
            if not is_legacy:
                raise SystemExit(f"unreadable LaunchAgent plist {plist_path.name}: {exc}") from exc
            payload = None
        if isinstance(payload, dict):
            wd = payload.get("WorkingDirectory")
            if not isinstance(wd, str) or not wd.strip():
                if not is_legacy:
                    raise SystemExit(
                        f"installed LaunchAgent {plist_path.name} belongs to another checkout (missing WorkingDirectory)"
                    )
            else:
                wd_resolved = Path(wd).expanduser().resolve(strict=False)
                if wd_resolved != app_root:
                    raise SystemExit(
                        f"installed LaunchAgent {plist_path.name} belongs to another checkout ({wd_resolved} != {app_root})"
                    )
            prog_args = payload.get("ProgramArguments")
            prog_script = _plist_program_script(prog_args) if isinstance(prog_args, list) else None
            if not is_legacy:
                expected_script = (app_root / f"deploy/local/run-{name}.sh").resolve(strict=False)
                if prog_script != expected_script:
                    raise SystemExit(
                        f"installed LaunchAgent {plist_path.name} program belongs to another checkout ({prog_script} != {expected_script})"
                    )
            elif prog_script is not None and prog_script not in allowed_script_paths:
                script_co = _checkout_from_script(str(prog_script))
                if script_co is not None and script_co != app_root:
                    raise SystemExit(
                        f"installed LaunchAgent {plist_path.name} program belongs to another checkout ({script_co} != {app_root})"
                    )
            if not is_legacy and rec_mode == "foreground":
                raise SystemExit(
                    f"installed LaunchAgent {plist_path.name} conflicts with foreground upgrade journal"
                )
            env = payload.get("EnvironmentVariables") or {}
            if isinstance(env, dict):
                raw_node = env.get("TRADING_MAX_NODE_BINARY")
                if isinstance(raw_node, str) and raw_node.strip():
                    plist_node = raw_node.strip()
                if rec_sr is not None:
                    sr = env.get("TRADING_MAX_STATE_ROOT") or env.get("TRADING_MAX_DATA_ROOT")
                    if isinstance(sr, str) and sr.strip():
                        sr_resolved = Path(sr).expanduser().resolve(strict=False)
                        if sr_resolved != rec_sr:
                            raise SystemExit(
                                f"installed LaunchAgent {plist_path.name} state root {sr_resolved} conflicts with expected state root {rec_sr}"
                            )
                    elif not is_legacy and rec_sr != default_sr:
                        raise SystemExit(
                            f"installed LaunchAgent {plist_path.name} has no TRADING_MAX_STATE_ROOT and conflicts with state root {rec_sr}"
                        )
            plist_verified = True

    target = f"gui/{uid}/{label}"
    try:
        pr = subprocess.run([launchctl, "print", target], capture_output=True, text=True, check=False)
    except OSError as exc:
        raise SystemExit(f"failed to run launchctl ({launchctl}): {exc}") from exc
    if pr.returncode != 0:
        continue

    if not is_legacy and rec_mode == "foreground":
        raise SystemExit(f"loaded LaunchAgent {label} conflicts with foreground upgrade journal")

    stdout = pr.stdout
    expected_node = _launchctl_env_value(stdout, "TRADING_MAX_NODE_BINARY") or plist_node
    job_verified_app = False
    m_wd = re.search(r"(?m)^\s*working directory\s*=\s*(.+?)\s*$", stdout)
    if m_wd:
        wd_val = m_wd.group(1).strip().strip('"')
        if wd_val:
            if Path(wd_val).expanduser().resolve(strict=False) != app_root:
                raise SystemExit(
                    f"loaded LaunchAgent {label} belongs to another checkout ({wd_val} != {app_root})"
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
                    raise SystemExit(
                        f"loaded LaunchAgent {label} belongs to another checkout ({prog_co} != {app_root})"
                    )
                job_verified_app = True
            if not is_legacy:
                expected_script = (app_root / f"deploy/local/run-{name}.sh").resolve(strict=False)
                m_script = re.search(
                    r"/deploy/local/(start|run-api|run-worker|run-web)\.sh(?:\s|$)",
                    prog_val,
                )
                if m_script and m_script.group(1) != f"run-{name}":
                    raise SystemExit(
                        f"loaded LaunchAgent {label} program belongs to another service ({prog_val} != {expected_script})"
                    )
                if prog_res == expected_script:
                    job_verified_app = True
                elif not (
                    Path(prog_val).name in {"sh", "bash", "zsh", "dash", "ash", "env"}
                    or (m_script is not None and prog_co == app_root)
                ):
                    raise SystemExit(
                        f"loaded LaunchAgent {label} belongs to another checkout ({prog_val} != {expected_script})"
                    )
            elif prog_res not in allowed_script_paths and prog_co == app_root:
                job_verified_app = True
    job_verified_sr = False
    env_val = _launchctl_env_value(stdout, "TRADING_MAX_STATE_ROOT") or _launchctl_env_value(
        stdout, "TRADING_MAX_DATA_ROOT"
    )
    if env_val and rec_sr is not None:
        if Path(env_val).expanduser().resolve(strict=False) != rec_sr:
            raise SystemExit(
                f"loaded LaunchAgent {label} serves another state root ({env_val} != {rec_sr})"
            )
        job_verified_sr = True
    m_path = re.search(r"(?m)^\s*path\s*=\s*(.+?)\s*$", stdout)
    if m_path:
        loaded_plist = Path(m_path.group(1).strip().strip('"')).expanduser().resolve(strict=False)
        if loaded_plist != plist_path.resolve(strict=False):
            if loaded_plist.is_file() and not loaded_plist.is_symlink():
                try:
                    lpl = plistlib.loads(loaded_plist.read_bytes())
                except Exception:
                    lpl = {}
                lwd = lpl.get("WorkingDirectory") if isinstance(lpl, dict) else None
                if isinstance(lwd, str) and Path(lwd).expanduser().resolve(strict=False) != app_root:
                    raise SystemExit(
                        f"loaded LaunchAgent {label} ({loaded_plist}) belongs to another checkout ({lwd} != {app_root})"
                    )
                lenv = lpl.get("EnvironmentVariables") if isinstance(lpl, dict) else None
                if isinstance(lenv, dict) and rec_sr is not None:
                    lsr = lenv.get("TRADING_MAX_STATE_ROOT") or lenv.get("TRADING_MAX_DATA_ROOT")
                    if (
                        isinstance(lsr, str)
                        and lsr.strip()
                        and Path(lsr).expanduser().resolve(strict=False) != rec_sr
                    ):
                        raise SystemExit(
                            f"loaded LaunchAgent {label} ({loaded_plist}) state root {lsr} conflicts with expected state root {rec_sr}"
                        )
            else:
                raise SystemExit(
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
            if cwd_resolved == app_root:
                pid_verified_app = True
            elif (
                standalone_dir is not None
                and (plist_verified or job_verified_app)
                and cwd_resolved == standalone_dir
                and _is_web_standalone_process(pargs, app_root, standalone_dir, expected_node)
            ):
                pid_verified_app = True
            else:
                raise SystemExit(
                    f"loaded LaunchAgent {label} (pid {pid}) belongs to another checkout ({cwd} != {app_root})"
                )
        arg_co = _checkout_from_script(pargs)
        if arg_co is not None and arg_co != app_root:
            raise SystemExit(
                f"loaded LaunchAgent {label} (pid {pid}) belongs to another checkout ({arg_co} != {app_root})"
            )
        arg_web_co = _checkout_from_web_server(pargs)
        if arg_web_co is not None and (arg_web_co != app_root or name != "web"):
            raise SystemExit(
                f"loaded LaunchAgent {label} (pid {pid}) belongs to another checkout ({arg_web_co} != {app_root})"
            )
        env_sr = _proc_env_state_root(pid)
        if not env_sr:
            for cpid in _child_pids(pid):
                env_sr = _proc_env_state_root(cpid)
                if env_sr:
                    break
        if env_sr and rec_sr is not None:
            if Path(env_sr).resolve(strict=False) != rec_sr:
                raise SystemExit(
                    f"loaded LaunchAgent {label} (pid {pid}) serves another state root ({env_sr} != {rec_sr})"
                )
            pid_verified_sr = True

    if not plist_verified:
        sr_ok = (rec_sr is None) or job_verified_sr or pid_verified_sr or (rec_sr == default_sr)
        if not ((job_verified_app or pid_verified_app) and sr_ok):
            raise SystemExit(
                f"loaded LaunchAgent {label} has no plist on disk and cannot be verified to belong to checkout {app_root}"
            )
PY
}

detect_mode_and_state_root() {
  local present_count=0
  if is_macos; then
    local agents_dir="$HOME/Library/LaunchAgents"
    local name
    for name in api worker web; do
      if [[ -e "$agents_dir/${LABEL_PREFIX}.${name}.plist" ]]; then
        present_count=$((present_count + 1))
      fi
    done

    if [[ "$present_count" -gt 0 && "$present_count" -lt 3 && "$ACTION" != "recover" && "$ACTION" != "restore" ]]; then
      die 65 "partial LaunchAgent installation found in $agents_dir; reinstall or uninstall login services first"
    fi
  fi

  if [[ "$present_count" -gt 0 ]]; then
    MODE="service"
    local py
    py="$(resolve_python)"
    local plist_info
    if ! plist_info="$("$py" - "$agents_dir" "$LABEL_PREFIX" "$APP_ROOT" <<'PY'
import json
import plistlib
import sys
from pathlib import Path

agents_dir = Path(sys.argv[1])
prefix = sys.argv[2]
app_root = Path(sys.argv[3]).resolve(strict=False)
state_roots = set()
node_bins = []
web_ports = set()
api_ports = set()
api_hosts = set()
for name in ("api", "worker", "web"):
    plist_path = agents_dir / f"{prefix}.{name}.plist"
    if not plist_path.exists():
        continue
    if plist_path.is_symlink() or not plist_path.is_file():
        raise SystemExit(f"installed service plist is not a regular file: {plist_path}")
    with plist_path.open("rb") as stream:
        payload = plistlib.load(stream)
    working_dir = payload.get("WorkingDirectory")
    if not isinstance(working_dir, str) or Path(working_dir).resolve(strict=False) != app_root:
        raise SystemExit(
            f"installed login service {plist_path.name} belongs to another checkout: {working_dir}"
        )
    env = payload.get("EnvironmentVariables") or {}
    if isinstance(env, dict):
        sr = env.get("TRADING_MAX_STATE_ROOT") or env.get("TRADING_MAX_DATA_ROOT")
        if isinstance(sr, str) and sr.strip():
            state_roots.add(str(Path(sr).expanduser().resolve(strict=False)))
        nb = env.get("TRADING_MAX_NODE_BINARY")
        if isinstance(nb, str) and nb.strip():
            node_bins.append(nb.strip())
        wp = env.get("TRADING_MAX_WEB_PORT")
        if isinstance(wp, str) and wp.strip():
            web_ports.add(wp.strip())
        ap = env.get("TRADING_MAX_API_PORT")
        if isinstance(ap, str) and ap.strip():
            api_ports.add(ap.strip())
        ah = env.get("TRADING_MAX_API_HOST")
        if isinstance(ah, str) and ah.strip():
            api_hosts.add(ah.strip())

if len(state_roots) > 1:
    raise SystemExit("installed login services disagree on TRADING_MAX_STATE_ROOT")
if len(web_ports) > 1:
    raise SystemExit("installed login services disagree on TRADING_MAX_WEB_PORT")
if len(api_ports) > 1:
    raise SystemExit("installed login services disagree on TRADING_MAX_API_PORT")
if len(api_hosts) > 1:
    raise SystemExit("installed login services disagree on TRADING_MAX_API_HOST")
print(
    json.dumps(
        {
            "state_root": next(iter(state_roots), ""),
            "node_binary": node_bins[0] if node_bins else "",
            "web_port": next(iter(web_ports), ""),
            "api_port": next(iter(api_ports), ""),
            "api_host": next(iter(api_hosts), ""),
        }
    )
)
PY
)"; then
      die 65 "failed to inspect installed login services"
    fi
    PLIST_STATE_ROOT="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["state_root"])' "$plist_info")"
    PLIST_NODE_BINARY="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["node_binary"])' "$plist_info")"
    PLIST_WEB_PORT="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["web_port"])' "$plist_info")"
    PLIST_API_PORT="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["api_port"])' "$plist_info")"
    PLIST_API_HOST="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["api_host"])' "$plist_info")"
  else
    MODE="foreground"
  fi

  local requested=""
  if [[ -n "$EXPLICIT_STATE_ROOT" ]]; then
    requested="$EXPLICIT_STATE_ROOT"
  elif [[ -n "${TRADING_MAX_STATE_ROOT:-}" ]]; then
    requested="$TRADING_MAX_STATE_ROOT"
  fi

  if [[ -n "$requested" ]]; then
    STATE_ROOT="$(resolve_abs_path "$requested")"
    if [[ "$MODE" == "service" && -n "$PLIST_STATE_ROOT" && "$STATE_ROOT" != "$PLIST_STATE_ROOT" ]]; then
      die 64 "state root mismatch: requested $STATE_ROOT, installed login services use $PLIST_STATE_ROOT"
    fi
  elif [[ "$MODE" == "service" && -n "$PLIST_STATE_ROOT" ]]; then
    STATE_ROOT="$PLIST_STATE_ROOT"
  else
    STATE_ROOT="$(resolve_abs_path "$(default_state_root)")"
  fi
  if is_macos; then
    if ! verify_launch_agents_ownership "$MODE" "$STATE_ROOT"; then
      die 65 "LaunchAgent ownership verification failed"
    fi
  fi
}

validate_state_root() {
  local py
  py="$(resolve_python)"
  local caller_web_port="${TRADING_MAX_WEB_PORT:-}"
  local parsed
  if ! parsed="$("$py" - "$APP_ROOT" "$STATE_ROOT" "$MODE" "$ACTION" "$PLIST_WEB_PORT" "$PLIST_API_PORT" "$PLIST_API_HOST" "$caller_web_port" <<'PY'
import ipaddress
import json
import os
import shlex
import sys
from pathlib import Path

app_root = Path(sys.argv[1]).resolve(strict=False)
state_root = Path(sys.argv[2]).resolve(strict=False)
mode = sys.argv[3]
action = sys.argv[4]
plist_web_port = sys.argv[5].strip()
plist_api_port = sys.argv[6].strip()
plist_api_host = sys.argv[7].strip()
caller_web_port = sys.argv[8].strip()

if state_root == app_root or app_root in state_root.parents or state_root in app_root.parents:
    raise SystemExit("state directory must be outside the source checkout")
if state_root.is_symlink() or not state_root.is_dir():
    raise SystemExit(f"state directory does not exist: {state_root}")

def raise_walk_error(exc: OSError) -> None:
    raise exc

for root_str, dirnames, filenames in os.walk(state_root, followlinks=False, onerror=raise_walk_error):
    root_path = Path(root_str)
    for name in dirnames + filenames:
        candidate = root_path / name
        if candidate.is_symlink():
            raise SystemExit(f"refusing symlink inside state directory: {candidate}")

secrets_dir = state_root / "secrets"
if secrets_dir.is_symlink():
    raise SystemExit(f"refusing symlinked secrets directory: {secrets_dir}")
env_file = secrets_dir / "trading_max.env"
if env_file.is_symlink() or not env_file.is_file():
    raise SystemExit(f"state directory is not initialized (missing {env_file}). Run trading-max setup first")

values = {}
for line_number, line in enumerate(env_file.read_text(encoding="utf-8").splitlines(), start=1):
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        continue
    if "=" not in stripped:
        raise SystemExit(f"invalid bootstrap line {line_number}: {env_file}")
    key, raw = stripped.split("=", 1)
    key = key.strip()
    if not key or any(ch.isspace() for ch in key):
        raise SystemExit(f"invalid bootstrap key on line {line_number}: {env_file}")
    parsed_tokens = shlex.split(raw, comments=False, posix=True)
    values[key] = parsed_tokens[0] if parsed_tokens else ""

deploy_mode = values.get("TRADING_MAX_DEPLOYMENT_MODE", "local_workstation").strip().lower()
if deploy_mode != "local_workstation":
    raise SystemExit("deploy/local/upgrade.sh only supports local_workstation mode")

configured_root = (values.get("TRADING_MAX_STATE_ROOT") or values.get("TRADING_MAX_DATA_ROOT", "")).strip()
if configured_root:
    if Path(configured_root).expanduser().resolve(strict=False) != state_root:
        raise SystemExit(f"configured state root in {env_file} does not match {state_root}")

env_api_host = values.get("TRADING_MAX_API_HOST", "").strip()
env_api_port = values.get("TRADING_MAX_API_PORT", "").strip()
env_web_port = values.get("TRADING_MAX_WEB_PORT", "").strip()

if mode == "service" and action == "upgrade":
    if plist_web_port and not env_web_port:
        raise SystemExit(
            f"installed login service plist sets TRADING_MAX_WEB_PORT={plist_web_port}, which reinstall does not preserve; "
            f"move TRADING_MAX_WEB_PORT={plist_web_port} into {env_file} before upgrading"
        )
    if plist_api_port and not env_api_port:
        raise SystemExit(
            f"installed login service plist sets TRADING_MAX_API_PORT={plist_api_port}, which reinstall does not preserve; "
            f"move TRADING_MAX_API_PORT={plist_api_port} into {env_file} before upgrading"
        )
    if plist_api_host and not env_api_host:
        raise SystemExit(
            f"installed login service plist sets TRADING_MAX_API_HOST={plist_api_host}, which reinstall does not preserve; "
            f"move TRADING_MAX_API_HOST={plist_api_host} into {env_file} before upgrading"
        )

api_host = env_api_host or (plist_api_host if mode == "service" else "") or "127.0.0.1"
host_check = api_host.strip("[]").lower()
if host_check != "localhost":
    try:
        if not ipaddress.ip_address(host_check).is_loopback:
            raise ValueError("not loopback")
    except ValueError as exc:
        raise SystemExit(f"TRADING_MAX_API_HOST must be loopback, got {api_host!r}") from exc

api_port_str = env_api_port or (plist_api_port if mode == "service" else "") or "8421"

if mode == "service":
    # run-web.sh sources trading_max.env after launchd injects plist env, so bootstrap overrides plist.
    web_port_str = env_web_port or plist_web_port or "3413"
    if caller_web_port and caller_web_port != web_port_str:
        raise SystemExit(
            f"TRADING_MAX_WEB_PORT={caller_web_port} conflicts with login service web port {web_port_str}"
        )
else:
    if env_web_port and caller_web_port and caller_web_port != env_web_port:
        raise SystemExit(
            f"TRADING_MAX_WEB_PORT={caller_web_port} conflicts with bootstrap port {env_web_port}"
        )
    web_port_str = env_web_port or caller_web_port or "3413"

for label, raw_port in (("API", api_port_str), ("Web", web_port_str)):
    try:
        port_val = int(raw_port)
    except ValueError as exc:
        raise SystemExit(f"invalid {label} port: {raw_port!r}") from exc
    if not 1 <= port_val <= 65535:
        raise SystemExit(f"{label} port out of range: {port_val}")

print(json.dumps({"api_host": api_host, "api_port": api_port_str, "web_port": web_port_str}))
PY
)"; then
    die 64 "state directory validation failed"
  fi
  API_HOST="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["api_host"])' "$parsed")"
  API_PORT="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["api_port"])' "$parsed")"
  WEB_PORT="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["web_port"])' "$parsed")"
  mkdir -p "$STATE_ROOT/runtime"
  STATE_JOURNAL_FILE="$STATE_ROOT/runtime/upgrade-journal.json"
}

check_git_and_tag() {
  if [[ -n "$(git -C "$APP_ROOT" status --porcelain)" ]]; then
    die 66 "refusing upgrade on a dirty checkout: commit, stash, or clean local changes first"
  fi
  if [[ ! "$TARGET_TAG" =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; then
    die 64 "tag '$TARGET_TAG' is not a release tag (expected vMAJOR.MINOR.PATCH)"
  fi

  local py
  py="$(resolve_python)"

  local remote_info
  remote_info="$("$py" - "$APP_ROOT" <<'PY'
import json
import subprocess
import sys
from urllib.parse import urlsplit

app_root = sys.argv[1]
CANONICAL = "engramai-co/trading-max"

def slug_for_canonical_host(url: str) -> tuple[str, str] | None:
    value = url.strip()
    if value.startswith("git@github.com:"):
        return ("ssh", value.removeprefix("git@github.com:").rstrip("/").removesuffix(".git"))
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if (parsed.hostname or "").lower() != "github.com":
        return None
    slug = parsed.path.lstrip("/").rstrip("/").removesuffix(".git")
    return (parsed.scheme.lower(), slug)

remotes = [
    r.strip()
    for r in subprocess.check_output(["git", "-C", app_root, "remote"], text=True).splitlines()
    if r.strip()
]
canonical_remote = ""
unauthenticated_canonical = []
for candidate in ("origin", "upstream", *remotes):
    if candidate not in remotes:
        continue
    url = subprocess.run(
        ["git", "-C", app_root, "remote", "get-url", candidate],
        capture_output=True,
        text=True,
        check=False,
    )
    if url.returncode != 0:
        continue
    parsed = slug_for_canonical_host(url.stdout)
    if parsed is not None and parsed[1] == CANONICAL:
        if parsed[0] in {"https", "ssh"}:
            canonical_remote = candidate
            break
        unauthenticated_canonical.append(f"{candidate} ({parsed[0]}://)")

print(
    json.dumps(
        {
            "canonical": canonical_remote,
            "remotes": remotes,
            "unauthenticated": unauthenticated_canonical,
        }
    )
)
PY
)"
  CANONICAL_REMOTE="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["canonical"])' "$remote_info")"
  local remote_count
  remote_count="$("$py" -c 'import json,sys; print(len(json.loads(sys.argv[1])["remotes"]))' "$remote_info")"
  local unauth_desc
  unauth_desc="$("$py" -c 'import json,sys; print(", ".join(json.loads(sys.argv[1])["unauthenticated"]))' "$remote_info")"
  if [[ -z "$CANONICAL_REMOTE" && -n "$unauth_desc" ]]; then
    warn "Refusing unauthenticated transport on canonical remote(s): $unauth_desc (use https:// or ssh://)"
  fi

  if [[ -n "$CANONICAL_REMOTE" ]]; then
    log "Verifying release tag $TARGET_TAG against canonical remote $CANONICAL_REMOTE"
    local ls_out=""
    local ls_rc=0
    ls_out="$(git -C "$APP_ROOT" ls-remote --exit-code "$CANONICAL_REMOTE" \
      "refs/tags/${TARGET_TAG}" "refs/tags/${TARGET_TAG}^{}" "refs/heads/main" 2>&1)" || ls_rc=$?
    if [[ "$ls_rc" -eq 2 ]]; then
      die 65 "release tag '$TARGET_TAG' does not exist on canonical remote $CANONICAL_REMOTE"
    elif [[ "$ls_rc" -ne 0 ]]; then
      die 65 "failed to query canonical remote $CANONICAL_REMOTE for $TARGET_TAG: $ls_out"
    fi

    local remote_commit=""
    remote_commit="$("$py" - "$ls_out" "$TARGET_TAG" <<'PY'
import sys

lines = [line.strip() for line in sys.argv[1].splitlines() if line.strip()]
tag = sys.argv[2]
refs = {}
for line in lines:
    parts = line.split("\t", 1)
    if len(parts) == 2:
        refs[parts[1]] = parts[0]
peeled = refs.get(f"refs/tags/{tag}^{{}}")
direct = refs.get(f"refs/tags/{tag}")
commit = peeled or direct or ""
if not direct:
    raise SystemExit(f"release tag '{tag}' missing from canonical remote")
if not peeled:
    raise SystemExit(f"release tag '{tag}' on canonical remote is not an annotated tag")
print(commit)
PY
)" || die 65 "canonical remote tag verification failed for $TARGET_TAG"

    if git -C "$APP_ROOT" show-ref --verify --quiet "refs/tags/${TARGET_TAG}"; then
      local local_commit=""
      local_commit="$(git -C "$APP_ROOT" rev-parse --verify --quiet "refs/tags/${TARGET_TAG}^{commit}" || true)"
      if [[ "$local_commit" != "$remote_commit" ]]; then
        die 65 "local tag '$TARGET_TAG' ($local_commit) does not match canonical remote $CANONICAL_REMOTE ($remote_commit)"
      fi
    fi

    local fetch_err=""
    if ! fetch_err="$(git -C "$APP_ROOT" fetch --no-tags "$CANONICAL_REMOTE" \
      "refs/tags/${TARGET_TAG}:refs/tags/${TARGET_TAG}" \
      "+refs/heads/main:refs/remotes/${CANONICAL_REMOTE}/main" 2>&1)"; then
      die 65 "failed to fetch $TARGET_TAG from canonical remote $CANONICAL_REMOTE: $fetch_err"
    fi
    if ! git -C "$APP_ROOT" merge-base --is-ancestor "$remote_commit" "${CANONICAL_REMOTE}/main" 2>/dev/null; then
      die 65 "release tag '$TARGET_TAG' ($remote_commit) is not reachable from ${CANONICAL_REMOTE}/main"
    fi
  else
    if [[ "$TRUST_LOCAL_TAG" != "1" ]]; then
      if [[ "$remote_count" -gt 0 ]]; then
        die 65 "no canonical engramai-co/trading-max remote configured; refusing untrusted remotes without --trust-local-tag"
      fi
      die 65 "no canonical engramai-co/trading-max remote configured; pass --trust-local-tag only to trust local tags offline"
    fi
    warn "Using --trust-local-tag: skipping canonical remote verification and trusting local annotated tags in $APP_ROOT (do not use for untrusted sources)"
    if ! git -C "$APP_ROOT" show-ref --verify --quiet "refs/tags/${TARGET_TAG}"; then
      die 65 "release tag '$TARGET_TAG' does not exist locally"
    fi
  fi

  local tag_obj_type
  tag_obj_type="$(git -C "$APP_ROOT" cat-file -t "refs/tags/${TARGET_TAG}" 2>/dev/null || true)"
  if [[ "$tag_obj_type" != "tag" ]]; then
    die 65 "release tag '$TARGET_TAG' must be an annotated tag (found ${tag_obj_type:-unknown})"
  fi

  if ! TARGET_COMMIT="$(git -C "$APP_ROOT" rev-parse --verify --quiet "refs/tags/${TARGET_TAG}^{commit}")"; then
    die 65 "release tag '$TARGET_TAG' does not point to a commit"
  fi

  local tag_body
  tag_body="$(git -C "$APP_ROOT" cat-file tag "refs/tags/${TARGET_TAG}" 2>/dev/null || true)"
  if [[ "$tag_body" == *"BEGIN PGP SIGNATURE"* || "$tag_body" == *"BEGIN SSH SIGNATURE"* || "${TRADING_MAX_VERIFY_TAG_SIGNATURE:-0}" == "1" ]]; then
    local sig_out=""
    if ! sig_out="$(git -C "$APP_ROOT" verify-tag "refs/tags/${TARGET_TAG}" 2>&1)"; then
      die 65 "release tag '$TARGET_TAG' signature verification failed: $sig_out"
    fi
  fi

  local expected_ver="${TARGET_TAG#v}"
  if ! TARGET_VERSION="$(git -C "$APP_ROOT" show "${TARGET_COMMIT}:VERSION" 2>/dev/null | tr -d '[:space:]')"; then
    die 65 "release tag '$TARGET_TAG' is missing VERSION file"
  fi
  if [[ "$TARGET_VERSION" != "$expected_ver" ]]; then
    die 65 "release tag '$TARGET_TAG' VERSION file ($TARGET_VERSION) does not match tag ($expected_ver)"
  fi

  if [[ -f "$APP_ROOT/VERSION" ]]; then
    CURRENT_VERSION="$(tr -d '[:space:]' <"$APP_ROOT/VERSION")"
  else
    CURRENT_VERSION=""
  fi

  local db_path="$STATE_ROOT/trading_max.db"
  if ! "$py" - "$APP_ROOT" "$TARGET_COMMIT" "$CURRENT_VERSION" "$TARGET_VERSION" "$db_path" <<'PY'
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

app_root = Path(sys.argv[1])
target_commit = sys.argv[2]
current_ver = sys.argv[3].strip()
target_ver = sys.argv[4].strip()
db_path = Path(sys.argv[5])

def parse_semver(val: str) -> tuple[int, int, int] | None:
    parts = val.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    return (int(parts[0]), int(parts[1]), int(parts[2]))

cur_sv = parse_semver(current_ver) if current_ver else None
tgt_sv = parse_semver(target_ver)
if cur_sv is not None and tgt_sv is not None and tgt_sv < cur_sv:
    raise SystemExit(
        f"refusing downgrade from {current_ver} to {target_ver}; restore a pre-upgrade backup instead"
    )

target_migrations = set()
for mig_rel in ("hub/backend/migrations/", "backend/migrations/"):
    target_files = subprocess.check_output(
        ["git", "-C", str(app_root), "ls-tree", "--name-only", target_commit, "--", mig_rel],
        text=True,
    ).splitlines()
    found = {
        Path(item).name for item in target_files if item.strip().endswith(".sql")
    }
    if found:
        target_migrations = found
        break

if db_path.is_file():
    wal_path = db_path.with_name(db_path.name + "-wal")
    journal_path = db_path.with_name(db_path.name + "-journal")
    def sig(p: Path):
        try:
            st = p.stat()
        except FileNotFoundError:
            return None
        return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

    for _attempt in range(5):
        before = {p: sig(p) for p in (db_path, wal_path, journal_path)}
        if before[journal_path] is not None and before[journal_path][1] > 0:
            raise SystemExit("active rollback journal prevents read-only schema compatibility check")
        if before[wal_path] is None or before[wal_path][1] == 0:
            conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro&immutable=1", uri=True)
            try:
                rows = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
            finally:
                conn.close()
            if before == {p: sig(p) for p in (db_path, wal_path, journal_path)}:
                break
        else:
            with tempfile.TemporaryDirectory(prefix="tm-schema-chk-") as tmp:
                tmp_dir = Path(tmp)
                for p, meta in before.items():
                    if meta is not None:
                        shutil.copy2(p, tmp_dir / p.name)
                if before != {p: sig(p) for p in (db_path, wal_path, journal_path)}:
                    continue
                conn = sqlite3.connect(f"{(tmp_dir / db_path.name).as_uri()}?mode=ro", uri=True)
                try:
                    rows = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
                finally:
                    conn.close()
                break
    else:
        raise SystemExit("database changed continuously during read-only schema compatibility check")

    unknown = sorted(rows - target_migrations)
    if unknown:
        raise SystemExit(
            f"database contains migrations unsupported by target tag ({', '.join(unknown)}); refusing incompatible checkout"
        )
PY
  then
    die 64 "target tag compatibility check failed"
  fi

  PREVIOUS_COMMIT="$(git -C "$APP_ROOT" rev-parse HEAD)"
  PREVIOUS_BRANCH="$(git -C "$APP_ROOT" symbolic-ref --quiet --short HEAD || true)"
  PREVIOUS_TAG="$(git -C "$APP_ROOT" tag --points-at HEAD 'v[0-9]*.[0-9]*.[0-9]*' | head -n 1 || true)"
  if [[ -n "$PREVIOUS_TAG" ]]; then
    PREVIOUS_LABEL="$PREVIOUS_TAG"
  elif [[ -n "$PREVIOUS_BRANCH" ]]; then
    PREVIOUS_LABEL="$PREVIOUS_BRANCH"
  else
    PREVIOUS_LABEL="${PREVIOUS_COMMIT:0:12}"
  fi
  PREVIOUS_BACKEND_REL="$(commit_backend_rel "$PREVIOUS_COMMIT")"
  TARGET_BACKEND_REL="$(commit_backend_rel "$TARGET_COMMIT")"
}

check_tools() {
  if ! command -v uv >/dev/null 2>&1; then
    die 65 "uv is required"
  fi
  if ! command -v npm >/dev/null 2>&1; then
    die 65 "npm is required"
  fi
  local node_bin=""
  if [[ -n "${TRADING_MAX_NODE_BINARY:-}" ]]; then
    node_bin="$TRADING_MAX_NODE_BINARY"
  elif [[ "$MODE" == "service" && -n "$PLIST_NODE_BINARY" ]]; then
    node_bin="$PLIST_NODE_BINARY"
  elif command -v node >/dev/null 2>&1; then
    node_bin="$(command -v node)"
  fi
  if [[ -z "$node_bin" || ! -x "$node_bin" ]]; then
    die 65 "Node.js 22 LTS (22.19 or newer) is required. Set TRADING_MAX_NODE_BINARY"
  fi
  node_bin="$(resolve_abs_path "$node_bin")"
  local node_version
  node_version="$("$node_bin" --version 2>/dev/null || true)"
  local py
  py="$(resolve_python)"
  if ! "$py" - "$APP_ROOT" "$TARGET_COMMIT" "$MODE" "$node_version" "$node_bin" <<'PY'
import json
import re
import subprocess
import sys
from pathlib import Path

app_root = Path(sys.argv[1])
target_commit = sys.argv[2]
mode = sys.argv[3]
version_str = sys.argv[4].strip()
node_bin = sys.argv[5]

match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", version_str)
if not match:
    raise SystemExit(
        f"Node.js 22 LTS (22.19 or newer) is required (found {version_str or 'unknown'} at {node_bin})"
    )
ver = tuple(int(p) for p in match.groups())

def check_clause(v: tuple[int, int, int], clause: str) -> bool:
    clause = clause.strip()
    if clause.startswith("^"):
        base_parts = [int(x) for x in clause[1:].split(".")]
        while len(base_parts) < 3:
            base_parts.append(0)
        base = tuple(base_parts[:3])
        if base[0] > 0:
            upper = (base[0] + 1, 0, 0)
        elif base[1] > 0:
            upper = (0, base[1] + 1, 0)
        else:
            upper = (0, 0, base[2] + 1)
        return base <= v < upper
    if clause.startswith(">="):
        base_parts = [int(x) for x in clause[2:].split(".")]
        while len(base_parts) < 3:
            base_parts.append(0)
        return v >= tuple(base_parts[:3])
    return False

def satisfies(v: tuple[int, int, int], expr: str) -> bool:
    for branch in expr.split("||"):
        tokens = [tok for tok in branch.strip().split() if tok]
        if tokens and all(check_clause(v, tok) for tok in tokens):
            return True
    return False

if mode == "service" and not (ver[0] == 22 and ver >= (22, 19, 0)):
    raise SystemExit(
        f"Node.js 22 LTS (22.19 or newer) is required for macOS login services (found {version_str} at {node_bin})"
    )

def commit_backend_rel(root: Path, commit: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "--name-only", commit, "--", "hub/backend/migrations/"],
        capture_output=True,
        text=True,
        check=False,
    )
    init_chk = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", f"{commit}:hub/backend/src/trading_max/__init__.py"],
        capture_output=True,
        text=True,
        check=False,
    )
    if (
        res.returncode == 0
        and any(item.strip().endswith(".sql") for item in res.stdout.splitlines())
        and init_chk.returncode == 0
    ):
        if commit != "HEAD" or (
            (root / "hub/backend/src/trading_max/__init__.py").is_file()
            and not (root / "hub/backend/src/trading_max/__init__.py").is_symlink()
        ):
            return "hub/backend"
    return "backend"

current_pi_pkg = app_root / commit_backend_rel(app_root, "HEAD") / "src/trading_max/synthesis/_pi/package.json"
target_pi_rel = f"{commit_backend_rel(app_root, target_commit)}/src/trading_max/synthesis/_pi/package.json"
files_to_check = [
    ("current web", (app_root / "apps/web/package.json").read_text(encoding="utf-8") if (app_root / "apps/web/package.json").is_file() else ""),
    ("current oauth helper", current_pi_pkg.read_text(encoding="utf-8") if current_pi_pkg.is_file() else ""),
]
for label, git_path in (("target web", "apps/web/package.json"), ("target oauth helper", target_pi_rel)):
    res = subprocess.run(
        ["git", "-C", str(app_root), "show", f"{target_commit}:{git_path}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode == 0:
        files_to_check.append((label, res.stdout))

for label, raw in files_to_check:
    if not raw.strip():
        continue
    engines = json.loads(raw).get("engines") or {}
    node_expr = engines.get("node")
    if isinstance(node_expr, str) and node_expr.strip():
        if not satisfies(ver, node_expr):
            raise SystemExit(
                f"Node.js {version_str} at {node_bin} does not satisfy {label} engines.node ({node_expr}); Node.js 22.19+ LTS is required"
            )
PY
  then
    die 65 "Node.js version check failed"
  fi
  export TRADING_MAX_NODE_BINARY="$node_bin"
  export PATH="$(dirname "$node_bin"):$PATH"
}

port_listeners() {
  local port="$1"
  if command -v lsof >/dev/null 2>&1; then
    lsof -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null || true
    return 0
  fi
  return 0
}

pid_alive() {
  local pid="$1"
  if ! kill -0 "$pid" 2>/dev/null; then
    return 1
  fi
  local state
  state="$(ps -p "$pid" -o state= 2>/dev/null | tr -d '[:space:]' || true)"
  if [[ -z "$state" || "${state:0:1}" == "Z" ]]; then
    return 1
  fi
  return 0
}

_inspect_processes_py() {
  local mode_arg="$1"
  local extra_json="${2:-}"
  if [[ -z "$extra_json" ]]; then
    extra_json="{}"
  fi
  local py
  py="$(resolve_python)"
  local api_pids web_pids
  api_pids="$(port_listeners "$API_PORT")"
  web_pids="$(port_listeners "$WEB_PORT")"
  local default_sr macos_flag="0"
  default_sr="$(default_state_root)"
  if is_macos; then
    macos_flag="1"
  fi
  "$py" - "$mode_arg" "$APP_ROOT" "$STATE_ROOT" "$API_PORT" "$WEB_PORT" \
    "$api_pids" "$web_pids" "$LAUNCHCTL" "$(id -u)" "$LABEL_PREFIX" "$extra_json" \
    "$default_sr" "$macos_flag" <<'PY'
from __future__ import annotations

import errno
import json
import os
import re
import subprocess
import sys
from pathlib import Path

mode_arg = sys.argv[1]
app_root = Path(sys.argv[2]).resolve(strict=False)
state_root = Path(sys.argv[3]).resolve(strict=False)
api_port = sys.argv[4]
web_port = sys.argv[5]
api_pids = [line.strip() for line in sys.argv[6].splitlines() if line.strip()]
web_pids = [line.strip() for line in sys.argv[7].splitlines() if line.strip()]
launchctl = sys.argv[8]
uid = sys.argv[9]
prefix = sys.argv[10]
extra = json.loads(sys.argv[11] or "{}")
DEFAULT_STATE = Path(sys.argv[12]).expanduser().resolve(strict=False)
is_macos_host = sys.argv[13] == "1"

def ps_info(pid: str) -> dict | None:
    res = subprocess.run(
        ["ps", "-p", pid, "-o", "pid=,ppid=,pgid=,state=,lstart=,comm="],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return None
    line = res.stdout.strip()
    parts = line.split(None, 4)
    if len(parts) < 5:
        return None
    p_id, ppid, pgid, state, rest = parts
    if state.startswith("Z"):
        return None
    rest_tokens = rest.split(None, 5)
    if len(rest_tokens) < 6:
        return None
    lstart = " ".join(rest_tokens[:5])
    comm_full = rest_tokens[5].strip()
    comm = Path(comm_full).name
    args_res = subprocess.run(
        ["ps", "-p", pid, "-o", "args="],
        capture_output=True,
        text=True,
        check=False,
    )
    args = args_res.stdout.strip() if args_res.returncode == 0 else ""
    return {
        "pid": p_id,
        "ppid": ppid,
        "pgid": pgid,
        "lstart": lstart,
        "comm": comm,
        "comm_full": comm_full,
        "args": args,
    }

def all_processes() -> list[dict]:
    res = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,pgid=,state=,lstart=,comm="],
        capture_output=True,
        text=True,
        check=False,
    )
    out = []
    if res.returncode != 0:
        return out
    for raw in res.stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        p_id, ppid, pgid, state, rest = parts
        if state.startswith("Z"):
            continue
        rest_tokens = rest.split(None, 5)
        if len(rest_tokens) < 6:
            continue
        out.append({
            "pid": p_id,
            "ppid": ppid,
            "pgid": pgid,
            "lstart": " ".join(rest_tokens[:5]),
            "comm": Path(rest_tokens[5]).name,
        })
    return out

def all_processes_with_args() -> list[dict]:
    comm_by_pid: dict[str, str] = {}
    comm_res = subprocess.run(
        ["ps", "-axo", "pid=,comm="],
        capture_output=True,
        text=True,
        check=False,
    )
    if comm_res.returncode == 0:
        for raw in comm_res.stdout.splitlines():
            line = raw.strip()
            if not line:
                continue
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[0].isdigit():
                comm_by_pid[parts[0]] = parts[1].strip()
    res = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,pgid=,state=,lstart=,args="],
        capture_output=True,
        text=True,
        check=False,
    )
    out = []
    if res.returncode != 0:
        return out
    for raw in res.stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        p_id, ppid, pgid, state, rest = parts
        if state.startswith("Z"):
            continue
        rest_tokens = rest.split(None, 5)
        if len(rest_tokens) < 6:
            continue
        args = rest_tokens[5]
        comm_full = comm_by_pid.get(p_id, "")
        comm = Path(comm_full).name if comm_full else (Path(args.split()[0]).name if args.split() else "")
        out.append({
            "pid": p_id,
            "ppid": ppid,
            "pgid": pgid,
            "lstart": " ".join(rest_tokens[:5]),
            "comm": comm,
            "comm_full": comm_full,
            "args": args,
        })
    return out

def proc_cwd(pid: str) -> str:
    proc_path = Path(f"/proc/{pid}/cwd")
    if proc_path.exists():
        try:
            return str(proc_path.resolve(strict=False))
        except OSError:
            pass
    try:
        lsof = subprocess.run(
            ["lsof", "-a", "-d", "cwd", "-Fn", "-p", pid],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return ""
    if lsof.returncode == 0:
        for line in lsof.stdout.splitlines():
            if line.startswith("n"):
                return str(Path(line[1:]).resolve(strict=False))
    return ""

def proc_open_paths(pid: str) -> list[Path]:
    paths: list[Path] = []
    proc_fd = Path(f"/proc/{pid}/fd")
    if proc_fd.is_dir():
        try:
            for entry in proc_fd.iterdir():
                try:
                    target = os.readlink(entry)
                except OSError:
                    continue
                if target.startswith("/"):
                    paths.append(Path(target).resolve(strict=False))
            return paths
        except OSError:
            pass
    try:
        lsof = subprocess.run(
            ["lsof", "-Fn", "-p", pid],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return paths
    if lsof.returncode == 0:
        for line in lsof.stdout.splitlines():
            if line.startswith("n/"):
                paths.append(Path(line[1:]).resolve(strict=False))
    return paths

def proc_env_vars(pid: str) -> dict[str, str]:
    found: dict[str, str] = {}
    proc_env = Path(f"/proc/{pid}/environ")
    if proc_env.exists():
        try:
            for item in proc_env.read_bytes().split(b"\x00"):
                text = item.decode("utf-8", errors="ignore")
                if "=" in text:
                    k, v = text.split("=", 1)
                    if k in {"TRADING_MAX_STATE_ROOT", "TRADING_MAX_DATA_ROOT", "PYTHONPATH"}:
                        found[k] = v.strip()
            return found
        except OSError:
            pass
    res = subprocess.run(
        ["ps", "eww", "-p", pid],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode == 0:
        out = res.stdout
        for key in ("TRADING_MAX_STATE_ROOT", "TRADING_MAX_DATA_ROOT", "PYTHONPATH"):
            idx = out.rfind(key + "=")
            if idx != -1:
                after = out[idx + len(key) + 1:]
                m = re.match(r"([^\n]+?)(?:\s+[A-Za-z_][A-Za-z0-9_]*=|$)", after)
                val = (m.group(1) if m else after.split()[0]).strip()
                if val:
                    found[key] = val
    return found

def proc_env_state_root(pid: str) -> str:
    env_map = proc_env_vars(pid)
    for key in ("TRADING_MAX_STATE_ROOT", "TRADING_MAX_DATA_ROOT"):
        val = env_map.get(key, "").strip()
        if val:
            return str(Path(val).expanduser().resolve(strict=False))
    return ""

def is_descendant(pid: str, ancestor: str, by_pid: dict[str, dict]) -> bool:
    cur = pid
    seen = set()
    while cur and cur not in seen:
        if cur == ancestor:
            return True
        seen.add(cur)
        info = by_pid.get(cur)
        if info is None:
            break
        cur = info["ppid"]
    return False

def collect_descendants(ancestor: str, procs: list[dict]) -> list[dict]:
    by_parent: dict[str, list[dict]] = {}
    for p in procs:
        by_parent.setdefault(p["ppid"], []).append(p)
    result = []
    queue = [ancestor]
    seen = {ancestor}
    while queue:
        cur = queue.pop(0)
        for child in by_parent.get(cur, []):
            if child["pid"] not in seen:
                seen.add(child["pid"])
                result.append(child)
                queue.append(child["pid"])
    return result

SHELL_NAMES = {"sh", "bash", "zsh", "dash", "ash"}
NODE_NAMES = {"node", "nodejs"}
LOCAL_SCRIPT_SUFFIXES = (
    "deploy/local/start.sh",
    "deploy/local/run-api.sh",
    "deploy/local/run-worker.sh",
    "deploy/local/run-web.sh",
)
MACOS_SCRIPT_SUFFIXES = (
    "deploy/macos/run-api.sh",
    "deploy/macos/run-worker.sh",
    "deploy/macos/run-web.sh",
)
WEB_SERVER_SUFFIXES = (
    "apps/web/.next/standalone/server.js",
    "web/.next/standalone/server.js",
)
API_WORKER_MODULES = {
    "services.api.trading_max_api",
    "services.api.trading_max_api.worker_main",
    "trading_max_api",
    "trading_max_api.worker_main",
}
UVICORN_APP_TARGETS = {
    "services.api.trading_max_api.app:app",
    "trading_max_api.app:app",
    "trading_max_api.app:create_app",
}
UVICORN_VALUE_FLAGS = {
    "--host",
    "--port",
    "--uds",
    "--fd",
    "--loop",
    "--http",
    "--ws",
    "--lifespan",
    "--interface",
    "--env-file",
    "--log-config",
    "--log-level",
    "--workers",
    "--app-dir",
    "--root-path",
    "--forwarded-allow-ips",
    "--reload-dir",
    "--reload-include",
    "--reload-exclude",
    "--reload-delay",
    "--header",
    "--timeout-keep-alive",
    "--timeout-graceful-shutdown",
}

def proc_argv_from_procfs(pid: str) -> list[str] | None:
    cmdline = Path(f"/proc/{pid}/cmdline")
    if not cmdline.is_file():
        return None
    try:
        raw = cmdline.read_bytes()
    except OSError:
        return None
    if not raw:
        return None
    parts = [chunk.decode("utf-8", errors="surrogateescape") for chunk in raw.split(b"\x00")]
    while parts and parts[-1] == "":
        parts.pop()
    return parts or None

def is_python_exe(exe: str) -> bool:
    name = Path(exe).name.lower()
    return re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", name) is not None

def split_exe_and_rest(args: str, comm_full: str) -> tuple[str, str]:
    text = args.strip()
    if not text:
        return "", ""
    if comm_full:
        if text == comm_full:
            return comm_full, ""
        if text.startswith(comm_full + " "):
            return comm_full, text[len(comm_full) + 1:].lstrip()
        base = Path(comm_full).name
        if text == base:
            return comm_full, ""
        if text.startswith(base + " "):
            return comm_full, text[len(base) + 1:].lstrip()
    parts = text.split(None, 1)
    return parts[0], (parts[1].lstrip() if len(parts) > 1 else "")

def pop_token(text: str) -> tuple[str, str]:
    s = text.lstrip()
    if not s:
        return "", ""
    parts = s.split(None, 1)
    return parts[0], (parts[1].lstrip() if len(parts) > 1 else "")

def is_plausible_single_abs_path(cand: str) -> bool:
    if not cand.startswith("/"):
        return False
    if " " not in cand and "\t" not in cand:
        return True
    p = Path(cand)
    try:
        if p.exists() or p.is_symlink():
            return True
        if not p.parent.exists():
            return False
    except OSError as exc:
        if exc.errno == errno.ENAMETOOLONG:
            return False
        raise
    tokens = cand.split()
    acc = ""
    for tok in tokens[:-1]:
        if tok.startswith("-"):
            return False
        acc = f"{acc} {tok}" if acc else tok
        if Path(acc).is_file():
            return False
    return True

def extract_leading_path_matching(rest: str, suffixes: tuple[str, ...]) -> tuple[str, str, str] | None:
    s = rest.lstrip()
    if not s:
        return None
    for suf in suffixes:
        m_rel = re.match(rf"^(?P<p>(?:\./)?{re.escape(suf)})(?:\s+(?P<after>.*)|$)", s)
        if m_rel:
            return m_rel.group("p"), suf, (m_rel.group("after") or "").lstrip()
    if s.startswith("/"):
        for suf in suffixes:
            m_abs = re.search(rf"/{re.escape(suf)}(?:\s|$)", s)
            if not m_abs:
                continue
            end_pos = m_abs.end() - 1 if s[m_abs.end() - 1].isspace() else m_abs.end()
            cand = s[:end_pos]
            if is_plausible_single_abs_path(cand):
                return cand, suf, s[end_pos:].lstrip()
    first, after = pop_token(s)
    suf = match_script_suffix(first, suffixes)
    if suf is not None:
        return first, suf, after
    return None

def extract_leading_any_exe(rest: str) -> tuple[str, str]:
    s = rest.lstrip()
    if not s:
        return "", ""
    if s.startswith("/"):
        for m in re.finditer(r"/(?:python(?:\d+(?:\.\d+)*)?|sh|bash|zsh|dash|ash|node|nodejs|uvicorn|trading-max|uv|env)(?:\s|$)", s):
            end_pos = m.end() - 1 if s[m.end() - 1].isspace() else m.end()
            cand = s[:end_pos]
            if is_plausible_single_abs_path(cand):
                return cand, s[end_pos:].lstrip()
        matched_script = extract_leading_path_matching(s, LOCAL_SCRIPT_SUFFIXES + MACOS_SCRIPT_SUFFIXES)
        if matched_script is not None:
            return matched_script[0], matched_script[2]
    return pop_token(s)

def check_uvicorn_tokens(tokens: list[str]) -> bool:
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            return idx < len(tokens) and tokens[idx] in UVICORN_APP_TARGETS
        if tok in UVICORN_VALUE_FLAGS:
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        return tok in UVICORN_APP_TARGETS
    return False

def check_trading_max_cli_tokens(tokens: list[str]) -> bool:
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok.startswith("-"):
            idx += 1
            continue
        return tok in {"setup", "onboard", "doctor"}
    return False

def match_script_suffix(raw_path: str, suffixes: tuple[str, ...]) -> str | None:
    p = raw_path.strip()
    for suf in suffixes:
        if p == suf or p == f"./{suf}" or p.endswith(f"/{suf}"):
            return suf
    return None

class CmdCursor:
    def __init__(self, *, argv: list[str] | None = None, args: str = "", comm_full: str = "") -> None:
        self.argv = argv
        self.idx = 0
        self.rest = args.strip() if argv is None else ""
        self.comm_full = comm_full if argv is None else ""

    def has_more(self) -> bool:
        if self.argv is not None:
            return self.idx < len(self.argv)
        return bool(self.rest)

    def pop_initial_exe(self) -> str:
        if self.argv is not None:
            if self.idx >= len(self.argv):
                return ""
            exe = self.argv[self.idx]
            self.idx += 1
            return exe
        exe, rest = split_exe_and_rest(self.rest, self.comm_full)
        self.rest = rest
        self.comm_full = ""
        return exe

    def pop_any_exe(self) -> str:
        if self.argv is not None:
            if self.idx >= len(self.argv):
                return ""
            exe = self.argv[self.idx]
            self.idx += 1
            return exe
        exe, rest = extract_leading_any_exe(self.rest)
        self.rest = rest
        return exe

    def peek_token(self) -> str:
        if self.argv is not None:
            return self.argv[self.idx] if self.idx < len(self.argv) else ""
        tok, _ = pop_token(self.rest)
        return tok

    def pop_token(self) -> str:
        if self.argv is not None:
            if self.idx >= len(self.argv):
                return ""
            tok = self.argv[self.idx]
            self.idx += 1
            return tok
        tok, rest = pop_token(self.rest)
        self.rest = rest
        return tok

    def pop_script_matching(self, suffixes: tuple[str, ...]) -> tuple[str, str] | None:
        if self.argv is not None:
            if self.idx >= len(self.argv):
                return None
            raw = self.argv[self.idx]
            suf = match_script_suffix(raw, suffixes)
            if suf is None:
                return None
            self.idx += 1
            return raw, suf
        matched = extract_leading_path_matching(self.rest, suffixes)
        if matched is None:
            return None
        path, suf, after = matched
        self.rest = after
        return path, suf

    def remaining_tokens(self) -> list[str]:
        if self.argv is not None:
            return self.argv[self.idx :]
        return self.rest.split()

    def clone_with_prefix(self, first_tok: str) -> CmdCursor:
        if self.argv is not None:
            return CmdCursor(argv=[first_tok, *self.argv[self.idx :]])
        return CmdCursor(args=f"{first_tok} {self.rest}".strip(), comm_full=first_tok)

def classify_cursor(cursor: CmdCursor, *, allow_bare_start_sh: bool = False) -> dict | None:
    exe = cursor.pop_initial_exe()
    if not exe:
        return None
    while Path(exe).name == "env":
        if not cursor.has_more():
            return None
        while cursor.has_more():
            tok = cursor.peek_token()
            if tok == "--":
                cursor.pop_token()
                break
            if tok in {"-u", "-C", "-P"}:
                cursor.pop_token()
                cursor.pop_token()
                continue
            if tok.startswith("-") or ("=" in tok and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok)):
                cursor.pop_token()
                continue
            break
        exe = cursor.pop_any_exe()
        if not exe:
            return None
    if Path(exe).name == "uv":
        if cursor.pop_token() != "run":
            return None
        while cursor.has_more():
            tok = cursor.peek_token()
            if tok == "--":
                cursor.pop_token()
                break
            if tok in {"--package", "--group", "--directory", "--project", "--python"}:
                cursor.pop_token()
                cursor.pop_token()
                continue
            if tok.startswith("-"):
                cursor.pop_token()
                continue
            break
        exe = cursor.pop_any_exe()
        if not exe:
            return None

    exe_name = Path(exe).name
    if is_python_exe(exe):
        while cursor.has_more():
            tok = cursor.peek_token()
            if not tok.startswith("-"):
                break
            if tok == "-":
                return None
            cursor.pop_token()
            if tok == "--":
                break
            if tok.startswith("--"):
                if tok in {"--help", "--help-env", "--help-xoptions", "--help-all", "--version"}:
                    return None
                if tok == "--check-hash-based-pycs":
                    if not cursor.has_more():
                        return None
                    cursor.pop_token()
                continue
            flags = tok[1:]
            pos = 0
            while pos < len(flags):
                ch = flags[pos]
                if ch == "c":
                    return None
                if ch == "m":
                    if pos + 1 < len(flags):
                        mod = flags[pos + 1 :]
                    else:
                        mod = cursor.pop_token()
                    if not mod:
                        return None
                    if mod in API_WORKER_MODULES:
                        return {"kind": "api_or_worker", "exe": exe, "module": mod, "script_path": "", "script_rel": ""}
                    if mod == "trading_max.cli":
                        return {"kind": "cli", "exe": exe, "module": mod, "script_path": "", "script_rel": ""}
                    if mod == "uvicorn" and check_uvicorn_tokens(cursor.remaining_tokens()):
                        return {"kind": "api_or_worker", "exe": exe, "module": "uvicorn", "script_path": "", "script_rel": ""}
                    return None
                if ch in {"W", "X"}:
                    if pos + 1 < len(flags):
                        break
                    if not cursor.has_more():
                        return None
                    cursor.pop_token()
                    break
                pos += 1
        if not cursor.has_more():
            return None
        matched_tool = cursor.pop_script_matching(("uvicorn", "trading-max", "node", "nodejs", "uv"))
        if matched_tool is None:
            return None
        tool_path, tool_name = matched_tool
        if tool_name == "uvicorn" and check_uvicorn_tokens(cursor.remaining_tokens()):
            return {"kind": "api_or_worker", "exe": exe, "module": "uvicorn", "script_path": tool_path, "script_rel": ""}
        if tool_name == "trading-max" and check_trading_max_cli_tokens(cursor.remaining_tokens()):
            return {"kind": "cli", "exe": exe, "module": "trading-max", "script_path": tool_path, "script_rel": ""}
        if tool_name in NODE_NAMES or tool_name == "uv":
            return classify_cursor(cursor.clone_with_prefix(tool_path), allow_bare_start_sh=allow_bare_start_sh)
        return None

    if exe_name == "uvicorn":
        if check_uvicorn_tokens(cursor.remaining_tokens()):
            return {"kind": "api_or_worker", "exe": exe, "module": "uvicorn", "script_path": exe, "script_rel": ""}
        return None

    if exe_name == "trading-max":
        if check_trading_max_cli_tokens(cursor.remaining_tokens()):
            return {"kind": "cli", "exe": exe, "module": "trading-max", "script_path": exe, "script_rel": ""}
        return None

    if exe_name in SHELL_NAMES:
        while cursor.has_more():
            tok = cursor.peek_token()
            if not tok.startswith("-") and not tok.startswith("+"):
                break
            if tok == "--":
                cursor.pop_token()
                break
            if tok in {"-o", "+o"}:
                cursor.pop_token()
                cursor.pop_token()
                continue
            if re.fullmatch(r"[-+][A-Za-z]+", tok):
                if "c" in tok or "s" in tok:
                    return None
                cursor.pop_token()
                continue
            if tok.startswith("-"):
                return None
            break
        if not cursor.has_more():
            return None
        matched_local = cursor.pop_script_matching(LOCAL_SCRIPT_SUFFIXES)
        if matched_local is not None:
            return {"kind": "local_script", "exe": exe, "module": "", "script_path": matched_local[0], "script_rel": matched_local[1]}
        matched_macos = cursor.pop_script_matching(MACOS_SCRIPT_SUFFIXES)
        if matched_macos is not None:
            return {"kind": "macos_script", "exe": exe, "module": "", "script_path": matched_macos[0], "script_rel": matched_macos[1]}
        if allow_bare_start_sh:
            first_tok = cursor.peek_token()
            if first_tok in {"start.sh", "./start.sh"}:
                return {"kind": "local_script", "exe": exe, "module": "", "script_path": "", "script_rel": "deploy/local/start.sh"}
        return None

    if exe_name in NODE_NAMES:
        while cursor.has_more():
            tok = cursor.peek_token()
            if not tok.startswith("-"):
                break
            cursor.pop_token()
            if tok == "--":
                break
            if tok in {"-e", "--eval", "-p", "--print", "-c", "--check"}:
                return None
            if tok in {"-r", "--require", "--import", "--loader", "--conditions", "-C", "--env-file"}:
                cursor.pop_token()
                continue
            continue
        if not cursor.has_more():
            return None
        matched_web = cursor.pop_script_matching(WEB_SERVER_SUFFIXES)
        if matched_web is not None:
            return {"kind": "web_server", "exe": exe, "module": "", "script_path": matched_web[0], "script_rel": matched_web[1]}
        return None

    suf_local = match_script_suffix(exe, LOCAL_SCRIPT_SUFFIXES)
    if suf_local is not None:
        return {"kind": "local_script", "exe": exe, "module": "", "script_path": exe, "script_rel": suf_local}
    suf_macos = match_script_suffix(exe, MACOS_SCRIPT_SUFFIXES)
    if suf_macos is not None:
        return {"kind": "macos_script", "exe": exe, "module": "", "script_path": exe, "script_rel": suf_macos}
    return None

def classify_tm_process(p: dict, *, allow_bare_start_sh: bool = False) -> dict | None:
    pid = p.get("pid", "")
    argv = proc_argv_from_procfs(pid) if pid else None
    if argv is not None:
        cursor = CmdCursor(argv=argv)
    else:
        cursor = CmdCursor(args=p.get("args", ""), comm_full=p.get("comm_full", ""))
    return classify_cursor(cursor, allow_bare_start_sh=allow_bare_start_sh)

def path_in_dir(p: Path, root: Path) -> bool:
    rr = root.resolve(strict=False)
    if p == rr or rr in p.parents:
        return True
    rp = p.resolve(strict=False)
    return rp == rr or rr in rp.parents

def normalize_keep_leaf(raw: str, base_cwd: str = "") -> Path | None:
    val = raw.strip()
    if not val:
        return None
    p = Path(val).expanduser()
    if not p.is_absolute():
        if not base_cwd:
            return None
        p = Path(base_cwd) / p
    norm = Path(os.path.normpath(str(p)))
    return norm.parent.resolve(strict=False) / norm.name

def nearest_git_root(path: Path | None, *, keep_leaf: bool = False) -> Path | None:
    if path is None:
        return None
    if keep_leaf:
        cur = path.parent.resolve(strict=False)
    else:
        resolved = path.resolve(strict=False)
        cur = resolved if resolved.is_dir() else resolved.parent
    for cand in (cur, *cur.parents):
        if (cand / ".git").exists():
            return cand.resolve(strict=False)
    return None

def is_venv_bin_path(exe_norm: Path) -> bool:
    if len(exe_norm.parts) < 3 or exe_norm.parent.name != "bin":
        return False
    venv_dir = exe_norm.parents[1]
    return (venv_dir / "pyvenv.cfg").is_file() or venv_dir.name in {".venv", "venv"}

def is_tm_checkout_dir(root: Path) -> bool:
    if (root / "deploy" / "local" / "upgrade.sh").is_file():
        return True
    if (root / "backend" / "src" / "trading_max" / "__init__.py").is_file():
        return True
    if (root / "hub" / "backend" / "src" / "trading_max" / "__init__.py").is_file():
        return True
    return False

def script_checkout_root(script_norm: Path, script_rel: str) -> Path | None:
    rel_parts = Path(script_rel).parts
    if not rel_parts or len(script_norm.parts) <= len(rel_parts):
        return None
    cand = script_norm.parents[len(rel_parts) - 1]
    try:
        if script_norm.relative_to(cand) != Path(script_rel):
            return None
    except ValueError:
        return None
    return cand.resolve(strict=False)

def looks_like_tm_pythonpath_entry(entry_path: Path) -> bool:
    if entry_path.parts[-2:] in {("backend", "src"), ("hub", "api"), ("services", "api")}:
        return True
    if entry_path.parts[-3:] == ("hub", "backend", "src"):
        return True
    if (entry_path / "trading_max" / "__init__.py").is_file():
        return True
    if (entry_path / "trading_max_api" / "__init__.py").is_file():
        return True
    if (entry_path / "services" / "api" / "trading_max_api" / "__init__.py").is_file():
        return True
    if (entry_path / "deploy" / "local" / "upgrade.sh").is_file():
        return True
    return False

def classify_app_ownership(p: dict, parsed: dict) -> str:
    cwd_root: Path | None = None
    non_cwd_roots: list[Path] = []
    foreign_evidence = False
    pid = p["pid"]
    cwd = proc_cwd(pid)
    if cwd:
        cwd_path = Path(cwd).resolve(strict=False)
        cwd_root = nearest_git_root(cwd_path, keep_leaf=False)
        if cwd_root is not None and cwd_root != app_root:
            foreign_evidence = True

    kind = parsed.get("kind") or ""
    exe_raw = parsed.get("exe") or ""
    if kind in {"api_or_worker", "cli"} and exe_raw and ("/" in exe_raw or exe_raw.startswith(".")):
        exe_norm = normalize_keep_leaf(exe_raw, cwd)
        if exe_norm is not None:
            if is_venv_bin_path(exe_norm):
                exe_root = nearest_git_root(exe_norm, keep_leaf=True)
                if exe_root is not None:
                    non_cwd_roots.append(exe_root)
                    if exe_root != app_root:
                        foreign_evidence = True
                else:
                    foreign_evidence = True
            else:
                exe_root = nearest_git_root(exe_norm, keep_leaf=True)
                if exe_root is not None and (exe_root == app_root or is_tm_checkout_dir(exe_root)):
                    non_cwd_roots.append(exe_root)
                    if exe_root != app_root:
                        foreign_evidence = True

    script_raw = parsed.get("script_path") or ""
    script_rel = parsed.get("script_rel") or ""
    if script_raw:
        s_norm = normalize_keep_leaf(script_raw, cwd)
        if s_norm is not None:
            g_root = nearest_git_root(s_norm, keep_leaf=True)
            if script_rel:
                s_root = script_checkout_root(s_norm, script_rel)
                if s_root is not None:
                    non_cwd_roots.append(s_root)
                    if s_root != app_root:
                        foreign_evidence = True
                if g_root is not None:
                    non_cwd_roots.append(g_root)
                    if g_root != app_root:
                        foreign_evidence = True
                if s_root is None and g_root is None:
                    foreign_evidence = True
            elif is_venv_bin_path(s_norm):
                if g_root is not None:
                    non_cwd_roots.append(g_root)
                    if g_root != app_root:
                        foreign_evidence = True
                else:
                    foreign_evidence = True
            elif g_root is not None and (g_root == app_root or is_tm_checkout_dir(g_root)):
                non_cwd_roots.append(g_root)
                if g_root != app_root:
                    foreign_evidence = True

    pp = proc_env_vars(pid).get("PYTHONPATH", "")
    if pp:
        for raw_entry in pp.split(os.pathsep):
            raw_entry = raw_entry.strip()
            if not raw_entry:
                continue
            ep_raw = Path(raw_entry).expanduser()
            if not ep_raw.is_absolute():
                if not cwd:
                    continue
                ep_raw = Path(cwd) / ep_raw
            ep = ep_raw.resolve(strict=False)
            pp_root = nearest_git_root(ep, keep_leaf=False)
            if pp_root is not None:
                non_cwd_roots.append(pp_root)
                if pp_root != app_root:
                    foreign_evidence = True
            elif looks_like_tm_pythonpath_entry(ep):
                foreign_evidence = True

    if foreign_evidence:
        return "other_app"
    all_roots = ([cwd_root] if cwd_root is not None else []) + non_cwd_roots
    if not all_roots:
        return "unknown"
    if any(r != app_root for r in all_roots):
        return "other_app"
    if not non_cwd_roots:
        return "cwd_only"
    return "this_app"

def infer_process_state_root(pid: str, by_parent: dict[str, list[dict]]) -> str:
    env_sr = proc_env_state_root(pid)
    if env_sr:
        return env_sr
    for open_p in proc_open_paths(pid):
        if path_in_dir(open_p, state_root):
            return str(state_root)
        for marker in ("/logs/api.log", "/logs/worker.log", "/logs/web.log", "/trading_max.db", "/secrets/trading_max.env"):
            s = str(open_p)
            if s.endswith(marker):
                return str(Path(s[:-len(marker)]).resolve(strict=False))
    for child in by_parent.get(pid, []):
        c_sr = proc_env_state_root(child["pid"])
        if c_sr:
            return c_sr
    return ""

procs_all = all_processes_with_args()
by_pid = {p["pid"]: p for p in procs_all}
by_parent: dict[str, list[dict]] = {}
for p in procs_all:
    by_parent.setdefault(p["ppid"], []).append(p)

self_pid = str(os.getpid())
ancestor_pids: set[str] = set()
cur = self_pid
while cur and cur not in ancestor_pids:
    ancestor_pids.add(cur)
    cur = by_pid.get(cur, {}).get("ppid", "")

def scan_unowned_tm_writers(owned_pids: set[str]) -> tuple[list[dict], list[str]]:
    same_app_state_orphans: list[dict] = []
    blockers: list[str] = []
    for p in procs_all:
        pid = p["pid"]
        if pid in ancestor_pids or pid in owned_pids:
            continue
        if is_descendant(pid, self_pid, by_pid):
            continue
        parsed = classify_tm_process(p)
        if parsed is None:
            continue
        ownership = classify_app_ownership(p, parsed)
        inferred_sr = infer_process_state_root(pid, by_parent)
        if inferred_sr == str(state_root):
            if ownership == "this_app":
                same_app_state_orphans.append(p)
            elif ownership == "cwd_only":
                blockers.append(
                    f"ambiguous writer on {state_root} (only cwd matches {app_root}; stop pid {pid} manually before retrying): pid {pid} ({p['comm']})"
                )
            else:
                blockers.append(
                    f"other checkout writer on {state_root} (stop pid {pid} manually before retrying): pid {pid} ({p['comm']})"
                )
        elif not inferred_sr:
            if ownership == "this_app":
                if state_root == DEFAULT_STATE:
                    same_app_state_orphans.append(p)
                else:
                    blockers.append(
                        f"unverified Trading Max process in {app_root} with unknown state root (stop pid {pid} manually before retrying): pid {pid} ({p['comm']})"
                    )
            elif ownership == "cwd_only" and state_root == DEFAULT_STATE:
                blockers.append(
                    f"ambiguous writer with unknown state root (only cwd matches {app_root}; stop pid {pid} manually before retrying): pid {pid} ({p['comm']})"
                )
    return same_app_state_orphans, blockers

if mode_arg == "verify_stopped":
    orphans, blockers = scan_unowned_tm_writers(set())
    issues = blockers + [f"active writer pid {p['pid']} ({p['comm']})" for p in orphans]
    if issues:
        raise SystemExit("writers still active: " + "; ".join(issues))
    print(json.dumps({"ok": True}))
    raise SystemExit(0)

if mode_arg == "service":
    if not is_macos_host:
        raise SystemExit("macOS login-service mode requires macOS")
    loaded = []
    agent_pids: dict[str, dict] = {}
    for name in ("backup", "web", "worker", "api"):
        target = f"gui/{uid}/{prefix}.{name}"
        try:
            proc = subprocess.run([launchctl, "print", target], capture_output=True, text=True, check=False)
        except OSError as exc:
            raise SystemExit(f"failed to run launchctl ({launchctl}): {exc}") from exc
        if proc.returncode == 0:
            loaded.append(name)
            m = re.search(r"\bpid = (\d+)", proc.stdout)
            if m:
                pid = m.group(1)
                info = by_pid.get(pid)
                if info:
                    agent_pids[name] = info
                else:
                    agent_pids[name] = {"pid": pid, "pgid": pid, "lstart": "", "comm": name}

    allowed_roots = [v["pid"] for v in agent_pids.values()]
    owned: set[str] = set()
    for root in allowed_roots:
        owned.add(root)
        for d in collect_descendants(root, procs_all):
            owned.add(d["pid"])

    conflicts = []
    for port, pids in ((api_port, api_pids), (web_port, web_pids)):
        for pid in pids:
            if pid in owned:
                continue
            comm = by_pid.get(pid, {}).get("comm", "unknown")
            conflicts.append(f"port {port}: pid {pid} ({comm})")

    orphans, blockers = scan_unowned_tm_writers(owned)
    if conflicts:
        raise SystemExit("port conflict: " + ", ".join(conflicts))
    if blockers:
        raise SystemExit("writer conflict: " + "; ".join(blockers))

    stray_targets: list[dict] = []
    seen_stray: set[str] = set()
    for orph in orphans:
        for item in [orph, *collect_descendants(orph["pid"], procs_all)]:
            if item["pid"] not in seen_stray:
                seen_stray.add(item["pid"])
                stray_targets.append(item)

    print(
        json.dumps(
            {
                "loaded": loaded,
                "agents": agent_pids,
                "stray_targets": stray_targets,
            }
        )
    )
    raise SystemExit(0)

def verify_launcher(pid: str, meta: dict[str, str] | None) -> dict:
    info = ps_info(pid)
    if info is None:
        raise SystemExit(f"launcher pid {pid} is not alive")
    if meta is not None:
        if meta.get("pid") != pid:
            raise SystemExit(f"start.meta pid mismatch ({meta.get('pid')} != {pid})")
        if meta.get("lstart") and " ".join(meta["lstart"].split()) != " ".join(info["lstart"].split()):
            raise SystemExit(
                f"stale start.pid ({pid}): process start time changed (PID reused); refusing to terminate unrelated process {info['comm']}"
            )
        if meta.get("app_root") and Path(meta["app_root"]).resolve(strict=False) != app_root:
            raise SystemExit(f"start.meta belongs to another checkout: {meta.get('app_root')}")
        if meta.get("state_root") and Path(meta["state_root"]).resolve(strict=False) != state_root:
            raise SystemExit(f"start.meta belongs to another state directory: {meta.get('state_root')}")
    else:
        raise SystemExit(
            f"live PID {pid} ({info['comm']}) in start.pid has no matching start.meta ownership record; refusing to terminate"
        )
    parsed_launcher = classify_tm_process(info, allow_bare_start_sh=True)
    launcher_ownership = classify_app_ownership(info, parsed_launcher) if parsed_launcher is not None else "unknown"
    allowed_launcher_ownership = {"this_app"}
    if parsed_launcher is not None and not parsed_launcher.get("script_path") and meta.get("app_root"):
        allowed_launcher_ownership.add("cwd_only")
    if (
        parsed_launcher is None
        or parsed_launcher.get("kind") != "local_script"
        or parsed_launcher.get("script_rel") != "deploy/local/start.sh"
        or launcher_ownership not in allowed_launcher_ownership
    ):
        raise SystemExit(
            f"stale start.pid ({pid}): running process {info['comm']} is not Trading Max start.sh"
        )
    env_sr = proc_env_state_root(pid)
    if env_sr and Path(env_sr).resolve(strict=False) != state_root:
        raise SystemExit(f"launcher pid {pid} serves a different state root ({env_sr})")
    return info

pid_file = state_root / "runtime" / "start.pid"
meta_file = state_root / "runtime" / "start.meta"
meta: dict[str, str] | None = None
if meta_file.is_file():
    meta = {}
    for line in meta_file.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            meta[k.strip()] = v.strip()

recorded_pid = ""
if pid_file.is_file():
    raw = pid_file.read_text(encoding="utf-8").strip()
    if raw.isdigit():
        recorded_pid = raw

verified_parent: dict | None = None
if recorded_pid and ps_info(recorded_pid) is not None:
    verified_parent = verify_launcher(recorded_pid, meta)
elif recorded_pid and meta is not None and meta.get("pid") == recorded_pid:
    pass

listener_items = [(api_port, p) for p in api_pids] + [(web_port, p) for p in web_pids]
conflicts: list[str] = []
verified_children: list[dict] = []
discovered_parents: dict[str, dict] = {}

for port, pid in listener_items:
    info = ps_info(pid)
    if info is None:
        continue
    if verified_parent is not None:
        if not is_descendant(pid, verified_parent["pid"], by_pid):
            conflicts.append(f"port {port}: pid {pid} ({info['comm']})")
            continue
        env_sr = proc_env_state_root(pid)
        if env_sr and Path(env_sr).resolve(strict=False) != state_root:
            conflicts.append(f"port {port}: pid {pid} ({info['comm']})")
            continue
        verified_children.append(info)
    else:
        ppid = info["ppid"]
        parent_info = ps_info(ppid) if ppid and ppid != "1" else None
        parsed_info = classify_tm_process(info)
        is_our_component = (
            parsed_info is not None
            and (
                parsed_info.get("kind") in {"api_or_worker", "web_server"}
                or (
                    parsed_info.get("kind") == "local_script"
                    and parsed_info.get("script_rel") in {"deploy/local/run-api.sh", "deploy/local/run-web.sh"}
                )
            )
            and classify_app_ownership(info, parsed_info) == "this_app"
        )
        parsed_parent = classify_tm_process(parent_info) if parent_info is not None else None
        is_our_parent = (
            parent_info is not None
            and parsed_parent is not None
            and parsed_parent.get("kind") == "local_script"
            and parsed_parent.get("script_rel") == "deploy/local/start.sh"
            and classify_app_ownership(parent_info, parsed_parent) == "this_app"
        )
        env_sr = proc_env_state_root(pid)
        if (
            is_our_parent
            and infer_process_state_root(ppid, by_parent) == str(state_root)
            and is_our_component
        ):
            if recorded_pid and recorded_pid != ppid:
                conflicts.append(f"port {port}: pid {pid} ({info['comm']})")
                continue
            discovered_parents[ppid] = parent_info
            verified_children.append(info)
        elif is_our_component and env_sr == str(state_root):
            verified_children.append(info)
        else:
            conflicts.append(f"port {port}: pid {pid} ({info['comm']})")

if conflicts:
    raise SystemExit("port conflict: " + ", ".join(conflicts))

if verified_parent is not None and not verified_children and (api_pids or web_pids):
    raise SystemExit("foreground launcher state does not match active port listeners")

if verified_parent is None and len(discovered_parents) > 1:
    raise SystemExit("multiple foreground launchers detected on ports")

if verified_parent is None and len(discovered_parents) == 1:
    verified_parent = next(iter(discovered_parents.values()))

targets: list[dict] = []
seen_pids: set[str] = set()
if verified_parent is not None:
    targets.append(verified_parent)
    seen_pids.add(verified_parent["pid"])
    for desc in collect_descendants(verified_parent["pid"], procs_all):
        if desc["pid"] not in seen_pids:
            seen_pids.add(desc["pid"])
            targets.append(desc)
for child in verified_children:
    if child["pid"] not in seen_pids:
        seen_pids.add(child["pid"])
        targets.append(child)

orphans, blockers = scan_unowned_tm_writers(seen_pids)
if blockers:
    raise SystemExit("writer conflict: " + "; ".join(blockers))

stray_targets: list[dict] = []
seen_stray: set[str] = set()
for orph in orphans:
    for item in [orph, *collect_descendants(orph["pid"], procs_all)]:
        if item["pid"] not in seen_pids:
            seen_pids.add(item["pid"])
            targets.append(item)
        if item["pid"] not in seen_stray:
            seen_stray.add(item["pid"])
            stray_targets.append(item)

print(
    json.dumps(
        {
            "parent": verified_parent,
            "children": [c["pid"] for c in verified_children],
            "targets": targets,
            "stray_targets": stray_targets,
        }
    )
)
PY
}

check_foreground_state() {
  local preserve_was_running="${1:-0}"
  if [[ "$MODE" != "foreground" ]]; then
    return 0
  fi
  local py
  py="$(resolve_python)"
  local inspected
  if ! inspected="$(_inspect_processes_py foreground)"; then
    die 65 "foreground process or port check failed (resolve conflicts before upgrading)"
  fi

  FOREGROUND_TARGETS_JSON="$inspected"
  FOREGROUND_PID="$("$py" -c 'import json,sys; p=json.loads(sys.argv[1])["parent"]; print(p["pid"] if p else "")' "$inspected")"
  FOREGROUND_PID_LSTART="$("$py" -c 'import json,sys; p=json.loads(sys.argv[1])["parent"]; print(p["lstart"] if p else "")' "$inspected")"
  FOREGROUND_CHILD_PIDS="$("$py" -c 'import json,sys; print(" ".join(json.loads(sys.argv[1])["children"]))' "$inspected")"
  STRAY_WRITERS_TARGETS_JSON="$("$py" -c 'import json,sys; d=json.loads(sys.argv[1]); print(json.dumps({"parent":None,"targets":d["stray_targets"]}) if d["stray_targets"] else "")' "$inspected")"
  if [[ "$preserve_was_running" != "1" ]]; then
    if [[ -n "$FOREGROUND_PID" || -n "$FOREGROUND_CHILD_PIDS" ]]; then
      FOREGROUND_WAS_RUNNING=1
    fi
  fi
}

check_service_ports_and_inventory() {
  if [[ "$MODE" != "service" ]]; then
    return 0
  fi
  if ! is_macos; then
    die 65 "macOS login-service mode requires macOS"
  fi
  local py
  py="$(resolve_python)"
  local service_info
  if ! service_info="$(_inspect_processes_py service)"; then
    die 65 "service port or stray writer check failed"
  fi
  SERVICE_TARGETS_JSON="$service_info"
  LOADED_SERVICES="$("$py" -c 'import json,sys; print(" ".join(json.loads(sys.argv[1])["loaded"]))' "$service_info")"
  STRAY_WRITERS_TARGETS_JSON="$("$py" -c 'import json,sys; d=json.loads(sys.argv[1]); print(json.dumps({"parent":None,"targets":d["stray_targets"]}) if d["stray_targets"] else "")' "$service_info")"
}

verify_no_active_writers() {
  _inspect_processes_py verify_stopped >/dev/null || return 1
  if ! wait_for_ports_closed 10; then
    report_surviving_listeners
    return 1
  fi
  return 0
}

backup_state_root() {
  local kind="$1"
  local backup_root_raw="${TRADING_MAX_BACKUP_ROOT:-$HOME/Backups/Trading Max}"
  local custom_root_set=0
  if [[ -n "${TRADING_MAX_BACKUP_ROOT:-}" ]]; then
    custom_root_set=1
  fi
  local py
  py="$(resolve_python)"

  local safe_prev safe_target
  safe_prev="$(printf '%s' "$PREVIOUS_LABEL" | tr -c 'A-Za-z0-9._-' '_')"
  safe_target="$(printf '%s' "$TARGET_TAG" | tr -c 'A-Za-z0-9._-' '_')"
  local stamp
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  local timeout_sec="${TRADING_MAX_UPGRADE_BACKUP_TIMEOUT_SECONDS:-60}"
  local fp_out=""
  if [[ "$kind" == "upgrade" ]]; then
    fp_out="$QUIESCENT_FINGERPRINT_FILE"
  elif [[ "$kind" == "online" ]]; then
    fp_out="$ONLINE_FINGERPRINT_FILE"
  fi
  local result_file="$TMP_WORK_DIR/backup-${kind}-result"
  rm -f "$result_file"

  log "Backing up external state directory $STATE_ROOT ($kind)"
  local script_file="$TMP_WORK_DIR/backup-${kind}.py"
  cat >"$script_file" <<'PY'
from __future__ import annotations

import json
import os
import shlex
import shutil
import sqlite3
import stat
import sys
import time
from contextlib import closing
from pathlib import Path

fp_lib_dir = sys.argv[9]
if fp_lib_dir not in sys.path:
    sys.path.insert(0, fp_lib_dir)
import tm_fp_lib

app_root = Path(sys.argv[1]).resolve(strict=False)
state_root = Path(sys.argv[2]).resolve(strict=False)
backup_root_input = os.path.expanduser(sys.argv[3])
custom_root_set = sys.argv[4] == "1"
base_name = sys.argv[5]
timeout_seconds = max(0.5, float(sys.argv[6]))
fp_out = sys.argv[7]
result_file = Path(sys.argv[8])
backup_kind = sys.argv[10]
tx_id = sys.argv[11]

if sys.stdin.buffer.readline() != b"ready\n":
    raise SystemExit("backup supervisor exited before recording the child in the upgrade journals")

raw_backup_root = Path(os.path.abspath(backup_root_input))

def reject_symlink_components(target: Path) -> None:
    if target.is_symlink():
        raise SystemExit(f"refusing symlinked backup root: {target}")
    # Check existing user ancestors (allowing macOS top-level /var, /tmp, /etc system symlinks).
    system_symlinks = {Path("/var"), Path("/tmp"), Path("/etc")} if sys.platform == "darwin" else set()
    cur = target.parent
    while cur != cur.parent:
        if cur not in system_symlinks and cur.is_symlink():
            raise SystemExit(f"refusing symlinked ancestor in backup path: {cur}")
        cur = cur.parent

reject_symlink_components(raw_backup_root)
backup_root_resolved = raw_backup_root.resolve(strict=False)

def overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents

if overlaps(backup_root_resolved, state_root):
    raise SystemExit(f"backup root {raw_backup_root} must be outside state root {state_root}")
if overlaps(backup_root_resolved, app_root):
    raise SystemExit(f"backup root {raw_backup_root} must be outside source checkout {app_root}")

uid = os.getuid()
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)

def open_dir_nofollow(path: Path) -> int:
    try:
        fd = os.open(path, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
    except OSError as exc:
        if path.is_symlink():
            raise SystemExit(f"refusing symlinked backup directory: {path}") from exc
        raise SystemExit(f"failed to open backup directory {path}: {exc}") from exc
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode):
        os.close(fd)
        raise SystemExit(f"backup path is not a directory: {path}")
    return fd

def ensure_private_dir(path: Path) -> None:
    reject_symlink_components(path)
    if path.exists() or path.is_symlink():
        fd = open_dir_nofollow(path)
        try:
            st = os.fstat(fd)
            if st.st_uid != uid:
                raise SystemExit(f"backup directory is not owned by current user: {path}")
            os.fchmod(fd, 0o700)
            st2 = os.fstat(fd)
            if stat.S_IMODE(st2.st_mode) != 0o700:
                raise SystemExit(f"failed to enforce 0700 on backup directory: {path}")
        finally:
            os.close(fd)
    else:
        missing = []
        parent = path
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        for created in missing:
            tm_fp_lib.sync_directory(created.parent, barrier=False)
        fd = open_dir_nofollow(path)
        try:
            os.fchmod(fd, 0o700)
            st2 = os.fstat(fd)
            if stat.S_IMODE(st2.st_mode) != 0o700:
                raise SystemExit(f"failed to enforce 0700 on backup directory: {path}")
        finally:
            os.close(fd)

if custom_root_set and (raw_backup_root.exists() or raw_backup_root.is_symlink()):
    fd = open_dir_nofollow(raw_backup_root)
    try:
        st = os.fstat(fd)
        use_private_sub = (stat.S_IMODE(st.st_mode) & 0o077) != 0 or st.st_uid != uid
    finally:
        os.close(fd)
    if use_private_sub:
        backup_container = raw_backup_root / f"trading-max-backups-{uid}"
        ensure_private_dir(backup_container)
    else:
        ensure_private_dir(raw_backup_root)
        backup_container = raw_backup_root
else:
    ensure_private_dir(raw_backup_root)
    backup_container = raw_backup_root

backup_dir = backup_container / base_name
counter = 1
while backup_dir.exists() or (backup_container / f".partial-{backup_dir.name}-{os.getpid()}").exists():
    backup_dir = backup_container / f"{base_name}-{counter}"
    counter += 1

staging = backup_container / f".partial-{backup_dir.name}-{os.getpid()}"

raise_walk_error = tm_fp_lib.raise_walk_error
is_transient = tm_fp_lib.is_transient
is_sqlite_db = tm_fp_lib.is_sqlite_db

deadline = time.monotonic() + timeout_seconds

def backup_sqlite(src: Path, dst: Path, *, in_secrets: bool) -> None:
    if src.is_symlink() or not src.is_file():
        raise SystemExit(f"refusing non-regular or symlinked SQLite database: {src}")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"backup time budget ({timeout_seconds}s) exceeded before {src}")
    src_conn = sqlite3.connect(
        f"{src.as_uri()}?mode=ro",
        uri=True,
        timeout=min(2.0, max(0.2, remaining)),
    )
    try:
        src_conn.execute("PRAGMA busy_timeout=500")
        dst_conn = sqlite3.connect(str(dst))
        try:
            def progress(_status: int, _remaining: int, _total: int) -> None:
                if time.monotonic() > deadline:
                    raise TimeoutError(
                        f"timed out backing up SQLite database {src} after {timeout_seconds}s"
                    )

            src_conn.backup(dst_conn, pages=64, progress=progress, sleep=0.1)
            integrity = dst_conn.execute("PRAGMA integrity_check").fetchall()
            if integrity != [("ok",)]:
                raise RuntimeError(f"SQLite backup integrity check failed for {src}: {integrity}")
        finally:
            dst_conn.close()
    finally:
        src_conn.close()
    mode = 0o600 if in_secrets else stat.S_IMODE(src.lstat().st_mode)
    os.chmod(dst, mode)

def _atomic_write_json(dest: Path, obj: object) -> str:
    raw = (json.dumps(obj, sort_keys=True) + "\n").encode("utf-8")
    tm_fp_lib.write_atomic(dest, raw)
    tm_fp_lib.sync_directory(dest.parent)
    return tm_fp_lib.sha256_file(dest)

def _parse_env(path: Path) -> dict[str, str]:
    vals: dict[str, str] = {}
    if not path.is_file():
        return vals
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, raw = stripped.split("=", 1)
        toks = shlex.split(raw, comments=False, posix=True)
        vals[k.strip()] = toks[0] if toks else ""
    return vals

total_bytes = 0
sqlite_dbs: set[Path] = set()
sidecar_skips: set[Path] = set()

for root_str, dirnames, filenames in os.walk(state_root, followlinks=False, onerror=raise_walk_error):
    root_path = Path(root_str)
    for dirname in dirnames:
        cand_dir = root_path / dirname
        if cand_dir.is_symlink():
            raise SystemExit(f"refusing symlinked directory in state root: {cand_dir}")
    for filename in filenames:
        candidate = root_path / filename
        rel_path = candidate.relative_to(state_root)
        if is_transient(rel_path):
            continue
        try:
            st = os.lstat(candidate)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            raise SystemExit(f"refusing symlink in state root: {candidate}")
        if not stat.S_ISREG(st.st_mode):
            continue
        total_bytes += st.st_size
        if is_sqlite_db(candidate):
            sqlite_dbs.add(candidate)
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar_skips.add(candidate.with_name(candidate.name + suffix))

free_bytes = shutil.disk_usage(backup_container).free
if free_bytes < total_bytes:
    raise SystemExit(
        f"insufficient disk space for backup: need {total_bytes} bytes, have {free_bytes} bytes"
    )

def finish_pending_receipt() -> None:
    latest = state_root / "latest.json"
    if not latest.is_file():
        return
    raw = latest.read_bytes()
    pointer = json.loads(raw)
    run_id = pointer.get("run_id") if isinstance(pointer, dict) else None
    if not isinstance(run_id, str) or Path(run_id).name != run_id or run_id in {"", ".", ".."}:
        return
    pending = state_root / "snapshots" / run_id / ".pending-publication"
    if not pending.is_file():
        return

    sys.path.insert(0, str(app_root / tm_fp_lib.checkout_backend_rel(app_root) / "src"))
    from trading_max.infrastructure.snapshots import SnapshotStore, _canonical_json, _snapshot_pointer

    store = SnapshotStore(state_root)
    with store.publication_lock():
        if not pending.is_file() or latest.read_bytes() != raw:
            return
        failure = f"snapshot {run_id} has incomplete publication marker"
        if pending.read_bytes() != raw or pending.with_name(".published").exists():
            raise SystemExit(failure)
        manifest = store.load(run_id).manifest
        content = _canonical_json(manifest.model_dump(mode="json", by_alias=False))
        if _canonical_json(_snapshot_pointer(manifest, content)) + b"\n" != raw:
            raise SystemExit(failure)

        database = (state_root / "trading_max.db").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(database, uri=True)) as connection:
            jobs = connection.execute(
                "SELECT j.trigger, j.job_id, j.scope FROM jobs j "
                "LEFT JOIN job_stages s ON s.job_id = j.job_id AND s.name = 'snapshot.publish' "
                "WHERE (j.snapshot_run_id = ? AND j.status = 'succeeded') "
                "OR (j.job_id = ? AND j.snapshot_run_id IS NULL AND j.status = 'failed' "
                "AND j.error_code = 'snapshot.commit_failed' "
                "AND s.status = 'failed' AND s.error_code = j.error_code)",
                (run_id, manifest.source.partition(":")[2]),
            ).fetchall()
        if len(jobs) != 1:
            raise SystemExit(failure)
        trigger, job_id, scope = jobs[0]
        trigger = "intraday" if trigger == "live" else trigger
        scope = "intraday" if scope == "live" else scope
        if manifest.source != f"{trigger}:{job_id}" or manifest.scope != scope:
            raise SystemExit(failure)
        tm_fp_lib.sync_directory(state_root)
        pending.replace(store.receipt_path)
        tm_fp_lib.sync_directory(pending.parent, barrier=False)
        tm_fp_lib.sync_directory(state_root)

finish_pending_receipt()
staging.mkdir(mode=0o700)
fp_sha256 = ""
sibling_manifest = backup_container / f".{backup_dir.name}.manifest.json"
try:
    os.chmod(staging, 0o700)
    for root_str, dirnames, filenames in os.walk(state_root, followlinks=False, onerror=raise_walk_error):
        rel = Path(root_str).relative_to(state_root)
        if is_transient(rel):
            dirnames[:] = []
            continue
        dst_dir = staging / rel
        dst_dir.mkdir(parents=True, exist_ok=True)
        for dirname in list(dirnames):
            src_sub = Path(root_str) / dirname
            rel_sub = src_sub.relative_to(state_root)
            if is_transient(rel_sub):
                dirnames.remove(dirname)
                continue
            if src_sub.is_symlink():
                raise SystemExit(f"refusing symlinked directory in state root: {src_sub}")
            dst_sub = dst_dir / dirname
            dst_sub.mkdir(exist_ok=True)
            if rel_sub == Path("secrets"):
                os.chmod(dst_sub, 0o700)
            else:
                os.chmod(dst_sub, stat.S_IMODE(src_sub.lstat().st_mode))
        for filename in filenames:
            src_file = Path(root_str) / filename
            rel_file = src_file.relative_to(state_root)
            if is_transient(rel_file):
                continue
            if src_file in sidecar_skips:
                continue
            dst_file = dst_dir / filename
            try:
                st = os.lstat(src_file)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode):
                raise SystemExit(f"refusing symlink in state root: {src_file}")
            if stat.S_ISSOCK(st.st_mode) or stat.S_ISFIFO(st.st_mode):
                continue
            in_secrets = bool(rel.parts and rel.parts[0] == "secrets")
            if src_file in sqlite_dbs or is_sqlite_db(src_file):
                for suffix in ("-wal", "-shm", "-journal"):
                    sidecar = dst_file.with_name(dst_file.name + suffix)
                    sidecar.unlink(missing_ok=True)
                backup_sqlite(src_file, dst_file, in_secrets=in_secrets)
            elif stat.S_ISREG(st.st_mode):
                is_sidecar = False
                for suffix in ("-wal", "-shm", "-journal"):
                    if src_file.name.endswith(suffix):
                        base = src_file.with_name(src_file.name[:-len(suffix)])
                        if base in sqlite_dbs or is_sqlite_db(base):
                            is_sidecar = True
                            break
                if is_sidecar:
                    continue
                try:
                    shutil.copy2(src_file, dst_file, follow_symlinks=False)
                except FileNotFoundError:
                    if (rel.parts and rel.parts[0] in {"logs", "runtime"}) or filename.startswith(".") or filename.endswith((".tmp", ".lock")):
                        continue
                    raise
                if in_secrets:
                    target_mode = 0o600 if rel_file == Path("secrets/trading_max.env") else (stat.S_IMODE(st.st_mode) & 0o600)
                    os.chmod(dst_file, target_mode)

    if (staging / "secrets").is_dir():
        os.chmod(staging / "secrets", 0o700)
    if (staging / "secrets/trading_max.env").is_file():
        os.chmod(staging / "secrets/trading_max.env", 0o600)

    env_vals = _parse_env(staging / "secrets/trading_max.env")
    tm_fp_lib.verify_snapshot_readonly(staging, app_root, env_vals)

    backed_db = staging / "trading_max.db"
    if backed_db.is_file():
        with closing(sqlite3.connect(f"{backed_db.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
            conn.execute("SELECT version FROM schema_migrations").fetchall()

    tm_fp_lib.sync_replica(staging)
    fp_payload = tm_fp_lib.compute_backup_fingerprint(staging)
    fp_payload["backup_kind"] = backup_kind
    fp_payload["backup_dir"] = str(backup_dir.resolve(strict=False))
    fp_payload["transaction_id"] = tx_id
    if fp_out:
        fp_sha256 = _atomic_write_json(Path(fp_out), fp_payload)
    _atomic_write_json(sibling_manifest, fp_payload)

    staging.rename(backup_dir)
    tm_fp_lib.sync_directory(backup_container)
except BaseException:
    if not backup_dir.exists():
        sibling_manifest.unlink(missing_ok=True)
    shutil.rmtree(staging, ignore_errors=True)
    raise

result_file.write_text(json.dumps({"backup_dir": str(backup_dir), "fp_sha256": fp_sha256}), encoding="utf-8")
PY

  run_supervised "backup-${kind}" "$APP_ROOT" "$py" "$script_file" "$APP_ROOT" "$STATE_ROOT" "$backup_root_raw" "$custom_root_set" \
    "${kind}-${stamp}-${safe_prev}-to-${safe_target}" "$timeout_sec" "$fp_out" "$result_file" "$TMP_WORK_DIR" "$kind" "$TX_ID" || return 1
  if [[ ! -f "$result_file" ]]; then
    return 1
  fi
  local res_json out_dir out_sha
  res_json="$(cat "$result_file")"
  out_dir="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["backup_dir"])' "$res_json")"
  out_sha="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("fp_sha256",""))' "$res_json")"
  rm -f "$result_file" "$script_file"

  if [[ "$kind" == "online" ]]; then
    ONLINE_BACKUP_DIR="$out_dir"
    ONLINE_FINGERPRINT_SHA256="$out_sha"
  else
    BACKUP_DIR="$out_dir"
    QUIESCENT_FINGERPRINT_SHA256="$out_sha"
  fi
  log "Backup created ($kind): $out_dir"
}

is_previous_install_runnable() {
  local backend_rel
  backend_rel="$(checkout_backend_rel)"
  local legacy_helper="$APP_ROOT/${backend_rel}/src/trading_max/synthesis/_pi"
  [[ -f "$APP_ROOT/apps/web/.next/BUILD_ID" && -f "$APP_ROOT/apps/web/.next/standalone/server.js" && -x "$APP_ROOT/.venv/bin/python" ]] &&
    [[ ! -f "$legacy_helper/package.json" || -f "$legacy_helper/node_modules/@earendil-works/pi-ai/package.json" ]]
}

save_previous_runtime() {
  local tx_runtime_dir="$GIT_DIR/upgrade-runtime-${TX_ID}"
  rm -rf "$tx_runtime_dir"
  mkdir -p "$tx_runtime_dir" || return 1
  chmod 700 "$tx_runtime_dir" || return 1
  local py
  py="$(resolve_python)"
  local script_file="$TMP_WORK_DIR/save-runtime.py"
  cat >"$script_file" <<'PY'
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

app_root = Path(sys.argv[1]).resolve(strict=True)
dst_root = Path(sys.argv[2])
is_macos_host = sys.argv[3] == "1"

def checkout_backend_rel(root: Path) -> str:
    migs = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "--name-only", "HEAD", "--", "hub/backend/migrations/"],
        capture_output=True,
        text=True,
        check=False,
    )
    init_chk = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", "HEAD:hub/backend/src/trading_max/__init__.py"],
        capture_output=True,
        text=True,
        check=False,
    )
    hub_init = root / "hub/backend/src/trading_max/__init__.py"
    if (
        migs.returncode == 0
        and any(p.strip().endswith(".sql") for p in migs.stdout.splitlines())
        and init_chk.returncode == 0
        and hub_init.is_file()
        and not hub_init.is_symlink()
    ):
        return "hub/backend"
    return "backend"

head_commit = subprocess.check_output(
    ["git", "-C", str(app_root), "rev-parse", "HEAD"],
    text=True,
).strip()
backend_rel = checkout_backend_rel(app_root)
if not (app_root / backend_rel / "src/trading_max/__init__.py").is_file():
    raise SystemExit(f"missing backend source tree for {backend_rel}")
pi_nm_rel = f"{backend_rel}/src/trading_max/synthesis/_pi/node_modules"
pi_marker_rel = f"{pi_nm_rel}/@earendil-works/pi-ai/package.json"
legacy_helper = (app_root / pi_nm_rel).parent.joinpath("package.json").is_file()

ITEMS = [
    ("apps/web/.next", "dir"),
    ("apps/web/node_modules", "dir"),
    (".venv", "dir"),
    (".build-info.json", "file"),
]
if legacy_helper:
    ITEMS.append((pi_nm_rel, "dir"))

was_runnable = (
    (app_root / "apps/web/.next/BUILD_ID").is_file()
    and (app_root / "apps/web/.next/standalone/server.js").is_file()
    and (not legacy_helper or (app_root / pi_marker_rel).is_file())
    and (app_root / ".venv/bin/python").exists()
)

def copy_tree(src: Path, dst: Path) -> None:
    if is_macos_host and sys.platform == "darwin":
        res = subprocess.run(["/bin/cp", "-cRp", str(src), str(dst)], capture_output=True, text=True, check=False)
        if res.returncode == 0:
            return
    shutil.copytree(src, dst, symlinks=True)

saved = {}
for rel, kind in ITEMS:
    src = app_root / rel
    dst = dst_root / rel
    if kind == "dir" and src.is_dir() and not src.is_symlink():
        dst.parent.mkdir(parents=True, exist_ok=True)
        copy_tree(src, dst)
        saved[rel] = True
    elif kind == "file" and src.is_file() and not src.is_symlink():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst, follow_symlinks=False)
        saved[rel] = True
    else:
        saved[rel] = False

saved_web_build_id = ""
saved_bid_file = dst_root / "apps/web/.next/BUILD_ID"
if saved_bid_file.is_file() and not saved_bid_file.is_symlink():
    saved_web_build_id = saved_bid_file.read_text(encoding="utf-8").strip()

complete = (
    bool(saved_web_build_id)
    and (dst_root / "apps/web/.next/standalone/server.js").is_file()
    and (not legacy_helper or (dst_root / pi_marker_rel).is_file())
    and (dst_root / ".venv/bin/python").exists()
    and os.access(dst_root / ".venv/bin/python", os.X_OK)
)
if was_runnable and not complete:
    raise SystemExit("saved runtime snapshot failed completeness verification")

(dst_root / "manifest.json").write_text(
    json.dumps(
        {
            "saved": saved,
            "complete": complete,
            "was_runnable": was_runnable,
            "backend_rel": backend_rel,
            "previous_commit": head_commit,
            "web_build_id": saved_web_build_id or None,
            "pi_nm_saved": bool(saved.get(pi_nm_rel)),
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY
  local macos_flag="0"
  if is_macos; then
    macos_flag="1"
  fi
  if run_supervised "save-runtime" "$APP_ROOT" "$py" "$script_file" "$APP_ROOT" "$tx_runtime_dir" "$macos_flag"; then
    rm -f "$script_file"
    SAVED_RUNTIME_DIR="$tx_runtime_dir"
    if [[ -f "$tx_runtime_dir/manifest.json" ]]; then
      SAVED_RUNTIME_COMPLETE="$("$py" -c 'import json,sys; print("1" if json.loads(open(sys.argv[1]).read()).get("complete") else "0")' "$tx_runtime_dir/manifest.json" 2>/dev/null || printf '0')"
      PREVIOUS_BACKEND_REL="$("$py" -c 'import json,sys; print(json.loads(open(sys.argv[1]).read()).get("backend_rel") or "")' "$tx_runtime_dir/manifest.json" 2>/dev/null || printf '%s' "$PREVIOUS_BACKEND_REL")"
      PREVIOUS_PI_NM_SAVED="$("$py" -c 'import json,sys; print("1" if json.loads(open(sys.argv[1]).read()).get("pi_nm_saved") else "0")' "$tx_runtime_dir/manifest.json" 2>/dev/null || printf '0')"
    else
      SAVED_RUNTIME_COMPLETE=0
      PREVIOUS_PI_NM_SAVED=0
    fi
    if is_previous_install_runnable && [[ "$SAVED_RUNTIME_COMPLETE" != "1" ]]; then
      rm -rf "$tx_runtime_dir"
      SAVED_RUNTIME_DIR=""
      SAVED_RUNTIME_COMPLETE=0
      PREVIOUS_PI_NM_SAVED=0
      return 1
    fi
    return 0
  fi
  rm -f "$script_file"
  rm -rf "$tx_runtime_dir"
  SAVED_RUNTIME_DIR=""
  SAVED_RUNTIME_COMPLETE=0
  PREVIOUS_PI_NM_SAVED=0
  return 1
}

restore_previous_runtime() {
  if [[ -z "$SAVED_RUNTIME_DIR" || -L "$SAVED_RUNTIME_DIR" || ! -d "$SAVED_RUNTIME_DIR" || "$SAVED_RUNTIME_COMPLETE" != "1" ]]; then
    return 1
  fi
  log "Restoring saved previous runtime artifacts offline from $SAVED_RUNTIME_DIR"
  local py
  py="$(resolve_python)"
  local script_file="$TMP_WORK_DIR/restore-runtime.py"
  cat >"$script_file" <<'PY'
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

app_root = Path(sys.argv[1]).resolve(strict=True)
src_root = Path(sys.argv[2])
is_macos_host = sys.argv[3] == "1"
if src_root.is_symlink() or not src_root.is_dir():
    raise SystemExit(1)
manifest_path = src_root / "manifest.json"
if manifest_path.is_symlink() or not manifest_path.is_file():
    raise SystemExit(1)
manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
if not isinstance(manifest, dict) or not manifest.get("complete"):
    raise SystemExit(1)

def checkout_backend_rel(root: Path) -> str:
    migs = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "--name-only", "HEAD", "--", "hub/backend/migrations/"],
        capture_output=True,
        text=True,
        check=False,
    )
    init_chk = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", "HEAD:hub/backend/src/trading_max/__init__.py"],
        capture_output=True,
        text=True,
        check=False,
    )
    hub_init = root / "hub/backend/src/trading_max/__init__.py"
    if (
        migs.returncode == 0
        and any(p.strip().endswith(".sql") for p in migs.stdout.splitlines())
        and init_chk.returncode == 0
        and hub_init.is_file()
        and not hub_init.is_symlink()
    ):
        return "hub/backend"
    return "backend"

head_commit = subprocess.check_output(
    ["git", "-C", str(app_root), "rev-parse", "HEAD"],
    text=True,
).strip()
backend_rel = checkout_backend_rel(app_root)
manifest_backend_rel = str(manifest.get("backend_rel") or "").strip()
if manifest_backend_rel and manifest_backend_rel != backend_rel:
    raise SystemExit(1)
manifest_prev_commit = str(manifest.get("previous_commit") or "").strip()
if manifest_prev_commit and manifest_prev_commit != head_commit:
    raise SystemExit(1)

pi_nm_rel = f"{backend_rel}/src/trading_max/synthesis/_pi/node_modules"
pi_marker_rel = f"{pi_nm_rel}/@earendil-works/pi-ai/package.json"
legacy_helper = (app_root / pi_nm_rel).parent.joinpath("package.json").is_file()

saved_map = manifest.get("saved")
if not isinstance(saved_map, dict) or not saved_map:
    raise SystemExit(1)
for required_rel in ("apps/web/.next", ".venv") + ((pi_nm_rel,) if legacy_helper else ()):
    if not saved_map.get(required_rel):
        raise SystemExit(1)

for rel, present in saved_map.items():
    if not present:
        continue
    src = src_root / rel
    if not (src.is_dir() or src.is_file()):
        raise SystemExit(1)

saved_bid_file = src_root / "apps/web/.next/BUILD_ID"
if saved_bid_file.is_symlink() or not saved_bid_file.is_file():
    raise SystemExit(1)
saved_bid_val = saved_bid_file.read_text(encoding="utf-8").strip()
if not saved_bid_val:
    raise SystemExit(1)
manifest_web_bid = str(manifest.get("web_build_id") or "").strip()
if manifest_web_bid and manifest_web_bid != saved_bid_val:
    raise SystemExit(1)
if not (src_root / "apps/web/.next/standalone/server.js").is_file():
    raise SystemExit(1)
if legacy_helper and not (src_root / pi_marker_rel).is_file():
    raise SystemExit(1)
if not (src_root / ".venv/bin/python").exists() or not os.access(src_root / ".venv/bin/python", os.X_OK):
    raise SystemExit(1)

def copy_tree(src: Path, dst: Path) -> None:
    if is_macos_host and sys.platform == "darwin":
        res = subprocess.run(["/bin/cp", "-cRp", str(src), str(dst)], capture_output=True, text=True, check=False)
        if res.returncode == 0:
            return
    shutil.copytree(src, dst, symlinks=True)

for rel, present in saved_map.items():
    src = src_root / rel
    dst = app_root / rel
    if not present:
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        elif dst.is_dir():
            shutil.rmtree(dst)
        continue
    if src.is_dir():
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        elif dst.exists():
            shutil.rmtree(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        copy_tree(src, dst)
    elif src.is_file():
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        elif dst.is_dir():
            shutil.rmtree(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst, follow_symlinks=False)
    else:
        raise SystemExit(1)
PY
  local macos_flag="0"
  if is_macos; then
    macos_flag="1"
  fi
  if run_supervised "restore-runtime" "$APP_ROOT" "$py" "$script_file" "$APP_ROOT" "$SAVED_RUNTIME_DIR" "$macos_flag"; then
    rm -f "$script_file"
    local active_backend_rel
    active_backend_rel="$(checkout_backend_rel)"
    local cleanup_rel
    cleanup_rel="$(rollback_target_pi_cleanup_rel "$active_backend_rel")"
    if [[ -n "$cleanup_rel" && "$cleanup_rel" != "$active_backend_rel" ]]; then
      cleanup_stale_other_layout_pi "$active_backend_rel" "$cleanup_rel" || true
    fi
    local head_now saved_bid=""
    head_now="$(git -C "$APP_ROOT" rev-parse HEAD 2>/dev/null || true)"
    if [[ -f "$SAVED_RUNTIME_DIR/apps/web/.next/BUILD_ID" && ! -L "$SAVED_RUNTIME_DIR/apps/web/.next/BUILD_ID" ]]; then
      saved_bid="$(tr -d '[:space:]' <"$SAVED_RUNTIME_DIR/apps/web/.next/BUILD_ID" 2>/dev/null || true)"
    fi
    if [[ -n "$saved_bid" ]] && verify_checkout_runtime_for_commit "$head_now" "$SAVED_RUNTIME_DIR" "saved" "$saved_bid"; then
      return 0
    fi
    return 1
  fi
  rm -f "$script_file"
  return 1
}

wait_for_ports_closed() {
  local wait_secs="${1:-20}"
  local deadline=$(($(date +%s) + wait_secs))
  local py
  py="$(resolve_python)"
  while [[ "$(date +%s)" -le "$deadline" ]]; do
    if "$py" - "$API_HOST" "$API_PORT" "$WEB_PORT" <<'PY'
import ipaddress
import socket
import sys

api_host = sys.argv[1].strip()
api_port = int(sys.argv[2])
web_port = int(sys.argv[3])

targets = [("127.0.0.1", web_port, socket.AF_INET)]
host_clean = api_host.strip("[]")
if host_clean.lower() == "localhost":
    targets.append(("127.0.0.1", api_port, socket.AF_INET))
    targets.append(("::1", api_port, socket.AF_INET6))
else:
    ip = ipaddress.ip_address(host_clean)
    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    targets.append((str(ip), api_port, family))

for addr, port, family in targets:
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        if sock.connect_ex((addr, port)) == 0:
            raise SystemExit(1)
PY
    then
      return 0
    fi
    sleep 0.25
  done
  return 1
}

report_surviving_listeners() {
  local py
  py="$(resolve_python)"
  local api_pids web_pids
  api_pids="$(port_listeners "$API_PORT")"
  web_pids="$(port_listeners "$WEB_PORT")"
  "$py" - "$API_PORT" "$WEB_PORT" "$api_pids" "$web_pids" <<'PY' >&2 || true
import subprocess
import sys
from pathlib import Path

for port, raw in ((sys.argv[1], sys.argv[3]), (sys.argv[2], sys.argv[4])):
    for pid in [p.strip() for p in raw.splitlines() if p.strip()]:
        res = subprocess.run(["ps", "-p", pid, "-o", "comm="], capture_output=True, text=True, check=False)
        comm = Path(res.stdout.strip()).name if res.returncode == 0 and res.stdout.strip() else "unknown"
        print(f"  surviving listener on port {port}: pid {pid} ({comm})", file=sys.stderr)
PY
}

save_existing_plists() {
  if ! is_macos; then
    return 0
  fi
  local agents_dir="$HOME/Library/LaunchAgents"
  if [[ -z "$SAVED_PLISTS_DIR" ]]; then
    SAVED_PLISTS_DIR="$GIT_DIR/upgrade-saved-plists-${TX_ID}"
  fi
  mkdir -p "$SAVED_PLISTS_DIR" || return 1
  chmod 700 "$SAVED_PLISTS_DIR" || return 1
  local name
  for name in api worker web; do
    local plist="$agents_dir/${LABEL_PREFIX}.${name}.plist"
    if [[ -f "$plist" ]]; then
      cp -p "$plist" "$SAVED_PLISTS_DIR/${LABEL_PREFIX}.${name}.plist" || return 1
      chmod 600 "$SAVED_PLISTS_DIR/${LABEL_PREFIX}.${name}.plist" || return 1
    fi
  done
}

restore_saved_plists_subset() {
  local subset="$1"
  if ! is_macos; then
    warn "macOS login-service operations require macOS"
    return 1
  fi
  verify_launch_agents_ownership "service" "$STATE_ROOT" || return 1
  local agents_dir="$HOME/Library/LaunchAgents"
  local uid
  uid="$(id -u)"
  local plists_dir="${SAVED_PLISTS_DIR:-$TMP_WORK_DIR/saved-plists}"
  local name
  for name in $subset; do
    if [[ "$name" == "backup" ]]; then
      continue
    fi
    local saved="$plists_dir/${LABEL_PREFIX}.${name}.plist"
    local dest="$agents_dir/${LABEL_PREFIX}.${name}.plist"
    if [[ ! -f "$saved" ]]; then
      warn "missing saved plist for $name ($saved)"
      return 1
    fi
    if "$LAUNCHCTL" print "gui/${uid}/${LABEL_PREFIX}.${name}" >/dev/null 2>&1; then
      "$LAUNCHCTL" bootout "gui/${uid}/${LABEL_PREFIX}.${name}" >/dev/null 2>&1 || return 1
    fi
    cp -p "$saved" "$dest" || return 1
    chmod 600 "$dest" || return 1
    "$LAUNCHCTL" bootstrap "gui/${uid}" "$dest" || return 1
    "$LAUNCHCTL" kickstart -k "gui/${uid}/${LABEL_PREFIX}.${name}" || return 1
  done
  return 0
}

reconcile_and_restore_loaded_services() {
  if ! is_macos; then
    warn "macOS login-service operations require macOS"
    return 1
  fi
  local uid
  uid="$(id -u)"
  local to_restore=""
  local candidates="${LOADED_SERVICES:-api worker web}"
  local name
  for name in $candidates; do
    if [[ "$name" == "backup" ]]; then
      continue
    fi
    if ! "$LAUNCHCTL" print "gui/${uid}/${LABEL_PREFIX}.${name}" >/dev/null 2>&1; then
      to_restore="${to_restore:+$to_restore }$name"
    fi
  done
  if [[ -z "$to_restore" ]]; then
    return 0
  fi
  warn "Restoring previously running service subset: $to_restore"
  restore_saved_plists_subset "$to_restore" || return 1
}

restore_saved_plists_fallback() {
  restore_saved_plists_subset "api worker web"
}

unload_all_service_plists() {
  if ! is_macos; then
    warn "macOS login-service operations require macOS"
    return 1
  fi
  verify_launch_agents_ownership "service" "$STATE_ROOT" || return 1
  local agents_dir="$HOME/Library/LaunchAgents"
  local uid
  uid="$(id -u)"
  local name
  for name in backup web worker api; do
    local target="gui/${uid}/${LABEL_PREFIX}.${name}"
    if "$LAUNCHCTL" print "$target" >/dev/null 2>&1; then
      "$LAUNCHCTL" bootout "$target" >/dev/null 2>&1 || true
    fi
    rm -f "$agents_dir/${LABEL_PREFIX}.${name}.plist"
  done
}

stop_service_agents() {
  if ! is_macos; then
    warn "macOS login-service operations require macOS"
    return 1
  fi
  verify_launch_agents_ownership "service" "$STATE_ROOT" || return 1
  local uid
  uid="$(id -u)"
  STOPPED_SERVICES=""
  local name
  for name in backup web worker api; do
    local label="${LABEL_PREFIX}.${name}"
    local target="gui/${uid}/${label}"
    local status_out=""
    if status_out="$("$LAUNCHCTL" print "$target" 2>/dev/null)"; then
      local pid=""
      pid="$(printf '%s\n' "$status_out" | sed -n 's/.*pid = \([0-9][0-9]*\).*/\1/p' | head -n 1 || true)"
      local bootout_err=""
      local bootout_rc=0
      bootout_err="$("$LAUNCHCTL" bootout "$target" 2>&1)" || bootout_rc=$?
      if [[ "$bootout_rc" -ne 0 ]]; then
        if "$LAUNCHCTL" print "$target" >/dev/null 2>&1; then
          warn "launchctl bootout failed for $label: $bootout_err"
          return 1
        fi
      fi
      if [[ "$name" != "backup" ]]; then
        STOPPED_SERVICES="${STOPPED_SERVICES:+$STOPPED_SERVICES }$name"
      fi
      if [[ -n "$pid" ]]; then
        local i=0
        while [[ "$i" -lt 60 ]]; do
          if ! pid_alive "$pid"; then
            break
          fi
          sleep 0.5
          i=$((i + 1))
        done
        if pid_alive "$pid"; then
          warn "service $label (pid $pid) did not stop cleanly"
          return 1
        fi
      fi
    fi
  done
  if ! wait_for_ports_closed; then
    warn "API port $API_PORT or Web port $WEB_PORT remained open after stopping login services"
    report_surviving_listeners
    return 1
  fi
  return 0
}

stop_foreground_targets() {
  local targets_json="$1"
  if [[ -z "$targets_json" ]]; then
    return 0
  fi
  local py
  py="$(resolve_python)"
  "$py" - "$targets_json" <<'PY'
import json
import os
import signal
import subprocess
import sys
import time

data = json.loads(sys.argv[1])
parent = data.get("parent")
targets = data.get("targets") or []

def current_lstart(pid: str) -> str:
    res = subprocess.run(
        ["ps", "-p", pid, "-o", "state=,lstart="],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return ""
    toks = res.stdout.strip().split(None, 5)
    if len(toks) < 6 or toks[0].startswith("Z"):
        return ""
    return " ".join(toks[1:6])

def alive(pid: int, expected_lstart: str) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    cur = current_lstart(str(pid))
    if not cur:
        return False
    if expected_lstart and cur != expected_lstart:
        return False
    return True

if parent:
    p_pid = int(parent["pid"])
    p_lstart = parent.get("lstart", "")
    if alive(p_pid, p_lstart):
        try:
            os.kill(p_pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

deadline = time.monotonic() + 20.0
while time.monotonic() < deadline:
    still = [t for t in targets if alive(int(t["pid"]), t.get("lstart", ""))]
    if not still:
        raise SystemExit(0)
    time.sleep(0.25)

for t in targets:
    t_pid = int(t["pid"])
    t_lstart = t.get("lstart", "")
    if not alive(t_pid, t_lstart):
        continue
    if parent and t["pid"] == parent["pid"]:
        continue
    try:
        pgid = int(t.get("pgid") or t_pid)
        if pgid > 1 and pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGTERM)
        else:
            os.kill(t_pid, signal.SIGTERM)
    except ProcessLookupError:
        pass

deadline2 = time.monotonic() + 10.0
while time.monotonic() < deadline2:
    still = [t for t in targets if alive(int(t["pid"]), t.get("lstart", ""))]
    if not still:
        raise SystemExit(0)
    time.sleep(0.25)

still = [t for t in targets if alive(int(t["pid"]), t.get("lstart", ""))]
if still:
    desc = ", ".join(f"pid {t['pid']} ({t.get('comm', 'unknown')}, pgid {t.get('pgid', '?')})" for t in still)
    print(f"processes did not exit on SIGTERM: {desc}", file=sys.stderr)
    raise SystemExit(1)
PY
}

stop_services() {
  STOP_STARTED=1
  if [[ "$MODE" == "service" ]] && is_macos; then
    save_existing_plists || true
  fi
  write_journal "stopping" "" || die 1 "failed to persist stopping journal; aborting before stopping services"
  if [[ "$MODE" == "service" ]]; then
    log "Stopping login services"
    save_existing_plists || die 1 "failed to save existing LaunchAgent definitions"
    write_journal "stopping" "" || die 1 "failed to persist stopping metadata"
    if ! stop_service_agents; then
      warn "Stopping login services failed partway (unloaded subset: ${STOPPED_SERVICES:-none})"
      reconcile_and_restore_loaded_services || warn "Failed to restore unloaded services; manual intervention needed"
      write_journal "stop_failed" "failed to stop all login services" || true
      die 1 "failed to stop login services cleanly; pre-stop online backup kept at $ONLINE_BACKUP_DIR"
    fi
    if [[ -n "$STRAY_WRITERS_TARGETS_JSON" ]]; then
      log "Stopping unowned Trading Max writer processes"
      if ! stop_foreground_targets "$STRAY_WRITERS_TARGETS_JSON"; then
        write_journal "stop_failed" "stray writer processes failed to exit" || true
        die 1 "stray Trading Max writers did not exit cleanly; pre-stop online backup kept at $ONLINE_BACKUP_DIR"
      fi
    fi
  elif [[ "$FOREGROUND_WAS_RUNNING" -eq 1 || -n "$STRAY_WRITERS_TARGETS_JSON" ]]; then
    log "Stopping running foreground / writer processes"
    if ! stop_foreground_targets "$FOREGROUND_TARGETS_JSON"; then
      report_surviving_listeners
      write_journal "stop_failed" "foreground processes failed to exit" || true
      die 1 "foreground processes did not exit cleanly; pre-stop online backup kept at $ONLINE_BACKUP_DIR"
    fi
    if ! wait_for_ports_closed; then
      report_surviving_listeners
      write_journal "stop_failed" "foreground ports remained open" || true
      die 1 "foreground ports ($API_PORT, $WEB_PORT) remained in use; pre-stop online backup kept at $ONLINE_BACKUP_DIR"
    fi
  fi

  if ! verify_no_active_writers; then
    report_surviving_listeners
    write_journal "stop_failed" "writers or ports remained active after stop" || true
    die 1 "active Trading Max writers or ports remain after stop; pre-stop online backup kept at $ONLINE_BACKUP_DIR"
  fi
}

stamp_build_info() {
  local py
  py="$(resolve_python)"
  "$py" - "$APP_ROOT" <<'PY' || return $?
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
import sys

app_root = Path(sys.argv[1])
version_path = app_root / "VERSION"
version = version_path.read_text(encoding="utf-8").strip() if version_path.is_file() else ""
commit = subprocess.run(
    ["git", "-C", str(app_root), "rev-parse", "HEAD"],
    capture_output=True,
    text=True,
    check=True,
).stdout.strip()
build_id_path = app_root / "apps/web/.next/BUILD_ID"
if build_id_path.is_symlink() or not build_id_path.is_file():
    raise SystemExit("missing apps/web/.next/BUILD_ID when stamping .build-info.json")
web_build_id = build_id_path.read_text(encoding="utf-8").strip()
if not web_build_id:
    raise SystemExit("empty apps/web/.next/BUILD_ID when stamping .build-info.json")
payload = {
    "version": version or None,
    "git_commit": commit or None,
    "web_build_id": web_build_id,
    "build_time": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
}
(app_root / ".build-info.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
PY
}

build_current_checkout() {
  local cleanup_backend_rel="${1:-}"
  local is_target_build="${2:-0}"
  log "Rebuilding Python and web artifacts"
  rm -rf "$APP_ROOT/apps/web/.next" || return $?
  NEXT_TELEMETRY_DISABLED=1 run_supervised "uv-sync" "$APP_ROOT" uv sync --all-packages --frozen || return $?
  local backend_rel
  backend_rel="$(checkout_backend_rel)"
  local helper_rel="${backend_rel}/src/trading_max/synthesis/_pi"
  if git -C "$APP_ROOT" cat-file -e "HEAD:$helper_rel/package.json" 2>/dev/null; then
    if [[ "$is_target_build" == "1" && -n "$TARGET_BACKEND_REL" && "$TARGET_BACKEND_REL" != "$PREVIOUS_BACKEND_REL" ]]; then
      if [[ "$TARGET_PI_NM_PREEXISTED" == "0" ]]; then
        TARGET_PI_NM_CREATED=1
        write_journal "building" "" || return $?
      else
        stash_preexisting_target_pi_nm || return $?
      fi
    fi
    NEXT_TELEMETRY_DISABLED=1 run_supervised "oauth-install" "$APP_ROOT" npm run oauth:install || return $?
    [[ -f "$APP_ROOT/$helper_rel/node_modules/@earendil-works/pi-ai/package.json" ]] || return 1
  fi
  NEXT_TELEMETRY_DISABLED=1 run_supervised "web-ci" "$APP_ROOT" npm --prefix apps/web ci --ignore-scripts --no-audit --no-fund || return $?
  NEXT_TELEMETRY_DISABLED=1 run_supervised "web-build" "$APP_ROOT" npm --prefix apps/web run build || return $?
  if [[ ! -f "$APP_ROOT/apps/web/.next/BUILD_ID" || ! -f "$APP_ROOT/apps/web/.next/standalone/server.js" ]]; then
    return 1
  fi
  if [[ -n "$cleanup_backend_rel" && "$cleanup_backend_rel" != "$backend_rel" ]]; then
    cleanup_stale_other_layout_pi "$backend_rel" "$cleanup_backend_rel" || true
  fi
  stamp_build_info || return $?
}

run_setup_migrations() {
  log "Applying database migrations and preserving bootstrap configuration"
  verify_no_active_writers || return 1
  SETUP_ENTERED=1
  write_journal "migrating" "" || {
    SETUP_ENTERED=0
    return 1
  }
  run_supervised "setup" "$APP_ROOT" uv run --package trading-max-backend trading-max setup --state-root "$STATE_ROOT" || return $?
  SETUP_SUCCEEDED=1
  write_journal "migrating" "" || return $?
}

start_services() {
  local py
  py="$(resolve_python)"
  VERIFY_MIN_STARTED_EPOCH="$("$py" -c 'import time; print(f"{time.time() - 0.5:.6f}")')"
  if [[ "$MODE" == "service" ]]; then
    if ! is_macos; then
      warn "macOS login-service mode requires macOS"
      return 1
    fi
    verify_launch_agents_ownership "service" "$STATE_ROOT" || return 1
    log "Starting login services"
    TRADING_MAX_UPGRADE_TX_TOKEN="$TX_TOKEN" run_supervised "install-services" "$APP_ROOT" \
      uv run python "$APP_ROOT/deploy/local/install-macos-service.py" install \
      --app-root "$APP_ROOT" \
      --state-root "$STATE_ROOT" || return $?
    return 0
  fi

  log "Starting foreground services for verification"
  mkdir -p "$STATE_ROOT/logs" || return $?
  local started_json
  started_json="$("$py" - "$APP_ROOT" "$STATE_ROOT" "$WEB_PORT" "$TX_TOKEN" <<'PY'
import json
import os
import subprocess
import sys
import time
from pathlib import Path

app_root = Path(sys.argv[1])
state_root = Path(sys.argv[2])
web_port = sys.argv[3]
tx_token = sys.argv[4]
log_path = state_root / "logs" / "start-foreground.log"
env = {
    **os.environ,
    "TRADING_MAX_STATE_ROOT": str(state_root),
    "TRADING_MAX_WEB_PORT": web_port,
    "TRADING_MAX_UPGRADE_TX_TOKEN": tx_token,
}
with log_path.open("ab") as log_file:
    proc = subprocess.Popen(
        ["/bin/bash", str(app_root / "deploy" / "local" / "start.sh")],
        cwd=str(app_root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        close_fds=True,
    )

time.sleep(0.1)
if proc.poll() is not None:
    raise SystemExit(f"foreground launcher exited immediately with status {proc.returncode}")

res = subprocess.run(
    ["ps", "-p", str(proc.pid), "-o", "pgid=,lstart=,comm="],
    capture_output=True,
    text=True,
    check=False,
)
pgid = str(proc.pid)
lstart = ""
comm = "bash"
if res.returncode == 0 and res.stdout.strip():
    toks = res.stdout.strip().split(None, 6)
    if len(toks) >= 7:
        pgid = toks[0]
        lstart = " ".join(toks[1:6])
        comm = Path(toks[6]).name

parent = {"pid": str(proc.pid), "pgid": pgid, "lstart": lstart, "comm": comm}
print(json.dumps({"parent": parent, "targets": [parent]}))
PY
)" || return $?
  STARTED_FG_TARGETS_JSON="$started_json"
  STARTED_FG_PID="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["parent"]["pid"])' "$started_json")"
  [[ "$STARTED_FG_PID" =~ ^[0-9]+$ ]] || return 1
}

stop_started_foreground() {
  if [[ -z "$STARTED_FG_PID" ]]; then
    return 0
  fi
  local py
  py="$(resolve_python)"
  local full_targets
  full_targets="$("$py" - "$STARTED_FG_PID" "$STARTED_FG_TARGETS_JSON" <<'PY'
import json
import subprocess
import sys
from pathlib import Path

fg_pid = sys.argv[1]
base = json.loads(sys.argv[2]) if sys.argv[2] else {"parent": None, "targets": []}

res = subprocess.run(
    ["ps", "-axo", "pid=,ppid=,pgid=,state=,lstart=,comm="],
    capture_output=True,
    text=True,
    check=False,
)
procs = []
if res.returncode == 0:
    for raw in res.stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        pid, ppid, pgid, state, rest = parts
        if state.startswith("Z"):
            continue
        toks = rest.split(None, 5)
        if len(toks) < 6:
            continue
        procs.append({
            "pid": pid,
            "ppid": ppid,
            "pgid": pgid,
            "lstart": " ".join(toks[:5]),
            "comm": Path(toks[5]).name,
        })

by_parent = {}
by_pid = {}
for p in procs:
    by_parent.setdefault(p["ppid"], []).append(p)
    by_pid[p["pid"]] = p

targets = list(base.get("targets") or [])
seen = {t["pid"] for t in targets}
if fg_pid in by_pid and fg_pid not in seen:
    targets.append(by_pid[fg_pid])
    seen.add(fg_pid)
queue = [fg_pid]
while queue:
    cur = queue.pop(0)
    for child in by_parent.get(cur, []):
        if child["pid"] not in seen:
            seen.add(child["pid"])
            targets.append(child)
            queue.append(child["pid"])

print(json.dumps({"parent": base.get("parent"), "targets": targets}))
PY
)" || full_targets="$STARTED_FG_TARGETS_JSON"

  if ! stop_foreground_targets "$full_targets"; then
    return 1
  fi
  STARTED_FG_PID=""
  STARTED_FG_TARGETS_JSON=""
  return 0
}

verify_web_overview() {
  "$TRADING_MAX_NODE_BINARY" --input-type=module - "$WEB_PORT" <<'JS'
import { once } from "node:events";
import { readFileSync } from "node:fs";
import { get } from "node:http";
import { brotliDecompressSync, gunzipSync } from "node:zlib";

const route = "/api/backend/dashboard/lens/overview?detail=summary";
const maxOutputLength = 32 * 1024 * 1024;
try {
  const proof = readFileSync(3, "utf8").trim();
  const headers = { "Accept-Encoding": "br, gzip", "X-Trading-Max-Lens": "2" };
  if (proof) headers.Cookie = `tm-device-${process.argv[2]}=${proof}`;
  const request = get({
    hostname: "127.0.0.1", port: process.argv[2], path: route,
    headers, signal: AbortSignal.timeout(15_000),
  });
  const [response] = await once(request, "response");
  if (response.statusCode !== 200) throw new Error();
  const chunks = [];
  let size = 0;
  for await (const chunk of response) {
    size += chunk.length;
    if (size > maxOutputLength) throw new Error();
    chunks.push(chunk);
  }
  let body = Buffer.concat(chunks);
  const coding = (response.headers["content-encoding"] || "identity").trim().toLowerCase();
  if (coding === "gzip") body = gunzipSync(body, { maxOutputLength });
  else if (coding === "br") body = brotliDecompressSync(body, { maxOutputLength });
  else if (coding !== "identity") throw new Error();

  const data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(body));
  if (data?.view !== "overview" ||
      !["runId", "generatedAt"].every(key => typeof data[key] === "string" && data[key].trim()) ||
      !["brokerAsOf", "researchAsOf"].every(key => typeof data[key] === "string") ||
      !["totalValueGbp", "totalCashGbp", "totalInvestedGbp", "totalUnrealizedPnlGbp"].every(key => Number.isFinite(data[key])) ||
      !["accounts", "holdings"].every(key => data[key] === undefined || Array.isArray(data[key]))) {
    throw new Error();
  }
} catch {
  console.error(`Web proxy did not return a readable overview at ${route}`);
  process.exit(1);
}
JS
}

verify_services() {
  local wait_seconds="${1:-${TRADING_MAX_UPGRADE_WAIT_SECONDS:-60}}"
  local require_fresh="${2:-1}"
  local expected_version="${3:-}"
  local expected_commit="${4:-}"
  local py
  py="$(resolve_python)"
  local probe_file="$APP_ROOT/hub/backend/src/trading_max/infrastructure/read_probe.py"
  local proof=""
  if [[ -f "$probe_file" ]]; then
    proof="$("$py" - "$probe_file" "$STATE_ROOT" <<'PY'
import runpy, sys
from pathlib import Path
print(runpy.run_path(sys.argv[1])["deployment_probe"](Path(sys.argv[2])))
PY
)" || return 1
  fi
  log "Waiting for /ready and worker health (timeout ${wait_seconds}s)"
  local macos_flag="0"
  if is_macos; then
    macos_flag="1"
  fi
  "$py" - "$APP_ROOT" "$API_HOST" "$API_PORT" "$WEB_PORT" "$wait_seconds" "$MODE" \
    "$LAUNCHCTL" "$LABEL_PREFIX" "${STARTED_FG_PID:-}" "$require_fresh" "${VERIFY_MIN_STARTED_EPOCH:-}" \
    "$expected_version" "$expected_commit" "$macos_flag" 3<<<"$proof" <<'PY' || return $?
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

app_root = Path(sys.argv[1])
api_host = sys.argv[2]
api_port = sys.argv[3]
web_port = sys.argv[4]
timeout = max(1.0, float(sys.argv[5]))
mode = sys.argv[6]
launchctl = sys.argv[7]
prefix = sys.argv[8]
fg_pid = int(sys.argv[9]) if sys.argv[9] else None
require_fresh = sys.argv[10] == "1"
min_started_epoch = float(sys.argv[11]) if sys.argv[11] else None
expected_version = sys.argv[12].strip()
expected_commit = sys.argv[13].strip()
is_macos_host = sys.argv[14] == "1"

build_info_path = app_root / ".build-info.json"
stamped_info = {}
if build_info_path.is_file() and not build_info_path.is_symlink():
    try:
        stamped_info = json.loads(build_info_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stamped_info = {}

if not expected_version:
    expected_version = str(
        stamped_info.get("version")
        or ((app_root / "VERSION").read_text(encoding="utf-8").strip() if (app_root / "VERSION").is_file() else "")
    ).strip()
stamped_commit = str(stamped_info.get("git_commit") or "").strip()
require_commit = bool(stamped_commit)
if expected_commit and stamped_commit and stamped_commit != expected_commit:
    raise RuntimeError(f".build-info.json commit {stamped_commit} != expected {expected_commit}")
if not expected_commit:
    expected_commit = stamped_commit

build_id_path = app_root / "apps/web/.next/BUILD_ID"
expected_build_id = build_id_path.read_text(encoding="utf-8").strip() if build_id_path.is_file() else ""
stamped_web_build_id = str(stamped_info.get("web_build_id") or "").strip()
if stamped_web_build_id and expected_build_id and stamped_web_build_id != expected_build_id:
    raise RuntimeError(f".build-info.json web_build_id {stamped_web_build_id} != BUILD_ID {expected_build_id}")

api_url_host = f"[{api_host}]" if ":" in api_host and not api_host.startswith("[") else api_host
ready_url = f"http://{api_url_host}:{api_port}/ready"
health_url = f"http://{api_url_host}:{api_port}/health"
snapshot_url = f"http://{api_url_host}:{api_port}/v1/snapshots/latest"
snapshot_request = urllib.request.Request(snapshot_url)
with os.fdopen(3) as stream:
    proof = stream.read().strip()
if proof:
    snapshot_request.add_unredirected_header("Authorization", "Bearer " + proof)
local_http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
web_url = f"http://127.0.0.1:{web_port}/"

deadline = time.monotonic() + timeout
last_reason = "services did not start"

def pid_alive_and_tree() -> tuple[dict[int, list[int]], set[int]]:
    res = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,state="],
        capture_output=True,
        text=True,
        check=False,
    )
    by_parent: dict[int, list[int]] = {}
    alive: set[int] = set()
    if res.returncode == 0:
        for raw in res.stdout.splitlines():
            parts = raw.split()
            if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit() and not parts[2].startswith("Z"):
                p, pp = int(parts[0]), int(parts[1])
                alive.add(p)
                by_parent.setdefault(pp, []).append(p)
    return by_parent, alive

def collect_tree(root: int, by_parent: dict[int, list[int]], alive: set[int]) -> set[int]:
    if root not in alive:
        return set()
    res = {root}
    queue = [root]
    while queue:
        cur = queue.pop(0)
        for child in by_parent.get(cur, []):
            if child not in res and child in alive:
                res.add(child)
                queue.append(child)
    return res

def parse_iso_epoch(val: object) -> float | None:
    if not isinstance(val, str) or not val.strip():
        return None
    s = val.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()

def check_processes() -> set[int]:
    by_parent, alive = pid_alive_and_tree()
    if mode == "foreground":
        if fg_pid is not None:
            try:
                waited_pid, _status = os.waitpid(fg_pid, os.WNOHANG)
                if waited_pid == fg_pid:
                    raise RuntimeError("foreground launcher exited unexpectedly")
            except ChildProcessError:
                pass
            if fg_pid not in alive:
                raise RuntimeError("foreground launcher exited unexpectedly")
            return collect_tree(fg_pid, by_parent, alive)
        return set()

    if not is_macos_host:
        raise RuntimeError("macOS login-service mode requires macOS")
    uid = os.getuid()
    worker_pids: set[int] = set()
    for name in ("api", "worker", "web"):
        target = f"gui/{uid}/{prefix}.{name}"
        try:
            proc = subprocess.run([launchctl, "print", target], capture_output=True, text=True, check=False)
        except OSError as exc:
            raise RuntimeError(f"failed to run launchctl ({launchctl}): {exc}") from exc
        if proc.returncode != 0:
            raise RuntimeError(f"launchd service is not loaded: {prefix}.{name}")
        m = re.search(r"\bpid = (\d+)", proc.stdout)
        if not m:
            raise ValueError(f"launchd service {prefix}.{name} is loaded but has no running pid")
        svc_pid = int(m.group(1))
        if svc_pid not in alive:
            raise ValueError(f"launchd service {prefix}.{name} pid {svc_pid} is not alive")
        if name == "worker":
            worker_pids = collect_tree(svc_pid, by_parent, alive)
    return worker_pids

while time.monotonic() < deadline:
    try:
        worker_pids = check_processes()
        with urllib.request.urlopen(ready_url, timeout=3) as response:
            if response.status != 200:
                last_reason = f"/ready returned HTTP {response.status}"
                time.sleep(0.5)
                continue
            payload = json.load(response)
        if not isinstance(payload, dict):
            last_reason = "/ready returned non-object JSON"
            time.sleep(0.5)
            continue
        if payload.get("status") != "ready":
            last_reason = f"/ready status is {payload.get('status')!r} (bootstrapError={payload.get('bootstrapError')!r})"
            time.sleep(0.5)
            continue
        if payload.get("bootstrapError") is not None:
            last_reason = f"bootstrapError is {payload.get('bootstrapError')!r}"
            time.sleep(0.5)
            continue
        worker = payload.get("worker")
        if not isinstance(worker, dict) or worker.get("healthy") is not True:
            last_reason = f"worker is not healthy: {worker!r}"
            time.sleep(0.5)
            continue
        hb_pid = worker.get("pid")
        if not isinstance(hb_pid, int) or hb_pid <= 0:
            last_reason = f"worker heartbeat missing live pid: {worker!r}"
            time.sleep(0.5)
            continue
        if worker_pids and hb_pid not in worker_pids:
            last_reason = f"worker heartbeat pid {hb_pid} does not match running worker process tree {sorted(worker_pids)}"
            time.sleep(0.5)
            continue
        if require_fresh and min_started_epoch is not None:
            started_ep = parse_iso_epoch(worker.get("started_at"))
            if started_ep is None or started_ep < min_started_epoch:
                last_reason = (
                    f"worker heartbeat started_at ({worker.get('started_at')!r}) predates this startup "
                    "(rejecting stale previous worker heartbeat)"
                )
                time.sleep(0.5)
                continue

        with urllib.request.urlopen(health_url, timeout=3) as health_resp:
            if health_resp.status != 200:
                last_reason = f"/health returned HTTP {health_resp.status}"
                time.sleep(0.5)
                continue
            health = json.load(health_resp)
        if not isinstance(health, dict):
            last_reason = "/health returned non-object JSON"
            time.sleep(0.5)
            continue
        api_info = health.get("api") or {}
        api_commit = api_info.get("gitCommit") or api_info.get("git_commit")
        if expected_version and api_info.get("version") != expected_version:
            last_reason = f"API version {api_info.get('version')!r} != expected {expected_version!r}"
            time.sleep(0.5)
            continue
        if require_commit and expected_commit and api_commit != expected_commit:
            last_reason = f"API commit {api_commit!r} != expected {expected_commit!r}"
            time.sleep(0.5)
            continue
        w_info = health.get("worker") or {}
        if w_info:
            w_commit = w_info.get("git_commit") or w_info.get("gitCommit")
            if w_info.get("pid") != hb_pid:
                last_reason = f"/health worker pid {w_info.get('pid')!r} != /ready worker pid {hb_pid!r}"
                time.sleep(0.5)
                continue
            if expected_version and w_info.get("version") and w_info.get("version") != expected_version:
                last_reason = f"worker version {w_info.get('version')!r} != expected {expected_version!r}"
                time.sleep(0.5)
                continue
            if require_commit and expected_commit and w_commit and w_commit != expected_commit:
                last_reason = f"worker commit {w_commit!r} != expected {expected_commit!r}"
                time.sleep(0.5)
                continue

        if payload.get("latestRunId"):
            with local_http.open(snapshot_request, timeout=3) as snap_resp:
                if snap_resp.status != 200:
                    last_reason = f"/v1/snapshots/latest returned HTTP {snap_resp.status}"
                    time.sleep(0.5)
                    continue
        with urllib.request.urlopen(web_url, timeout=3) as web_resp:
            if web_resp.status != 200:
                last_reason = f"web root returned HTTP {web_resp.status}"
                time.sleep(0.5)
                continue
            web_body = web_resp.read(4096).decode("utf-8", errors="replace").strip()

        web_info = health.get("web")
        if isinstance(web_info, dict) and expected_build_id:
            web_bid = web_info.get("buildId") or web_info.get("build_id")
            if web_bid and web_bid != expected_build_id:
                last_reason = f"web build_id {web_bid!r} != expected {expected_build_id!r}"
                time.sleep(0.5)
                continue
        elif expected_build_id and web_body and not web_body.lstrip().startswith("<"):
            if web_body != expected_build_id:
                last_reason = f"web root build marker {web_body!r} != expected {expected_build_id!r}"
                time.sleep(0.5)
                continue

        print("verified ready and healthy worker")
        raise SystemExit(0)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc
    except (OSError, urllib.error.URLError, ValueError) as exc:
        last_reason = str(exc)
    time.sleep(0.5)

print(f"readiness verification timed out after {timeout:.0f}s: {last_reason}", file=sys.stderr)
raise SystemExit(1)
PY
  if [[ "${5:-}" == "candidate" ]]; then
    verify_web_overview 3<<<"$proof"
  fi
}

check_backward_compatible_state() {
  if [[ "$CUTOVER_STARTED" -eq 0 && "$SETUP_ENTERED" -eq 0 && "$CANDIDATE_WRITERS_STARTED" -eq 0 && "$JOURNAL_DIVERGED" -eq 0 ]]; then
    if [[ -z "$QUIESCENT_FINGERPRINT_FILE" || ! -f "$QUIESCENT_FINGERPRINT_FILE" ]]; then
      return 0
    fi
  fi
  if [[ "$SETUP_ENTERED" -eq 1 && "$SETUP_SUCCEEDED" -eq 0 ]]; then
    warn "trading-max setup did not finish cleanly; database/state cannot be assumed backward-compatible"
    return 1
  fi
  if [[ -z "$QUIESCENT_FINGERPRINT_FILE" || ! -f "$QUIESCENT_FINGERPRINT_FILE" ]]; then
    warn "missing pre-migration quiescent fingerprint; cannot prove backward compatibility"
    return 1
  fi
  local py
  py="$(resolve_python)"
  if [[ "$SETUP_ENTERED" -eq 0 && "$SAVED_RUNTIME_COMPLETE" -eq 1 &&
        "$SAVED_RUNTIME_DIR" == "$GIT_DIR/upgrade-runtime-$TX_ID" &&
        ! -L "$SAVED_RUNTIME_DIR" && -x "$SAVED_RUNTIME_DIR/.venv/bin/python" ]]; then
    py="$SAVED_RUNTIME_DIR/.venv/bin/python"
  fi
  if ! "$py" - "$APP_ROOT" "$PREVIOUS_COMMIT" "$STATE_ROOT" "$QUIESCENT_FINGERPRINT_FILE" "$CANDIDATE_WRITERS_STARTED" "$TMP_WORK_DIR" "$QUIESCENT_FINGERPRINT_SHA256" <<'PY'
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

fp_lib_dir = sys.argv[6]
if fp_lib_dir not in sys.path:
    sys.path.insert(0, fp_lib_dir)
import tm_fp_lib

app_root = Path(sys.argv[1])
prev_commit = sys.argv[2]
state_root = Path(sys.argv[3])
fp_file = Path(sys.argv[4])
candidate_writers_started = sys.argv[5] == "1"
expected_fp_sha = sys.argv[7].strip()

if expected_fp_sha and tm_fp_lib.sha256_file(fp_file) != expected_fp_sha:
    raise SystemExit("quiescent fingerprint file sha256 mismatch")

baseline = json.loads(fp_file.read_text(encoding="utf-8"))
prev_supported_migrations = tm_fp_lib.commit_migrations(app_root, prev_commit)

is_ephemeral = tm_fp_lib.is_ephemeral_for_fingerprint
is_sqlite_db = tm_fp_lib.is_sqlite_db
hash_sqlite_tables = tm_fp_lib.hash_sqlite_tables
sha256_file = tm_fp_lib.sha256_file

def inspect_sqlite_readonly(db_path: Path) -> dict:
    wal_path = db_path.with_name(db_path.name + "-wal")
    shm_path = db_path.with_name(db_path.name + "-shm")
    journal_path = db_path.with_name(db_path.name + "-journal")
    if journal_path.is_file() and journal_path.stat().st_size > 0:
        raise SystemExit(f"active rollback journal on {db_path}")

    def extract(conn: sqlite3.Connection) -> dict:
        integrity = conn.execute("PRAGMA integrity_check").fetchall()
        if integrity != [("ok",)]:
            raise SystemExit(f"SQLite integrity check failed for {db_path}: {integrity}")
        ddl = [
            list(r)
            for r in conn.execute(
                "SELECT type, name, tbl_name, coalesce(sql, '') FROM sqlite_master ORDER BY type, name"
            ).fetchall()
        ]
        user_ver = conn.execute("PRAGMA user_version").fetchone()[0]
        migrations = []
        has_mig = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        if has_mig:
            migrations = [
                r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
            ]
        tables = hash_sqlite_tables(conn)
        hb_rows = []
        if db_path.name == "trading_max.db" and "worker_heartbeats" in tables:
            hb_rows = [
                list(r)
                for r in conn.execute(
                    "SELECT worker_version, status, current_job_id FROM worker_heartbeats"
                ).fetchall()
            ]
        return {
            "ddl": ddl,
            "user_version": user_ver,
            "migrations": migrations,
            "tables": tables,
            "hb_rows": hb_rows,
        }

    if wal_path.is_file() and wal_path.stat().st_size > 0:
        with tempfile.TemporaryDirectory(prefix="tm-compat-chk-") as tmp:
            tmp_dir = Path(tmp)
            for src in (db_path, wal_path, shm_path):
                if src.is_file():
                    shutil.copy2(src, tmp_dir / src.name)
            with closing(sqlite3.connect(f"{(tmp_dir / db_path.name).as_uri()}?mode=ro", uri=True)) as conn:
                return extract(conn)
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        return extract(conn)

def raise_err(exc: OSError) -> None:
    raise exc

current_dbs = {}
current_files = {}
sqlite_sidecars: set[Path] = set()
sqlite_paths: set[Path] = set()

for r_str, d_names, f_names in os.walk(state_root, followlinks=False, onerror=raise_err):
    rp = Path(r_str)
    for dn in d_names:
        if (rp / dn).is_symlink():
            raise SystemExit(f"symlinked directory found in state root: {rp / dn}")
    for fn in f_names:
        p = rp / fn
        if p.is_symlink():
            raise SystemExit(f"symlink found in state root: {p}")
        if is_sqlite_db(p):
            sqlite_paths.add(p)
            for suf in ("-wal", "-shm", "-journal"):
                sqlite_sidecars.add(p.with_name(p.name + suf))

for p in sorted(sqlite_paths):
    rel_db = str(p.relative_to(state_root))
    current_dbs[rel_db] = inspect_sqlite_readonly(p)

for r_str, _, f_names in os.walk(state_root, followlinks=False, onerror=raise_err):
    rp = Path(r_str)
    for fn in f_names:
        p = rp / fn
        if p in sqlite_paths or p in sqlite_sidecars:
            continue
        rel_p = p.relative_to(state_root)
        if is_ephemeral(rel_p) or not p.is_file():
            continue
        current_files[str(rel_p)] = sha256_file(p)

base_dbs = baseline.get("dbs") or {}
for rel_db, base_info in base_dbs.items():
    if rel_db not in current_dbs:
        raise SystemExit(f"baseline SQLite database disappeared or became corrupted: {rel_db}")
    cur_info = current_dbs[rel_db]
    if cur_info["ddl"] != base_info["ddl"] or cur_info["user_version"] != base_info["user_version"]:
        raise SystemExit(f"database schema changed during failed upgrade: {rel_db}")
    if cur_info["migrations"] != base_info["migrations"]:
        raise SystemExit(f"schema_migrations changed during failed upgrade: {rel_db}")
    base_tables = base_info.get("tables") or {}
    cur_tables = cur_info.get("tables") or {}
    if set(cur_tables.keys()) != set(base_tables.keys()):
        raise SystemExit(f"database tables changed during failed upgrade: {rel_db}")
    for tbl, cur_hash in cur_tables.items():
        if cur_hash != base_tables[tbl]:
            if rel_db == "diagnostics.db" and candidate_writers_started and tbl in {
                "diagnostics_meta", "service_starts", "diagnostic_issues",
            }:
                continue
            if rel_db == "trading_max.db" and tbl == "device_sessions" and candidate_writers_started:
                continue
            if rel_db == "trading_max.db" and tbl == "worker_heartbeats" and candidate_writers_started:
                for w_ver, w_status, w_job in cur_info.get("hb_rows", []):
                    if w_ver not in {"1", "2", "durable-worker-v1", "durable-worker-lanes-v1"}:
                        raise SystemExit(f"incompatible worker_version in worker_heartbeats: {w_ver!r}")
                    if w_status not in {"starting", "idle", "running", "stopping", "stopped"}:
                        raise SystemExit(f"unexpected worker status in worker_heartbeats: {w_status!r}")
                    if w_job is not None:
                        raise SystemExit(f"worker claimed job {w_job!r} during failed upgrade")
                continue
            raise SystemExit(f"persistent data changed in {rel_db} table {tbl}")

for rel_db in current_dbs:
    if rel_db not in base_dbs:
        raise SystemExit(f"new database created during failed upgrade: {rel_db}")

main_db = current_dbs.get("trading_max.db")
if main_db is None:
    raise SystemExit("trading_max.db missing after cutover")
unknown_migrations = sorted(set(main_db["migrations"]) - prev_supported_migrations)
if unknown_migrations:
    raise SystemExit(
        f"new database migrations applied ({', '.join(unknown_migrations)}) not supported by {prev_commit}"
    )

env_path = state_root / "secrets/trading_max.env"
cur_env_sha = sha256_file(env_path) if env_path.is_file() else None
if cur_env_sha != baseline.get("env_sha256"):
    prior = re.sub(
        rb"(?m)^([ \t]*)TRADING_MAX_STATE_ROOT(?=[ \t]*=)",
        rb"\1TRADING_MAX_DATA_ROOT",
        env_path.read_bytes(),
        count=1,
    )
    if hashlib.sha256(prior).hexdigest() != baseline.get("env_sha256"):
        raise SystemExit("secrets/trading_max.env changed during failed upgrade")
    current_files["secrets/trading_max.env"] = baseline["env_sha256"]

base_files = baseline.get("files") or {}
for rel_file, expected_sha in base_files.items():
    if rel_file not in current_files:
        raise SystemExit(f"protected state file missing after failed upgrade: {rel_file}")
    if current_files[rel_file] != expected_sha:
        raise SystemExit(f"protected state file modified or corrupted: {rel_file}")

for rel_file in current_files:
    if rel_file not in base_files:
        if tm_fp_lib.is_interrupted_journal_tmp(state_root, Path(rel_file)):
            continue
        raise SystemExit(f"unexpected persistent file added during failed upgrade: {rel_file}")

latest_path = state_root / "latest.json"
cur_latest_sha = sha256_file(latest_path) if latest_path.is_file() else None
if cur_latest_sha != baseline.get("latest_sha256"):
    raise SystemExit("latest.json snapshot pointer changed during failed upgrade")

if latest_path.is_file():
    env_vals: dict[str, str] = {}
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, raw = s.split("=", 1)
            toks = shlex.split(raw, comments=False, posix=True)
            env_vals[k.strip()] = toks[0] if toks else ""
    tm_fp_lib.verify_snapshot_readonly(state_root, app_root, env_vals)
PY
  then
    return 1
  fi
  return 0
}

print_separated_recovery_guidance() {
  local service_status="$1"
  warn "Recovery guidance:"
  warn "  [Code]         previous: $PREVIOUS_LABEL ($PREVIOUS_COMMIT), current HEAD: $(git -C "$APP_ROOT" rev-parse HEAD 2>/dev/null || printf 'unknown')"
  warn "                 checkout path: $APP_ROOT"
  if [[ -n "$SAVED_RUNTIME_DIR" && -d "$SAVED_RUNTIME_DIR" ]]; then
    warn "  [Dependencies] saved previous runtime retained at: $SAVED_RUNTIME_DIR"
  else
    warn "  [Dependencies] rebuild with: uv sync --all-packages --frozen && npm run --if-present oauth:install && npm --prefix apps/web ci --ignore-scripts --no-audit --no-fund && npm --prefix apps/web run build"
  fi
  if target_pi_nm_stash_pending && [[ -n "$TARGET_PI_NM_STASH_DIR" && -d "$TARGET_PI_NM_STASH_DIR" ]]; then
    warn "                 saved preexisting target helper retained at: $TARGET_PI_NM_STASH_DIR"
  fi
  warn "  [Data]         state root: $STATE_ROOT"
  if [[ -n "$BACKUP_DIR" ]]; then
    warn "                 verified post-stop backup: $BACKUP_DIR"
  fi
  if [[ -n "$ONLINE_BACKUP_DIR" ]]; then
    warn "                 pre-stop online backup:    $ONLINE_BACKUP_DIR"
  fi
  warn "  [Services]     $service_status"
}

restore_previous_git_and_runtime() {
  PREVIOUS_RUNTIME_VERIFIED=0
  PREVIOUS_RUNTIME_SOURCE=""
  PREVIOUS_VERIFIED_COMMIT=""
  PREVIOUS_VERIFIED_WEB_BUILD_ID=""
  local py
  py="$(resolve_python)"
  rm -rf "$APP_ROOT/apps/web/.next" || return 1
  local target_ref="$PREVIOUS_COMMIT"
  local use_branch=0
  if [[ -n "$PREVIOUS_BRANCH" ]]; then
    local br_commit=""
    br_commit="$(git -C "$APP_ROOT" rev-parse --verify --quiet "refs/heads/${PREVIOUS_BRANCH}^{commit}" || true)"
    if [[ -n "$br_commit" && "$br_commit" == "$PREVIOUS_COMMIT" ]]; then
      use_branch=1
    else
      warn "Branch $PREVIOUS_BRANCH moved ($br_commit != $PREVIOUS_COMMIT); detaching to exact commit $PREVIOUS_COMMIT"
    fi
  fi

  if [[ "$use_branch" -eq 1 ]]; then
    run_supervised "restore-git" "$APP_ROOT" git -C "$APP_ROOT" checkout "$PREVIOUS_BRANCH" || return 1
  elif [[ -n "$PREVIOUS_TAG" && "$(git -C "$APP_ROOT" rev-parse --verify --quiet "refs/tags/${PREVIOUS_TAG}^{commit}" || true)" == "$PREVIOUS_COMMIT" ]]; then
    run_supervised "restore-git" "$APP_ROOT" git -C "$APP_ROOT" checkout --detach "refs/tags/${PREVIOUS_TAG}" || return 1
  else
    run_supervised "restore-git" "$APP_ROOT" git -C "$APP_ROOT" checkout --detach "$PREVIOUS_COMMIT" || return 1
  fi

  local cur_head=""
  cur_head="$(git -C "$APP_ROOT" rev-parse HEAD 2>/dev/null || true)"
  if [[ "$cur_head" != "$PREVIOUS_COMMIT" ]]; then
    warn "Checkout HEAD ($cur_head) does not match PREVIOUS_COMMIT ($PREVIOUS_COMMIT)"
    return 1
  fi

  restore_stashed_target_pi_nm || return 1

  local active_backend_rel cleanup_rel
  active_backend_rel="$(checkout_backend_rel)"
  cleanup_rel="$(rollback_target_pi_cleanup_rel "$active_backend_rel")"
  if restore_previous_runtime; then
    local saved_bid=""
    if [[ -f "$SAVED_RUNTIME_DIR/apps/web/.next/BUILD_ID" && ! -L "$SAVED_RUNTIME_DIR/apps/web/.next/BUILD_ID" ]]; then
      saved_bid="$(tr -d '[:space:]' <"$SAVED_RUNTIME_DIR/apps/web/.next/BUILD_ID" 2>/dev/null || true)"
    fi
    if [[ -n "$saved_bid" ]] && verify_checkout_runtime_for_commit "$PREVIOUS_COMMIT" "$SAVED_RUNTIME_DIR" "saved" "$saved_bid"; then
      PREVIOUS_RUNTIME_SOURCE="saved"
      PREVIOUS_VERIFIED_COMMIT="$PREVIOUS_COMMIT"
      PREVIOUS_VERIFIED_WEB_BUILD_ID="$saved_bid"
      PREVIOUS_RUNTIME_VERIFIED=1
      return 0
    fi
    return 1
  fi
  build_current_checkout "$cleanup_rel" "0" || return 1
  local rebuilt_bid=""
  rebuilt_bid="$("$py" - "$APP_ROOT/.build-info.json" <<'PY' 2>/dev/null || true
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
if p.is_file() and not p.is_symlink():
    data = json.loads(p.read_text(encoding="utf-8"))
    print(str(data.get("web_build_id") or "").strip())
PY
)"
  if [[ -z "$rebuilt_bid" ]]; then
    return 1
  fi
  if ! verify_checkout_runtime_for_commit "$PREVIOUS_COMMIT" "" "rebuilt" "$rebuilt_bid"; then
    return 1
  fi
  PREVIOUS_RUNTIME_SOURCE="rebuilt"
  PREVIOUS_VERIFIED_COMMIT="$PREVIOUS_COMMIT"
  PREVIOUS_VERIFIED_WEB_BUILD_ID="$rebuilt_bid"
  PREVIOUS_RUNTIME_VERIFIED=1
  return 0
}

compensate_pre_checkout_services() {
  local reason="$1"
  local restore_ok=1
  if [[ "$MODE" == "service" ]]; then
    if ! reconcile_and_restore_loaded_services; then
      restore_ok=0
    elif ! verify_services 60 0 "$CURRENT_VERSION" "$PREVIOUS_COMMIT"; then
      restore_ok=0
    fi
  elif [[ "$FOREGROUND_WAS_RUNNING" -eq 1 ]]; then
    if ! start_services || ! verify_services 60 1 "$CURRENT_VERSION" "$PREVIOUS_COMMIT"; then
      restore_ok=0
    fi
  else
    if ! verify_no_active_writers; then
      restore_ok=0
    fi
  fi

  if [[ "$restore_ok" -eq 1 ]]; then
    write_journal "rolled_back" "$reason" || {
      warn "Failed to persist rolled_back journal after compensation"
      return 1
    }
    cleanup_transaction_artifacts
    return 0
  fi

  warn "Original services could not be restored/verified cleanly after: $reason (run --recover)"
  write_journal "stop_failed" "$reason; service compensation failed" || true
  return 1
}

rollback() {
  local failure_reason="${1:-upgrade failed}"
  if [[ "$ROLLBACK_ACTIVE" -eq 1 ]]; then
    return 1
  fi
  ROLLBACK_ACTIVE=1
  trap - EXIT ERR INT TERM
  set +e

  warn "$failure_reason"
  warn "Rolling back from $TARGET_TAG toward $PREVIOUS_LABEL ($PREVIOUS_COMMIT)"
  write_journal "rolling_back" "$failure_reason"

  local stop_ok=1
  if [[ "$MODE" == "service" ]]; then
    if ! stop_service_agents; then
      stop_ok=0
    elif [[ -n "$STRAY_WRITERS_TARGETS_JSON" ]] && ! stop_foreground_targets "$STRAY_WRITERS_TARGETS_JSON"; then
      stop_ok=0
    fi
  else
    if ! stop_started_foreground; then
      stop_ok=0
    elif [[ -n "$FOREGROUND_TARGETS_JSON" ]] && ! stop_foreground_targets "$FOREGROUND_TARGETS_JSON"; then
      stop_ok=0
    fi
  fi
  if [[ "$stop_ok" -eq 1 ]] && ! verify_no_active_writers; then
    report_surviving_listeners
    stop_ok=0
  fi
  if [[ "$stop_ok" -ne 1 ]]; then
    warn "Cannot continue rollback because new services/processes did not stop cleanly"
    write_journal "rollback_failed" "$failure_reason; failed to stop running processes"
    print_separated_recovery_guidance "some processes or ports remain active; stop them before changing code or state"
    release_locks
    cleanup_temp
    return 1
  fi

  local compatible=0
  if check_backward_compatible_state; then
    compatible=1
  fi

  if [[ "$compatible" -ne 1 ]]; then
    warn "Database schema or state was modified after setup/startup; keeping services STOPPED so $PREVIOUS_LABEL never opens incompatible state"
    if [[ "$MODE" == "service" ]]; then
      unload_all_service_plists
    fi
    PREVIOUS_RUNTIME_VERIFIED=0
    PREVIOUS_RUNTIME_SOURCE=""
    PREVIOUS_VERIFIED_COMMIT=""
    PREVIOUS_VERIFIED_WEB_BUILD_ID=""
    local code_restored=0
    if restore_previous_git_and_runtime; then
      code_restored=1
    else
      PREVIOUS_RUNTIME_VERIFIED=0
      PREVIOUS_RUNTIME_SOURCE=""
      PREVIOUS_VERIFIED_COMMIT=""
      PREVIOUS_VERIFIED_WEB_BUILD_ID=""
      warn "Failed to restore previous checkout/runtime artifacts while keeping services stopped"
    fi
    write_journal "stopped_incompatible" "$failure_reason; state changed after setup"
    local stop_desc="all writers stopped"
    if [[ "$MODE" == "service" ]]; then
      stop_desc="all writers stopped and LaunchAgents unloaded"
    fi
    if [[ "$code_restored" -eq 1 ]]; then
      print_separated_recovery_guidance "$stop_desc; code restored to $PREVIOUS_LABEL. Run: deploy/local/upgrade.sh --restore-backup \"$BACKUP_DIR\" before starting services (see deploy/local/README.md)"
    else
      print_separated_recovery_guidance "$stop_desc; code remains dirty/on target. Run: deploy/local/upgrade.sh --restore-backup \"$BACKUP_DIR\" before repairing code and starting services"
    fi
    release_locks
    cleanup_temp
    return 1
  fi

  if ! restore_previous_git_and_runtime; then
    warn "Failed to restore checkout/runtime for $PREVIOUS_LABEL"
    write_journal "rollback_failed" "$failure_reason; failed to restore previous code/runtime"
    print_separated_recovery_guidance "services stopped; restore code/dependencies and verify before restarting"
    release_locks
    cleanup_temp
    return 1
  fi

  local start_rc=0
  if [[ "$MODE" == "service" ]]; then
    if ! start_services; then
      warn "Reinstalling services on $PREVIOUS_LABEL failed, restoring saved LaunchAgent definitions"
      restore_saved_plists_fallback || start_rc=$?
    fi
  else
    start_services || start_rc=$?
  fi
  if [[ "$start_rc" -ne 0 ]]; then
    warn "Failed to restart services after rollback"
    write_journal "rollback_failed" "$failure_reason; failed to restart previous services"
    print_separated_recovery_guidance "failed to restart $PREVIOUS_LABEL services"
    release_locks
    cleanup_temp
    return 1
  fi

  local rb_wait="${TRADING_MAX_UPGRADE_ROLLBACK_WAIT_SECONDS:-}"
  if [[ -z "$rb_wait" ]]; then
    local cand_wait="${TRADING_MAX_UPGRADE_WAIT_SECONDS:-60}"
    if [[ "$cand_wait" -gt 60 ]]; then
      rb_wait="$cand_wait"
    else
      rb_wait=60
    fi
  fi
  if ! verify_services "$rb_wait" 1 "$CURRENT_VERSION" "$PREVIOUS_COMMIT"; then
    if [[ "$MODE" == "foreground" && "$FOREGROUND_WAS_RUNNING" -eq 0 ]]; then
      stop_started_foreground || true
    fi
    warn "Rolled back code to $PREVIOUS_LABEL, but readiness verification failed"
    write_journal "rollback_failed" "$failure_reason; readiness verification failed after rollback"
    print_separated_recovery_guidance "services started on $PREVIOUS_LABEL but failed readiness"
    release_locks
    cleanup_temp
    return 1
  fi

  if [[ "$MODE" == "foreground" && "$FOREGROUND_WAS_RUNNING" -eq 0 ]]; then
    if ! stop_started_foreground || ! verify_no_active_writers; then
      report_surviving_listeners
      warn "Rollback verification processes failed to release ports"
      write_journal "rollback_failed" "verification ports remained open after rollback"
      print_separated_recovery_guidance "temporary foreground processes still listening"
      release_locks
      cleanup_temp
      return 1
    fi
  fi

  if target_pi_nm_stash_pending; then
    warn "CRITICAL: preexisting target helper stash was not restored; preserving transaction artifacts"
    write_journal "rollback_failed" "$failure_reason; preexisting target helper stash not restored" || true
    release_locks
    cleanup_temp
    return 1
  fi

  if ! write_journal "rolled_back" "$failure_reason"; then
    warn "CRITICAL: rollback succeeded in runtime, but failed to persist rolled_back journal"
    release_locks
    cleanup_temp
    return 1
  fi
  cleanup_transaction_artifacts
  warn "Rollback to $PREVIOUS_LABEL succeeded and /ready reported ready with a healthy worker"
  warn "Verified pre-upgrade backup kept at: $BACKUP_DIR"
  if [[ -n "$ONLINE_BACKUP_DIR" ]]; then
    warn "Pre-stop online backup kept at:   $ONLINE_BACKUP_DIR"
  fi
  release_locks
  cleanup_temp
  return 0
}

_resolve_and_reconcile_journals() {
  local allow_no_journal="${1:-0}"
  local py
  py="$(resolve_python)"

  local cj_probe=""
  if [[ -f "$CHECKOUT_JOURNAL_FILE" ]]; then
    if ! cj_probe="$("$py" - "$CHECKOUT_JOURNAL_FILE" "$APP_ROOT" "$CALLER_SET_STATE_ROOT" "${EXPLICIT_STATE_ROOT:-${TRADING_MAX_STATE_ROOT:-}}" <<'PY'
import json, sys
from pathlib import Path

cj_path = Path(sys.argv[1])
app_root = Path(sys.argv[2]).resolve(strict=False)
caller_set = sys.argv[3] == "1"
caller_sr_raw = sys.argv[4].strip()

try:
    data = json.loads(cj_path.read_text(encoding="utf-8"))
except (OSError, ValueError) as exc:
    raise SystemExit(f"unreadable checkout journal {cj_path}: {exc}") from exc

phase = data.get("phase") or ""
terminal = phase in {"completed", "rolled_back", "restored"}
j_app_raw = str(data.get("app_root") or "").strip()
j_sr_raw = str(data.get("state_root") or "").strip()
j_mode = str(data.get("mode") or "").strip()

if not terminal:
    if not j_app_raw or Path(j_app_raw).expanduser().resolve(strict=False) != app_root:
        raise SystemExit(
            f"checkout journal {cj_path} belongs to a different checkout ({j_app_raw!r} != {app_root})"
        )
    if not j_sr_raw:
        raise SystemExit(f"checkout journal {cj_path} is missing state_root")
    j_sr = str(Path(j_sr_raw).expanduser().resolve(strict=False))
    if caller_set and caller_sr_raw:
        req_sr = str(Path(caller_sr_raw).expanduser().resolve(strict=False))
        if req_sr != j_sr:
            raise SystemExit(
                f"requested state root {req_sr} conflicts with interrupted upgrade journal state root {j_sr}"
            )
    if j_mode not in {"service", "foreground"}:
        raise SystemExit(f"checkout journal {cj_path} has invalid mode {j_mode!r}")

print(json.dumps({"terminal": terminal, "data": data}))
PY
    )"; then
      die 65 "journal identity validation failed"
    fi
  fi

  local cj_active=0
  if [[ -n "$cj_probe" ]]; then
    local cj_bind
    cj_bind="$("$py" - "$cj_probe" "$APP_ROOT" "$CALLER_SET_STATE_ROOT" <<'PY'
from __future__ import annotations
import json, sys
from pathlib import Path

probe = json.loads(sys.argv[1])
app_root = Path(sys.argv[2]).resolve(strict=False)
caller_set = sys.argv[3] == "1"
data = probe.get("data") or {}
if not probe.get("terminal"):
    print("1")
    raise SystemExit(0)
if caller_set:
    print("0")
    raise SystemExit(0)
j_app = Path(str(data.get("app_root") or "")).expanduser().resolve(strict=False) if data.get("app_root") else None
j_sr_raw = str(data.get("state_root") or "").strip()
j_mode = str(data.get("mode") or "").strip()
if j_app == app_root and j_sr_raw and j_mode in {"service", "foreground"}:
    j_sr = Path(j_sr_raw).expanduser().resolve(strict=False)
    sj_path = j_sr / "runtime" / "upgrade-journal.json"
    if sj_path.is_file():
        try:
            sj = json.loads(sj_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            print("1")
            raise SystemExit(0)
        if sj.get("transaction_id") == data.get("transaction_id") and sj.get("phase") not in {"completed", "rolled_back", "restored"}:
            print("1")
            raise SystemExit(0)
    for k in ("saved_runtime_dir", "saved_plists_dir", "quiescent_fingerprint_file", "online_fingerprint_file"):
        v = str(data.get(k) or "").strip()
        if v and Path(v).exists():
            print("1")
            raise SystemExit(0)
print("0")
PY
)"
    if [[ "$cj_bind" == "1" ]]; then
      cj_active=1
      STATE_ROOT="$("$py" -c 'import json,sys; from pathlib import Path; print(Path(json.loads(sys.argv[1])["data"]["state_root"]).expanduser().resolve(strict=False))' "$cj_probe")"
      MODE="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["data"]["mode"])' "$cj_probe")"
    fi
  fi

  if [[ "$cj_active" -eq 1 ]]; then
    if ! is_macos; then
      if [[ "$MODE" == "service" ]]; then
        die 65 "upgrade journal requires macOS login-service mode, which is unsupported on $(uname -s)"
      fi
    else
      if ! verify_launch_agents_ownership "$MODE" "$STATE_ROOT"; then
        die 65 "installed LaunchAgent state conflicts with checkout upgrade journal"
      fi
      local agents_dir="$HOME/Library/LaunchAgents"
      local present_count=0
      local name
      for name in api worker web; do
        if [[ -e "$agents_dir/${LABEL_PREFIX}.${name}.plist" ]]; then
          present_count=$((present_count + 1))
        fi
      done
      if [[ "$present_count" -gt 0 ]]; then
        PLIST_NODE_BINARY="$("$py" - "$agents_dir" "$LABEL_PREFIX" "$APP_ROOT" <<'PY'
from __future__ import annotations

import plistlib, sys
from pathlib import Path
agents_dir, prefix, app_root = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]).resolve(strict=False)
for name in ("api", "worker", "web"):
    p = agents_dir / f"{prefix}.{name}.plist"
    if p.is_file():
        pl = plistlib.loads(p.read_bytes())
        wd = pl.get("WorkingDirectory")
        if isinstance(wd, str) and Path(wd).resolve(strict=False) == app_root:
            nb = (pl.get("EnvironmentVariables") or {}).get("TRADING_MAX_NODE_BINARY", "")
            if nb:
                print(nb.strip())
                break
PY
)"
      fi
    fi
  else
    detect_mode_and_state_root
  fi

  state_ext_paths
  acquire_lock_file "$STATE_EXT_LOCK_FILE" "state-ext" STATE_EXT_LOCK_PID

  local resuming_missing_state=0
  if [[ "$ACTION" == "restore" ]]; then
    if [[ -L "$STATE_ROOT" ]]; then
      die 64 "state directory is a symlink: $STATE_ROOT"
    fi
    if [[ ! -d "$STATE_ROOT" ]]; then
      if [[ -f "$RESTORE_SWAP_FILE" && ! -L "$RESTORE_SWAP_FILE" ]]; then
        local swap_probe=""
        if ! swap_probe="$("$py" - "$RESTORE_SWAP_FILE" "$APP_ROOT" "$STATE_ROOT" <<'PY'
from __future__ import annotations

import json, shlex, sys
from pathlib import Path

swap_file = Path(sys.argv[1])
app_root = Path(sys.argv[2]).resolve(strict=False)
state_root = Path(sys.argv[3]).resolve(strict=False)
intent = json.loads(swap_file.read_text(encoding="utf-8"))
i_app = Path(str(intent.get("app_root") or "")).expanduser().resolve(strict=False)
i_sr = Path(str(intent.get("state_root") or "")).expanduser().resolve(strict=False)
if i_app != app_root:
    raise SystemExit(f"pending restore swap belongs to another checkout ({i_app} != {app_root})")
if i_sr != state_root:
    raise SystemExit(f"pending restore swap belongs to another state directory ({i_sr} != {state_root})")
failed_copy = Path(str(intent.get("failed_copy") or ""))
backup_dir = Path(str(intent.get("backup_dir") or ""))
api_host, api_port, web_port = "127.0.0.1", "8421", "3413"
for cand in (failed_copy / "secrets/trading_max.env", backup_dir / "secrets/trading_max.env"):
    if cand.is_file() and not cand.is_symlink():
        vals = {}
        for line in cand.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, raw = s.split("=", 1)
            toks = shlex.split(raw, comments=False, posix=True)
            vals[k.strip()] = toks[0] if toks else ""
        api_host = vals.get("TRADING_MAX_API_HOST", "").strip() or api_host
        api_port = vals.get("TRADING_MAX_API_PORT", "").strip() or api_port
        web_port = vals.get("TRADING_MAX_WEB_PORT", "").strip() or web_port
        break
print(json.dumps({
    "failed_journal": str(failed_copy / "runtime/upgrade-journal.json") if failed_copy.is_dir() else "",
    "api_host": api_host,
    "api_port": api_port,
    "web_port": web_port,
}))
PY
        )"; then
          die 65 "pending restore swap identity check failed"
        fi
        resuming_missing_state=1
        API_HOST="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["api_host"])' "$swap_probe")"
        API_PORT="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["api_port"])' "$swap_probe")"
        WEB_PORT="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["web_port"])' "$swap_probe")"
        STATE_JOURNAL_FILE="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["failed_journal"])' "$swap_probe")"
      else
        die 64 "state directory does not exist and no pending restore swap was found: $STATE_ROOT"
      fi
    else
      mkdir -p "$STATE_ROOT/runtime"
      STATE_JOURNAL_FILE="$STATE_ROOT/runtime/upgrade-journal.json"
      if [[ -f "$STATE_ROOT/secrets/trading_max.env" ]]; then
        validate_state_root
      fi
      acquire_lock_file "$STATE_ROOT/runtime/upgrade.lock" "state" STATE_LOCK_PID
    fi
  else
    validate_state_root
    acquire_lock_file "$STATE_ROOT/runtime/upgrade.lock" "state" STATE_LOCK_PID
  fi

  local reconciled
  if ! reconciled="$("$py" - "$CHECKOUT_JOURNAL_FILE" "$STATE_JOURNAL_FILE" "$APP_ROOT" "$STATE_ROOT" "$MODE" "$allow_no_journal" <<'PY'
from __future__ import annotations

import json
import sys
from pathlib import Path

cj_path = Path(sys.argv[1])
sj_path = Path(sys.argv[2]) if sys.argv[2] else None
app_root = Path(sys.argv[3]).resolve(strict=False)
state_root = Path(sys.argv[4]).resolve(strict=False)
mode = sys.argv[5]
allow_no_journal = sys.argv[6] == "1"

TERMINAL = {"completed", "rolled_back", "restored"}
ORDER = {
    "pre_stop_backup": 1,
    "stopping": 2,
    "stop_failed": 3,
    "post_stop_backup": 4,
    "saving_runtime": 5,
    "checkout": 6,
    "building": 7,
    "migrating": 8,
    "starting": 9,
    "verifying": 10,
    "rolling_back": 11,
    "rollback_failed": 12,
    "stopped_incompatible": 13,
    "restoring": 14,
}

def load_j(p: Path | None) -> dict | None:
    if p is None or not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"unreadable upgrade journal {p}: {exc}") from exc

cj = load_j(cj_path)
sj = load_j(sj_path)

cj_active = cj is not None and cj.get("phase") not in TERMINAL
sj_active = sj is not None and sj.get("phase") not in TERMINAL

if not cj_active and not sj_active:
    leftover: dict[str, str] = {}
    for doc in (cj, sj):
        if not isinstance(doc, dict):
            continue
        j_app = Path(str(doc.get("app_root") or "")).expanduser().resolve(strict=False) if doc.get("app_root") else None
        j_sr = Path(str(doc.get("state_root") or "")).expanduser().resolve(strict=False) if doc.get("state_root") else None
        if j_app == app_root and j_sr == state_root:
            for key in ("saved_runtime_dir", "saved_plists_dir", "target_pi_nm_stash_dir", "target_pi_nm_restore_tmp_dir", "quiescent_fingerprint_file", "online_fingerprint_file"):
                val = str(doc.get(key) or "").strip()
                if val and Path(val).exists():
                    leftover[key] = val
                    if key == "target_pi_nm_restore_tmp_dir":
                        leftover["transaction_id"] = str(doc.get("transaction_id") or "").strip()
                        leftover["target_backend_rel"] = str(doc.get("target_backend_rel") or "").strip()
                        leftover["target_pi_nm_stash_sha256"] = str(doc.get("target_pi_nm_stash_sha256") or "").strip()
    print(json.dumps({"none": True, "leftover": leftover}))
    raise SystemExit(0)

# Validate identity of every active journal against this checkout & state_root.
for label, j in (("checkout", cj), ("state", sj)):
    if j is None:
        continue
    if j.get("phase") in TERMINAL:
        continue
    j_app = Path(str(j.get("app_root") or "")).expanduser().resolve(strict=False)
    j_sr = Path(str(j.get("state_root") or "")).expanduser().resolve(strict=False)
    j_mode = str(j.get("mode") or "")
    if j_app != app_root:
        raise SystemExit(
            f"{label} journal belongs to another checkout ({j_app} != {app_root}); run recovery from that checkout"
        )
    if j_sr != state_root:
        raise SystemExit(
            f"{label} journal belongs to another state directory ({j_sr} != {state_root})"
        )
    if j_mode and j_mode != mode:
        raise SystemExit(
            f"{label} journal mode ({j_mode}) conflicts with resolved mode ({mode})"
        )

if cj_active and sj_active:
    if cj.get("transaction_id") != sj.get("transaction_id"):
        raise SystemExit(
            f"divergent transaction IDs between checkout journal ({cj.get('transaction_id')}) "
            f"and state journal ({sj.get('transaction_id')})"
        )

primary = cj if cj_active else sj
assert primary is not None
tx_id = primary.get("transaction_id")
counterpart = sj if (cj_active and sj is not None and sj.get("transaction_id") == tx_id) else (
    cj if (sj_active and cj is not None and cj.get("transaction_id") == tx_id) else None
)

# If the matching same-transaction counterpart ALREADY committed a terminal phase (crash mid-dual-write),
# surface pending_terminal so --recover can finish syncing & cleanup without rolling back an accepted upgrade.
pending_terminal = ""
if counterpart is not None and counterpart.get("phase") in TERMINAL:
    for key in ("app_root", "state_root", "mode", "previous_commit", "target_commit"):
        a = str(primary.get(key) or "")
        b = str(counterpart.get(key) or "")
        if key in {"app_root", "state_root"}:
            a = str(Path(a).expanduser().resolve(strict=False)) if a else ""
            b = str(Path(b).expanduser().resolve(strict=False)) if b else ""
        if a != b:
            raise SystemExit(f"journal mismatch on {key}: {a!r} != {b!r}")
    pending_terminal = str(counterpart.get("phase"))
    merged_term = dict(counterpart)
    merged_term["pending_terminal"] = pending_terminal
    merged_term["diverged"] = False
    for key in ("saved_runtime_dir", "saved_plists_dir", "target_pi_nm_stash_dir", "target_pi_nm_restore_tmp_dir", "quiescent_fingerprint_file", "online_fingerprint_file"):
        if not merged_term.get(key) and primary.get(key):
            merged_term[key] = primary[key]
    print(json.dumps({"none": False, "data": merged_term}))
    raise SystemExit(0)

diverged = False
if counterpart is None:
    if primary.get("phase") != "pre_stop_backup":
        diverged = True
else:
    for key in ("app_root", "state_root", "mode", "previous_commit", "target_commit"):
        a = str(primary.get(key) or "")
        b = str(counterpart.get(key) or "")
        if key in {"app_root", "state_root"}:
            a = str(Path(a).expanduser().resolve(strict=False)) if a else ""
            b = str(Path(b).expanduser().resolve(strict=False)) if b else ""
        if a != b:
            raise SystemExit(f"journal mismatch on {key}: {a!r} != {b!r}")
    if (
        primary.get("phase") != counterpart.get("phase")
        or bool(primary.get("setup_entered")) != bool(counterpart.get("setup_entered"))
        or bool(primary.get("setup_succeeded")) != bool(counterpart.get("setup_succeeded"))
    ):
        diverged = True

docs = [d for d in (primary, counterpart) if d is not None]
phase = max((str(d.get("phase") or "") for d in docs), key=lambda p: ORDER.get(p, 99))
setup_entered = any(
    bool(d.get("setup_entered")) or d.get("phase") in {"migrating", "starting", "verifying", "stopped_incompatible"}
    for d in docs
)
candidate_writers_started = any(
    bool(d.get("candidate_writers_started")) or d.get("phase") in {"starting", "verifying"}
    for d in docs
)
setup_succeeded = all(bool(d.get("setup_succeeded")) for d in docs)

active_subs = []
seen_sub = set()
for d in docs:
    for item in d.get("active_subprocesses") or []:
        key = (item.get("pid"), item.get("pgid"))
        if key not in seen_sub:
            seen_sub.add(key)
            active_subs.append(item)

merged = dict(primary)
for key in (
    "backup_dir",
    "online_backup_dir",
    "quiescent_fingerprint_file",
    "quiescent_fingerprint_sha256",
    "online_fingerprint_file",
    "online_fingerprint_sha256",
    "saved_runtime_dir",
    "saved_plists_dir",
    "target_pi_nm_stash_dir",
    "previous_backend_rel",
    "target_backend_rel",
    "restore_swap",
    "last_restored_swap_id",
):
    if not merged.get(key) and counterpart and counterpart.get(key):
        merged[key] = counterpart[key]
merged["previous_pi_nm_saved"] = any(bool(d.get("previous_pi_nm_saved")) for d in docs)
target_pi_preexisted = not (bool(docs) and all(d.get("target_pi_nm_preexisted") is False for d in docs))
merged["target_pi_nm_preexisted"] = target_pi_preexisted
merged["target_pi_nm_created"] = (not target_pi_preexisted) and any(d.get("target_pi_nm_created") is True for d in docs)
merged["target_pi_nm_stashed"] = any(d.get("target_pi_nm_stashed") is True for d in docs)
stash_shas = {
    str(d.get("target_pi_nm_stash_sha256") or "").strip()
    for d in docs
    if str(d.get("target_pi_nm_stash_sha256") or "").strip()
}
if len(stash_shas) > 1:
    raise SystemExit(f"journal mismatch on target_pi_nm_stash_sha256: {sorted(stash_shas)}")
merged["target_pi_nm_stash_sha256"] = next(iter(stash_shas)) if stash_shas else ""
merged["target_pi_nm_restoring"] = any(d.get("target_pi_nm_restoring") is True for d in docs)
restore_tmp_candidates = [
    str(d.get("target_pi_nm_restore_tmp_dir") or "").strip()
    for d in docs
    if str(d.get("target_pi_nm_restore_tmp_dir") or "").strip()
]
merged["target_pi_nm_restore_tmp_dir"] = next(
    (p for p in restore_tmp_candidates if Path(p).exists() or Path(p).is_symlink()),
    restore_tmp_candidates[0] if restore_tmp_candidates else "",
)
verified_sources = {str(d.get("previous_runtime_source") or "").strip() for d in docs}
verified_commits = {str(d.get("previous_verified_commit") or "").strip() for d in docs}
verified_bids = {str(d.get("previous_verified_web_build_id") or "").strip() for d in docs}
runtime_verified = (
    not diverged
    and bool(docs)
    and all(bool(d.get("previous_runtime_verified")) for d in docs)
    and len(verified_sources) == 1
    and len(verified_commits) == 1
    and len(verified_bids) == 1
)
merged["previous_runtime_verified"] = runtime_verified
merged["previous_runtime_source"] = next(iter(verified_sources)) if runtime_verified else None
merged["previous_verified_commit"] = next(iter(verified_commits)) if runtime_verified else None
merged["previous_verified_web_build_id"] = next(iter(verified_bids)) if runtime_verified else None
merged["phase"] = phase
merged["setup_entered"] = setup_entered
merged["setup_succeeded"] = setup_succeeded
merged["candidate_writers_started"] = candidate_writers_started
merged["diverged"] = diverged
merged["active_subprocesses"] = active_subs
merged["pending_terminal"] = ""
print(json.dumps({"none": False, "data": merged}))
PY
  )"; then
    die 65 "failed to reconcile upgrade journals"
  fi

  local has_none
  has_none="$("$py" -c 'import json,sys; print("1" if json.loads(sys.argv[1]).get("none") else "0")' "$reconciled")"
  if [[ "$has_none" == "1" ]]; then
    LEFTOVER_CLEANUP_JSON="$("$py" -c 'import json,sys; print(json.dumps(json.loads(sys.argv[1]).get("leftover") or {}))' "$reconciled")"
    return 2
  fi

  local parsed
  parsed="$("$py" -c 'import json,sys; print(json.dumps(json.loads(sys.argv[1])["data"]))' "$reconciled")"
  TX_ID="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("transaction_id",""))' "$parsed")"
  TX_STARTED_EPOCH="$("$py" -c 'import json,sys; v=json.loads(sys.argv[1]).get("tx_started_epoch"); print("" if v is None else v)' "$parsed")"
  MODE="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("mode",""))' "$parsed")"
  if ! is_macos && [[ "$MODE" == "service" ]]; then
    die 65 "upgrade journal requires macOS login-service mode, which is unsupported on $(uname -s)"
  fi
  LOADED_SERVICES="$("$py" -c 'import json,sys; print(" ".join(json.loads(sys.argv[1]).get("loaded_services") or []))' "$parsed")"
  SAVED_PLISTS_DIR="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("saved_plists_dir") or "")' "$parsed")"
  PREVIOUS_COMMIT="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("previous_commit",""))' "$parsed")"
  PREVIOUS_BRANCH="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("previous_branch",""))' "$parsed")"
  PREVIOUS_TAG="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("previous_tag",""))' "$parsed")"
  PREVIOUS_LABEL="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("previous_label",""))' "$parsed")"
  CURRENT_VERSION="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("current_version") or "")' "$parsed")"
  TARGET_TAG="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("target_tag",""))' "$parsed")"
  TARGET_COMMIT="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("target_commit",""))' "$parsed")"
  TARGET_VERSION="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("target_version") or "")' "$parsed")"
  ONLINE_BACKUP_DIR="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("online_backup_dir",""))' "$parsed")"
  BACKUP_DIR="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("backup_dir",""))' "$parsed")"
  SAVED_RUNTIME_DIR="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("saved_runtime_dir",""))' "$parsed")"
  SAVED_RUNTIME_COMPLETE="$("$py" -c 'import json,sys; print("1" if json.loads(sys.argv[1]).get("saved_runtime_complete") else "0")' "$parsed")"
  PREVIOUS_BACKEND_REL="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("previous_backend_rel") or "")' "$parsed")"
  TARGET_BACKEND_REL="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("target_backend_rel") or "")' "$parsed")"
  PREVIOUS_PI_NM_SAVED="$("$py" -c 'import json,sys; print("1" if json.loads(sys.argv[1]).get("previous_pi_nm_saved") else "0")' "$parsed")"
  TARGET_PI_NM_PREEXISTED="$("$py" -c 'import json,sys; print("0" if json.loads(sys.argv[1]).get("target_pi_nm_preexisted") is False else "1")' "$parsed")"
  TARGET_PI_NM_CREATED="$("$py" -c 'import json,sys; print("1" if json.loads(sys.argv[1]).get("target_pi_nm_created") is True else "0")' "$parsed")"
  TARGET_PI_NM_STASH_DIR="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("target_pi_nm_stash_dir") or "")' "$parsed")"
  TARGET_PI_NM_STASHED="$("$py" -c 'import json,sys; print("1" if json.loads(sys.argv[1]).get("target_pi_nm_stashed") is True else "0")' "$parsed")"
  TARGET_PI_NM_STASH_SHA256="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("target_pi_nm_stash_sha256") or "")' "$parsed")"
  TARGET_PI_NM_RESTORING="$("$py" -c 'import json,sys; print("1" if json.loads(sys.argv[1]).get("target_pi_nm_restoring") is True else "0")' "$parsed")"
  TARGET_PI_NM_RESTORE_TMP_DIR="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("target_pi_nm_restore_tmp_dir") or "")' "$parsed")"
  PREVIOUS_RUNTIME_VERIFIED="$("$py" -c 'import json,sys; print("1" if json.loads(sys.argv[1]).get("previous_runtime_verified") else "0")' "$parsed")"
  PREVIOUS_RUNTIME_SOURCE="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("previous_runtime_source") or "")' "$parsed")"
  PREVIOUS_VERIFIED_COMMIT="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("previous_verified_commit") or "")' "$parsed")"
  PREVIOUS_VERIFIED_WEB_BUILD_ID="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("previous_verified_web_build_id") or "")' "$parsed")"
  SETUP_ENTERED="$("$py" -c 'import json,sys; print("1" if json.loads(sys.argv[1]).get("setup_entered") else "0")' "$parsed")"
  SETUP_SUCCEEDED="$("$py" -c 'import json,sys; print("1" if json.loads(sys.argv[1]).get("setup_succeeded") else "0")' "$parsed")"
  CANDIDATE_WRITERS_STARTED="$("$py" -c 'import json,sys; print("1" if json.loads(sys.argv[1]).get("candidate_writers_started") else "0")' "$parsed")"
  FOREGROUND_WAS_RUNNING="$("$py" -c 'import json,sys; print("1" if json.loads(sys.argv[1]).get("foreground_was_running") else "0")' "$parsed")"
  QUIESCENT_FINGERPRINT_FILE="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("quiescent_fingerprint_file") or "")' "$parsed")"
  QUIESCENT_FINGERPRINT_SHA256="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("quiescent_fingerprint_sha256") or "")' "$parsed")"
  ONLINE_FINGERPRINT_FILE="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("online_fingerprint_file") or "")' "$parsed")"
  ONLINE_FINGERPRINT_SHA256="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("online_fingerprint_sha256") or "")' "$parsed")"
  PREVIOUS_MIGRATIONS_FILE="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("previous_migrations_file") or "")' "$parsed")"
  JOURNAL_DIVERGED="$("$py" -c 'import json,sys; print("1" if json.loads(sys.argv[1]).get("diverged") else "0")' "$parsed")"
  ACTIVE_SUBPROCESSES_JSON="$("$py" -c 'import json,sys; print(json.dumps(json.loads(sys.argv[1]).get("active_subprocesses") or []))' "$parsed")"
  RESTORE_SWAP_JSON="$("$py" -c 'import json,sys; v=json.loads(sys.argv[1]).get("restore_swap"); print(json.dumps(v) if v else "")' "$parsed")"
  LAST_RESTORED_SWAP_ID="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("last_restored_swap_id") or "")' "$parsed")"
  PENDING_TERMINAL_PHASE="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("pending_terminal") or "")' "$parsed")"
  RECOVER_PHASE="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("phase",""))' "$parsed")"
  CURRENT_JOURNAL_PHASE="$RECOVER_PHASE"
  return 0
}

recover_from_journal() {
  local rc=0
  local py
  py="$(resolve_python)"
  _resolve_and_reconcile_journals 1 || rc=$?
  if [[ "$rc" -eq 2 ]]; then
    check_pending_restore_swap
    if [[ -n "$LEFTOVER_CLEANUP_JSON" && "$LEFTOVER_CLEANUP_JSON" != "{}" ]]; then
      SAVED_RUNTIME_DIR="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("saved_runtime_dir",""))' "$LEFTOVER_CLEANUP_JSON")"
      SAVED_PLISTS_DIR="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("saved_plists_dir",""))' "$LEFTOVER_CLEANUP_JSON")"
      TARGET_PI_NM_STASH_DIR="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("target_pi_nm_stash_dir",""))' "$LEFTOVER_CLEANUP_JSON")"
      TARGET_PI_NM_RESTORE_TMP_DIR="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("target_pi_nm_restore_tmp_dir",""))' "$LEFTOVER_CLEANUP_JSON")"
      TX_ID="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("transaction_id",""))' "$LEFTOVER_CLEANUP_JSON")"
      TARGET_BACKEND_REL="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("target_backend_rel",""))' "$LEFTOVER_CLEANUP_JSON")"
      TARGET_PI_NM_STASH_SHA256="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("target_pi_nm_stash_sha256",""))' "$LEFTOVER_CLEANUP_JSON")"
      QUIESCENT_FINGERPRINT_FILE="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("quiescent_fingerprint_file",""))' "$LEFTOVER_CLEANUP_JSON")"
      ONLINE_FINGERPRINT_FILE="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1]).get("online_fingerprint_file",""))' "$LEFTOVER_CLEANUP_JSON")"
      cleanup_transaction_artifacts
      log "Cleaned up leftover temporary transaction artifacts for $APP_ROOT"
      return 0
    fi
    log "No unfinished upgrade journal found for $APP_ROOT or $STATE_ROOT; nothing to recover"
    return 0
  elif [[ "$rc" -ne 0 ]]; then
    return "$rc"
  fi

  check_pending_restore_swap

  local phase="$RECOVER_PHASE"
  log "Recovering interrupted upgrade transaction $TX_ID (phase: $phase, mode: $MODE, state: $STATE_ROOT, previous: $PREVIOUS_LABEL, target: $TARGET_TAG)"

  if ! verify_recorded_subprocesses_exited "$ACTIVE_SUBPROCESSES_JSON" "$TX_STARTED_EPOCH"; then
    die 65 "cannot recover while subprocesses from transaction $TX_ID are still running"
  fi
  ACTIVE_SUBPROCESSES_JSON="[]"

  if [[ -n "$PENDING_TERMINAL_PHASE" ]]; then
    local head_now=""
    head_now="$(git -C "$APP_ROOT" rev-parse HEAD 2>/dev/null || true)"
    if [[ "$PENDING_TERMINAL_PHASE" != "completed" || "$head_now" == "$TARGET_COMMIT" ]]; then
      log "Synchronizing already-committed terminal phase '$PENDING_TERMINAL_PHASE' for transaction $TX_ID"
      write_journal "$PENDING_TERMINAL_PHASE" "finalized split terminal journal during --recover" || return 1
      cleanup_transaction_artifacts
      log "Recovery finalized as $PENDING_TERMINAL_PHASE"
      return 0
    fi
  fi

  if [[ "$phase" == "restoring" ]]; then
    die 65 "transaction $TX_ID was interrupted during --restore-backup; re-run: deploy/local/upgrade.sh --state-root \"$STATE_ROOT\" --restore-backup \"${BACKUP_DIR:-<backup-dir>}\""
  fi

  if [[ "$phase" == "stopped_incompatible" ]]; then
    print_separated_recovery_guidance "upgrade stopped due to incompatible database/state change; run: deploy/local/upgrade.sh --restore-backup \"$BACKUP_DIR\""
    return 1
  fi

  write_journal "$phase" "recovering interrupted transaction" || return 1

  if [[ "$phase" == "pre_stop_backup" && "$JOURNAL_DIVERGED" -eq 0 ]]; then
    if ! verify_no_active_writers && [[ "$MODE" == "foreground" && "$FOREGROUND_WAS_RUNNING" -eq 0 ]]; then
      return 1
    fi
    write_journal "rolled_back" "recovered pre-stop interruption" || return 1
    log "Interrupted during pre-stop online backup; checkout and services were untouched"
    return 0
  fi

  local head_commit=""
  head_commit="$(git -C "$APP_ROOT" rev-parse HEAD 2>/dev/null || true)"
  if [[ ( "$phase" == "stop_failed" || "$phase" == "post_stop_backup" || "$phase" == "saving_runtime" ) && "$head_commit" == "$PREVIOUS_COMMIT" && "$SETUP_ENTERED" -eq 0 && "$CANDIDATE_WRITERS_STARTED" -eq 0 && "$JOURNAL_DIVERGED" -eq 0 ]]; then
    if [[ -n "$QUIESCENT_FINGERPRINT_FILE" && -f "$QUIESCENT_FINGERPRINT_FILE" ]]; then
      if ! check_backward_compatible_state; then
        warn "State changed unexpectedly despite pre-checkout phase $phase; keeping services stopped"
        if [[ "$MODE" == "service" ]]; then
          unload_all_service_plists
        fi
        write_journal "stopped_incompatible" "state diverged during pre-checkout phase $phase" || true
        print_separated_recovery_guidance "state changed; run: deploy/local/upgrade.sh --restore-backup \"$BACKUP_DIR\""
        return 1
      fi
    fi
    log "Checkout and build were not altered (phase: $phase); restoring services on $PREVIOUS_LABEL"
    if [[ "$MODE" == "service" ]]; then
      reconcile_and_restore_loaded_services || return 1
      verify_services 60 0 "$CURRENT_VERSION" "$PREVIOUS_COMMIT" || return 1
    elif [[ "$FOREGROUND_WAS_RUNNING" -eq 1 ]]; then
      if ! verify_services 5 0 "$CURRENT_VERSION" "$PREVIOUS_COMMIT"; then
        start_services || return 1
        verify_services 60 1 "$CURRENT_VERSION" "$PREVIOUS_COMMIT" || return 1
      fi
    else
      check_foreground_state 1 || true
      if [[ -n "$FOREGROUND_TARGETS_JSON" ]]; then
        stop_foreground_targets "$FOREGROUND_TARGETS_JSON" || return 1
      fi
      verify_no_active_writers || return 1
    fi
    write_journal "rolled_back" "recovered pre-checkout interruption ($phase)" || return 1
    cleanup_transaction_artifacts
    log "Recovery to $PREVIOUS_LABEL completed"
    return 0
  fi

  if [[ "$MODE" == "foreground" ]]; then
    check_foreground_state 1 || return 1
    if [[ -n "$FOREGROUND_TARGETS_JSON" ]]; then
      STARTED_FG_PID="$FOREGROUND_PID"
      STARTED_FG_TARGETS_JSON="$FOREGROUND_TARGETS_JSON"
    fi
  fi

  if [[ "$phase" == "checkout" || "$phase" == "building" || "$phase" == "migrating" || "$phase" == "starting" || "$phase" == "verifying" || "$phase" == "rolling_back" || "$phase" == "rollback_failed" || "$JOURNAL_DIVERGED" -eq 1 ]]; then
    CUTOVER_STARTED=1
  fi

  if rollback "recovering interrupted upgrade from phase '$phase'"; then
    log "Recovery to $PREVIOUS_LABEL completed"
    return 0
  fi
  return 1
}

restore_from_backup() {
  local py
  py="$(resolve_python)"
  local rc=0
  local has_journal=1
  _resolve_and_reconcile_journals 1 || rc=$?
  if [[ "$rc" -eq 2 ]]; then
    has_journal=0
    TX_ID="$(date -u +%Y%m%dT%H%M%SZ)-$$"
    PREVIOUS_COMMIT="$(git -C "$APP_ROOT" rev-parse HEAD)"
    PREVIOUS_LABEL="$(git -C "$APP_ROOT" tag --points-at HEAD 'v[0-9]*.[0-9]*.[0-9]*' | head -n 1 || git -C "$APP_ROOT" symbolic-ref --quiet --short HEAD || printf '%s' "${PREVIOUS_COMMIT:0:12}")"
    RECOVER_PHASE=""
  elif [[ "$rc" -ne 0 ]]; then
    return "$rc"
  fi

  if [[ "$has_journal" -eq 1 ]]; then
    if ! verify_recorded_subprocesses_exited "$ACTIVE_SUBPROCESSES_JSON" "$TX_STARTED_EPOCH"; then
      die 65 "cannot restore while subprocesses from transaction $TX_ID are still running"
    fi
    ACTIVE_SUBPROCESSES_JSON="[]"
  fi

  if is_macos; then
    if ! verify_launch_agents_ownership "$MODE" "$STATE_ROOT"; then
      die 65 "installed LaunchAgent conflicts with restore target"
    fi
    if [[ "$MODE" == "service" ]]; then
      local uid
      uid="$(id -u)"
      local svc
      for svc in api worker web; do
        if "$LAUNCHCTL" print "gui/${uid}/${LABEL_PREFIX}.${svc}" >/dev/null 2>&1; then
          die 65 "login service ${LABEL_PREFIX}.${svc} is still loaded; uninstall or unload services before --restore-backup"
        fi
      done
    fi
  elif [[ "$MODE" == "service" ]]; then
    die 65 "macOS login-service mode requires macOS"
  fi
  if ! verify_no_active_writers; then
    report_surviving_listeners
    die 65 "cannot restore backup while Trading Max processes or ports ($API_PORT, $WEB_PORT) are still active"
  fi

  local expected_commit_for_migrations="$PREVIOUS_COMMIT"
  if [[ -z "$expected_commit_for_migrations" ]]; then
    expected_commit_for_migrations="$(git -C "$APP_ROOT" rev-parse HEAD)"
  fi

  local validated_info
  if ! validated_info="$("$py" - "$APP_ROOT" "$STATE_ROOT" "$RESTORE_BACKUP_DIR" "$has_journal" \
    "$BACKUP_DIR" "$ONLINE_BACKUP_DIR" "$expected_commit_for_migrations" "$ALLOW_ONLINE_BACKUP" \
    "$QUIESCENT_FINGERPRINT_FILE" "$QUIESCENT_FINGERPRINT_SHA256" \
    "$ONLINE_FINGERPRINT_FILE" "$ONLINE_FINGERPRINT_SHA256" "$TMP_WORK_DIR" "$RESTORE_SWAP_FILE" \
    "$CHECKOUT_JOURNAL_FILE" "$STATE_JOURNAL_FILE" <<'PY'
from __future__ import annotations

import json
import os
import shlex
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

fp_lib_dir = sys.argv[13]
if fp_lib_dir not in sys.path:
    sys.path.insert(0, fp_lib_dir)
import tm_fp_lib

app_root = Path(sys.argv[1]).resolve(strict=False)
state_root = Path(sys.argv[2]).resolve(strict=False)
backup_raw = Path(os.path.abspath(os.path.expanduser(sys.argv[3])))
has_journal = sys.argv[4] == "1"
rec_backup = sys.argv[5].strip()
rec_online = sys.argv[6].strip()
expected_commit = sys.argv[7].strip()
allow_online = sys.argv[8] == "1"
quiescent_fp_path = sys.argv[9].strip()
quiescent_fp_sha = sys.argv[10].strip()
online_fp_path = sys.argv[11].strip()
online_fp_sha = sys.argv[12].strip()
swap_file = Path(sys.argv[14]) if sys.argv[14] else None
journal_files = [Path(p) for p in (sys.argv[15], sys.argv[16]) if p and p.strip()]

if backup_raw.is_symlink() or not backup_raw.is_dir():
    raise SystemExit(f"backup directory does not exist or is a symlink: {backup_raw}")
if backup_raw.name.startswith(".partial-"):
    raise SystemExit(f"refusing incomplete partial backup directory: {backup_raw}")

backup_dir = backup_raw.resolve(strict=False)

if swap_file is not None and (swap_file.exists() or swap_file.is_symlink()):
    if swap_file.is_symlink() or not swap_file.is_file():
        raise SystemExit(f"invalid pending restore swap file: {swap_file}")
    intent = json.loads(swap_file.read_text(encoding="utf-8"))
    i_app = Path(str(intent.get("app_root") or "")).expanduser().resolve(strict=False)
    i_sr = Path(str(intent.get("state_root") or "")).expanduser().resolve(strict=False)
    if i_app != app_root:
        raise SystemExit(f"pending restore swap belongs to another checkout ({i_app} != {app_root})")
    if i_sr != state_root:
        raise SystemExit(f"pending restore swap belongs to another state directory ({i_sr} != {state_root})")
    i_bak = Path(str(intent.get("backup_dir") or "")).expanduser().resolve(strict=False)
    if i_bak != backup_dir:
        raise SystemExit(
            f"backup {backup_dir} does not match pending interrupted restore swap backup {i_bak}"
        )

manifest_to_use = ""
manifest_expected_sha = ""
chosen_kind = ""
expected_fp = None
missing_manifest_error = ""

if has_journal and (rec_backup or rec_online):
    rec_bak_res = Path(rec_backup).expanduser().resolve(strict=False) if rec_backup else None
    rec_onl_res = Path(rec_online).expanduser().resolve(strict=False) if rec_online else None
    if rec_bak_res is not None and backup_dir == rec_bak_res:
        chosen_kind = "upgrade"
        manifest_to_use = quiescent_fp_path
        manifest_expected_sha = quiescent_fp_sha
    elif rec_onl_res is not None and backup_dir == rec_onl_res:
        if not allow_online:
            final_hint = f" Use the final quiescent backup {rec_bak_res}" if rec_bak_res else ""
            raise SystemExit(
                f"refusing earlier pre-stop online backup {backup_dir} because it may miss the last writes before stop."
                f"{final_hint} or pass --allow-online-backup to explicitly select this earlier recovery point"
            )
        chosen_kind = "online"
        manifest_to_use = online_fp_path
        manifest_expected_sha = online_fp_sha
    else:
        allowed_list = [str(p) for p in (rec_bak_res, rec_onl_res) if p is not None]
        raise SystemExit(
            f"backup {backup_dir} does not match this transaction's recorded backup(s): "
            + ", ".join(allowed_list)
        )

    if not manifest_to_use or not Path(manifest_to_use).is_file():
        raise SystemExit(
            f"missing committed {chosen_kind} backup manifest ({manifest_to_use or 'unset'}); "
            "cannot prove backup completeness"
        )
    if manifest_expected_sha and tm_fp_lib.sha256_file(Path(manifest_to_use)) != manifest_expected_sha:
        raise SystemExit(f"committed {chosen_kind} backup manifest sha256 mismatch: {manifest_to_use}")
else:
    term_kind = ""
    term_final_hint = ""
    for jp in journal_files:
        if not jp.is_file() or jp.is_symlink():
            continue
        try:
            doc = json.loads(jp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        j_app = Path(str(doc.get("app_root") or "")).expanduser().resolve(strict=False) if doc.get("app_root") else None
        j_sr = Path(str(doc.get("state_root") or "")).expanduser().resolve(strict=False) if doc.get("state_root") else None
        if j_app != app_root or j_sr != state_root:
            continue
        j_onl = str(doc.get("online_backup_dir") or "").strip()
        j_bak = str(doc.get("backup_dir") or "").strip()
        if j_onl and Path(j_onl).expanduser().resolve(strict=False) == backup_dir:
            term_kind = "online"
            if j_bak and not term_final_hint:
                term_final_hint = str(Path(j_bak).expanduser().resolve(strict=False))
            sha = str(doc.get("online_fingerprint_sha256") or "").strip()
            if sha:
                manifest_expected_sha = sha
        elif j_bak and Path(j_bak).expanduser().resolve(strict=False) == backup_dir and term_kind != "online":
            term_kind = "upgrade"
            sha = str(doc.get("quiescent_fingerprint_sha256") or "").strip()
            if sha:
                manifest_expected_sha = sha

    sibling = backup_dir.parent / f".{backup_dir.name}.manifest.json"
    if sibling.is_symlink():
        raise SystemExit(f"refusing symlinked backup manifest: {sibling}")
    if sibling.is_file():
        manifest_to_use = str(sibling)
        if manifest_expected_sha and tm_fp_lib.sha256_file(sibling) != manifest_expected_sha:
            raise SystemExit(f"backup manifest sha256 mismatch against recorded upgrade journal: {sibling}")
        try:
            expected_fp = json.loads(sibling.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SystemExit(f"unreadable backup manifest {sibling}: {exc}") from exc
        if not isinstance(expected_fp, dict):
            raise SystemExit(f"invalid backup manifest object: {sibling}")
        m_kind = str(expected_fp.get("backup_kind") or "").strip()
        if m_kind not in {"upgrade", "online"}:
            raise SystemExit(f"backup manifest {sibling} has missing or unsupported backup_kind: {m_kind!r}")
        if term_kind and m_kind != term_kind:
            raise SystemExit(f"backup manifest {sibling} kind {m_kind!r} conflicts with recorded {term_kind!r} backup")
        if m_kind == "online" or term_kind == "online" or backup_dir.name.startswith("online-"):
            if not allow_online:
                final_hint = f" Use the final quiescent backup {term_final_hint}" if term_final_hint else ""
                raise SystemExit(
                    f"refusing earlier pre-stop online backup {backup_dir} because it may miss the last writes before stop."
                    f"{final_hint} or pass --allow-online-backup to explicitly select this earlier recovery point"
                )
            chosen_kind = "online"
        else:
            chosen_kind = "upgrade"
    else:
        if (term_kind == "online" or backup_dir.name.startswith("online-")) and not allow_online:
            final_hint = f" Use the final quiescent backup {term_final_hint}" if term_final_hint else ""
            raise SystemExit(
                f"refusing earlier pre-stop online backup {backup_dir} because it may miss the last writes before stop."
                f"{final_hint} or pass --allow-online-backup to explicitly select this earlier recovery point"
            )
        missing_manifest_error = (
            f"missing required backup manifest ({sibling}); cannot verify backup kind or completeness"
        )

for r_str, d_names, f_names in os.walk(backup_dir, followlinks=False, onerror=tm_fp_lib.raise_walk_error):
    rp = Path(r_str)
    for item in d_names + f_names:
        cand = rp / item
        if cand.is_symlink():
            raise SystemExit(f"refusing symlink inside backup directory: {cand}")

env_file = backup_dir / "secrets" / "trading_max.env"
if not env_file.is_file():
    raise SystemExit(f"backup is missing secrets/trading_max.env: {env_file}")
values: dict[str, str] = {}
for line_no, line in enumerate(env_file.read_text(encoding="utf-8").splitlines(), start=1):
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        continue
    if "=" not in stripped:
        raise SystemExit(f"invalid bootstrap line {line_no} in backup {env_file}")
    key, raw = stripped.split("=", 1)
    parsed_tokens = shlex.split(raw, comments=False, posix=True)
    values[key.strip()] = parsed_tokens[0] if parsed_tokens else ""

if values.get("TRADING_MAX_DEPLOYMENT_MODE", "local_workstation").strip().lower() != "local_workstation":
    raise SystemExit("backup bootstrap deployment mode is not local_workstation")
cfg_root = (values.get("TRADING_MAX_STATE_ROOT") or values.get("TRADING_MAX_DATA_ROOT", "")).strip()
if cfg_root and Path(cfg_root).expanduser().resolve(strict=False) != state_root:
    raise SystemExit(f"backup state root ({cfg_root}) does not match target state root {state_root}")

main_db = backup_dir / "trading_max.db"
if not main_db.is_file():
    raise SystemExit(f"backup is missing required main database: {main_db}")
if not tm_fp_lib.has_sqlite_magic(main_db):
    raise SystemExit(f"backup main database is invalid or corrupt: {main_db}")

supported_migrations = tm_fp_lib.commit_migrations(app_root, expected_commit)

# Never silently skip a corrupt secondary .db/.sqlite/.sqlite3 file!
for r_str, _, f_names in os.walk(backup_dir, followlinks=False, onerror=tm_fp_lib.raise_walk_error):
    rp = Path(r_str)
    for fn in sorted(f_names):
        p = rp / fn
        if tm_fp_lib.looks_like_sqlite_name(p):
            if not tm_fp_lib.has_sqlite_magic(p):
                raise SystemExit(f"backup database is corrupt or not a SQLite file: {p.relative_to(backup_dir)}")
            for suf in ("-wal", "-shm", "-journal"):
                side = p.with_name(p.name + suf)
                if side.exists():
                    raise SystemExit(f"backup contains uncheckpointed SQLite sidecar: {side}")
            with closing(sqlite3.connect(f"{p.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
                integrity = conn.execute("PRAGMA integrity_check").fetchall()
                if integrity != [("ok",)]:
                    raise SystemExit(f"backup SQLite integrity check failed for {p}: {integrity}")
                if p == main_db:
                    has_mig = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
                    ).fetchone()
                    if not has_mig:
                        raise SystemExit("backup main database has no schema_migrations table")
                    migs = [
                        r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
                    ]
                    if not migs:
                        raise SystemExit("backup main database has empty schema_migrations")
                    unknown = sorted(set(migs) - supported_migrations)
                    if unknown:
                        raise SystemExit(
                            f"backup contains migrations unsupported by {expected_commit}: {', '.join(unknown)}"
                        )

# Verify full committed backup manifest (all DBs, table row digests, protected files, latest.json, env).
if not manifest_to_use:
    raise SystemExit(
        missing_manifest_error or "missing required backup manifest; cannot verify backup kind or completeness"
    )
if expected_fp is None:
    try:
        expected_fp = json.loads(Path(manifest_to_use).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"unreadable backup manifest {manifest_to_use}: {exc}") from exc
    if not isinstance(expected_fp, dict):
        raise SystemExit(f"invalid backup manifest object: {manifest_to_use}")
manifest_kind = str(expected_fp.get("backup_kind") or "").strip()
if manifest_kind not in {"upgrade", "online"}:
    raise SystemExit(f"backup manifest {manifest_to_use} has missing or unsupported backup_kind: {manifest_kind!r}")
if manifest_kind == "online" and not allow_online:
    raise SystemExit(
        f"refusing earlier pre-stop online backup {backup_dir} because it may miss the last writes before stop. "
        "Pass --allow-online-backup to explicitly select this earlier recovery point"
    )
if chosen_kind in {"upgrade", "online"} and manifest_kind != chosen_kind:
    raise SystemExit(
        f"backup manifest kind {manifest_kind!r} does not match expected kind {chosen_kind!r}"
    )
tm_fp_lib.verify_dir_against_fingerprint(backup_dir, expected_fp, label="backup")
tm_fp_lib.verify_snapshot_readonly(backup_dir, app_root, values)

print(json.dumps({
    "backup_dir": str(backup_dir),
    "manifest_path": manifest_to_use,
    "backup_kind": chosen_kind,
}))
PY
  )"; then
    die 64 "backup validation failed; existing state directory $STATE_ROOT was not modified"
  fi

  local validated_backup validated_manifest validated_kind
  validated_backup="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["backup_dir"])' "$validated_info")"
  validated_manifest="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["manifest_path"])' "$validated_info")"
  validated_kind="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["backup_kind"])' "$validated_info")"

  if [[ "$has_journal" -eq 1 ]]; then
    if [[ -z "$PREVIOUS_COMMIT" ]]; then
      die 1 "upgrade journal is missing previous_commit; refusing restore and preserving backups"
    fi
    local cur_head=""
    cur_head="$(git -C "$APP_ROOT" rev-parse HEAD 2>/dev/null || true)"
    local need_code_runtime_restore=0
    if [[ "$cur_head" != "$PREVIOUS_COMMIT" ]]; then
      need_code_runtime_restore=1
    elif [[ "$PREVIOUS_RUNTIME_VERIFIED" != "1" ]]; then
      need_code_runtime_restore=1
    elif [[ -n "$PREVIOUS_VERIFIED_COMMIT" && "$PREVIOUS_VERIFIED_COMMIT" != "$PREVIOUS_COMMIT" ]]; then
      need_code_runtime_restore=1
    elif ! verify_checkout_runtime_for_commit "$PREVIOUS_COMMIT" "$SAVED_RUNTIME_DIR" "$PREVIOUS_RUNTIME_SOURCE" "$PREVIOUS_VERIFIED_WEB_BUILD_ID"; then
      need_code_runtime_restore=1
    elif target_pi_nm_stash_pending; then
      need_code_runtime_restore=1
    fi
    if [[ "$need_code_runtime_restore" -eq 1 ]]; then
      log "Restoring checkout and runtime for $PREVIOUS_LABEL ($PREVIOUS_COMMIT) before state swap"
      if ! restore_previous_git_and_runtime; then
        die 1 "failed to restore and verify previous code/runtime for $PREVIOUS_COMMIT before swapping state directory; backups preserved"
      fi
      if [[ -n "$RECOVER_PHASE" && "$RECOVER_PHASE" != "restoring" ]]; then
        write_journal "$RECOVER_PHASE" "restored previous checkout and runtime; proceeding to state swap" || die 1 "failed to persist verified runtime status in journal"
      fi
    fi
  fi

  local swap_script="$TMP_WORK_DIR/restore-swap.py"
  local swap_result_file="$TMP_WORK_DIR/restore-swap-result.json"
  rm -f "$swap_result_file"
  cat >"$swap_script" <<'PY'
from __future__ import annotations

import json
import os
import secrets
import shlex
import shutil
import sqlite3
import stat
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

fp_lib_dir = sys.argv[10]
if fp_lib_dir not in sys.path:
    sys.path.insert(0, fp_lib_dir)
import tm_fp_lib

app_root = Path(sys.argv[1]).resolve(strict=False)
state_root = Path(sys.argv[2]).resolve(strict=False)
backup_dir = Path(sys.argv[3]).resolve(strict=False)
manifest_path = sys.argv[4].strip()
swap_file = Path(sys.argv[5])
checkout_journal = Path(sys.argv[6]) if sys.argv[6] else None
tx_id = sys.argv[7]
tx_token = sys.argv[8]
mode = sys.argv[9]
result_file = Path(sys.argv[11])
prev_commit = sys.argv[12]
prev_label = sys.argv[13]
target_tag = sys.argv[14]
target_commit = sys.argv[15]

if sys.stdin.buffer.readline() != b"ready\n":
    raise SystemExit("restore supervisor exited before recording the child in the upgrade journals")

parent = state_root.parent
base_name = state_root.name

expected_fp = json.loads(Path(manifest_path).read_text(encoding="utf-8")) if manifest_path else None


_fsync_dir = tm_fp_lib.sync_directory


def _atomic_write_json(dest: Path, data: object) -> None:
    raw = (json.dumps(data, indent=2) + "\n").encode("utf-8")
    tm_fp_lib.write_atomic(dest, raw)
    _fsync_dir(dest.parent)


def _parse_env(path: Path) -> dict[str, str]:
    vals: dict[str, str] = {}
    if not path.is_file():
        return vals
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, raw = s.split("=", 1)
        toks = shlex.split(raw, comments=False, posix=True)
        vals[k.strip()] = toks[0] if toks else ""
    return vals


def _stream_tree_hashes(root: Path, *, skip_transient: bool) -> tuple[dict[str, str], int]:
    hashes: dict[str, str] = {}
    total_bytes = 0
    for r_str, _, f_names in os.walk(root, followlinks=False, onerror=tm_fp_lib.raise_walk_error):
        rp = Path(r_str)
        for fn in sorted(f_names):
            p = rp / fn
            rel = p.relative_to(root)
            if skip_transient and tm_fp_lib.is_transient(rel):
                continue
            st = p.lstat()
            if stat.S_ISREG(st.st_mode):
                total_bytes += st.st_size
                hashes[str(rel)] = tm_fp_lib.sha256_file(p)
    return hashes, total_bytes


def _verify_replica(target_dir: Path, source_hashes: dict[str, str] | None, *, label: str) -> None:
    if source_hashes is not None:
        rep_hashes, _ = _stream_tree_hashes(target_dir, skip_transient=True)
        if rep_hashes != source_hashes:
            raise SystemExit(f"{label} file digests do not match source backup")
    for r_str, _, f_names in os.walk(target_dir, followlinks=False, onerror=tm_fp_lib.raise_walk_error):
        rp = Path(r_str)
        for fn in sorted(f_names):
            p = rp / fn
            if tm_fp_lib.looks_like_sqlite_name(p):
                if not tm_fp_lib.has_sqlite_magic(p):
                    raise SystemExit(f"{label} database is corrupt: {p.relative_to(target_dir)}")
                with closing(sqlite3.connect(f"{p.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
                    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        raise SystemExit(f"{label} database failed integrity_check: {p.relative_to(target_dir)}")
                    if p == target_dir / "trading_max.db":
                        conn.execute("SELECT version FROM schema_migrations").fetchall()
    if expected_fp is not None:
        tm_fp_lib.verify_dir_against_fingerprint(target_dir, expected_fp, label=label)
    tm_fp_lib.verify_snapshot_readonly(target_dir, app_root, _parse_env(target_dir / "secrets/trading_max.env"))


def _seed_restoring_journal(restore_stage: Path, intent: dict) -> dict:
    base: dict = {}
    if checkout_journal is not None and checkout_journal.is_file():
        try:
            base = json.loads(checkout_journal.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            base = {}
    if base.get("phase") in {"completed", "rolled_back", "restored", None, ""}:
        base = {
            "active_subprocesses": base.get("active_subprocesses") or [],
            "backup_dir": "",
            "online_backup_dir": "",
            "quiescent_fingerprint_file": "",
            "quiescent_fingerprint_sha256": None,
            "online_fingerprint_file": "",
            "online_fingerprint_sha256": None,
        }
    base.update(
        {
            "transaction_id": tx_id,
            "tx_token": tx_token,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "phase": "restoring",
            "last_error": "restore swap in progress",
            "app_root": str(app_root),
            "state_root": str(state_root),
            "mode": base.get("mode") or mode,
            "previous_commit": base.get("previous_commit") or prev_commit,
            "previous_label": base.get("previous_label") or prev_label,
            "target_tag": base.get("target_tag") or target_tag,
            "target_commit": base.get("target_commit") or target_commit,
            "restore_swap": intent,
        }
    )
    _atomic_write_json(restore_stage / "runtime/upgrade-journal.json", {**base, "active_subprocesses": []})
    tm_fp_lib.sync_replica(restore_stage)
    return base


def clear_device_sessions(intent: dict) -> None:
    _atomic_write_json(swap_file, {**intent, "clearing_device_sessions": True})
    db = state_root / "trading_max.db"
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=rw", uri=True)) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='device_sessions'").fetchone():
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA fullfsync=ON")
            with conn:
                conn.execute("DELETE FROM device_sessions")


# Check for an existing interrupted restore swap intent and handle idempotently.
if swap_file.is_file() and not swap_file.is_symlink():
    intent = json.loads(swap_file.read_text(encoding="utf-8"))
    failed_copy = Path(str(intent["failed_copy"]))
    restore_stage = Path(str(intent["restore_stage"]))
    swap_id = str(intent["swap_id"])
    state_exists = state_root.exists()
    failed_exists = failed_copy.exists()
    stage_exists = restore_stage.exists()

    if not state_exists and failed_exists and stage_exists:
        # Case 2: interrupted strictly between rename 1 (state -> failed_copy) and rename 2 (stage -> state).
        source_hashes, _ = _stream_tree_hashes(backup_dir, skip_transient=True)
        try:
            _verify_replica(restore_stage, source_hashes, label="interrupted staged restore")
        except BaseException as exc:
            # Staged directory was damaged while interrupted; restore original failed_copy so live path exists!
            os.rename(failed_copy, state_root)
            _fsync_dir(parent)
            swap_file.unlink(missing_ok=True)
            _fsync_dir(parent)
            raise SystemExit(
                f"staged restore copy {restore_stage} failed verification ({exc}); "
                f"reverted {failed_copy} back to {state_root}"
            ) from exc
        # Refresh pre-seeded journal token for this retry run before completing rename 2.
        _seed_restoring_journal(restore_stage, intent)
        try:
            os.rename(restore_stage, state_root)
            _fsync_dir(parent)
        except OSError as exc:
            try:
                os.rename(failed_copy, state_root)
                _fsync_dir(parent)
                swap_file.unlink(missing_ok=True)
                _fsync_dir(parent)
                rev = f"reverted original path {state_root} from {failed_copy}"
            except OSError as rexc:
                rev = f"CRITICAL: failed to revert {failed_copy} to {state_root}: {rexc}"
            raise SystemExit(f"failed to complete interrupted rename {restore_stage} -> {state_root}: {exc}; {rev}") from exc
        clear_device_sessions(intent)
        result_file.write_text(
            json.dumps({
                "failed_copy": str(failed_copy),
                "restored_from": str(backup_dir),
                "swap_id": swap_id,
                "resumed": "after_rename1",
            }),
            encoding="utf-8",
        )
        raise SystemExit(0)

    if state_exists and failed_exists and not stage_exists:
        # Case 3: interrupted strictly AFTER rename 2, before closing the upgrade journal.
        sj_path = state_root / "runtime/upgrade-journal.json"
        sj_doc = json.loads(sj_path.read_text(encoding="utf-8")) if sj_path.is_file() else {}
        sj_swap = sj_doc.get("restore_swap") if isinstance(sj_doc.get("restore_swap"), dict) else {}
        already_closed = sj_doc.get("phase") == "restored" and sj_doc.get("last_restored_swap_id") == swap_id
        if not already_closed and sj_swap.get("swap_id") != swap_id:
            raise SystemExit(
                f"pending restore swap {swap_id} does not match journal inside {state_root}; "
                f"inspect {state_root} and {failed_copy} manually"
            )
        if not intent.get("clearing_device_sessions"):
            source_hashes, _ = _stream_tree_hashes(backup_dir, skip_transient=True)
            _verify_replica(state_root, source_hashes, label="already-swapped state directory")
        clear_device_sessions(intent)
        result_file.write_text(
            json.dumps({
                "failed_copy": str(failed_copy),
                "restored_from": str(backup_dir),
                "swap_id": swap_id,
                "resumed": "after_rename2",
            }),
            encoding="utf-8",
        )
        raise SystemExit(0)

    if state_exists and not failed_exists:
        # Case 1: interrupted before rename 1 executed; clean up stale staging copy and re-run fresh swap.
        if stage_exists:
            shutil.rmtree(restore_stage, ignore_errors=True)
        swap_file.unlink(missing_ok=True)
        _fsync_dir(parent)
    elif not state_exists and failed_exists and not stage_exists:
        # Case 4: staged copy disappeared after rename 1; revert failed_copy back to live path and ask to retry.
        os.rename(failed_copy, state_root)
        _fsync_dir(parent)
        swap_file.unlink(missing_ok=True)
        _fsync_dir(parent)
        raise SystemExit(
            f"interrupted restore was missing staged copy {restore_stage}; "
            f"reverted {failed_copy} back to {state_root}; re-run --restore-backup to try again"
        )
    else:
        raise SystemExit(
            f"inconsistent restore swap state for {swap_id}: "
            f"state_root={state_root} (exists={state_exists}), "
            f"failed_copy={failed_copy} (exists={failed_exists}), "
            f"restore_stage={restore_stage} (exists={stage_exists})"
        )

# Fresh restore swap.
stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def unique_sibling(prefix: str) -> Path:
    cand = parent / f"{base_name}.{prefix}-{stamp}"
    counter = 1
    while cand.exists() or cand.is_symlink():
        cand = parent / f"{base_name}.{prefix}-{stamp}-{counter}"
        counter += 1
    return cand


failed_copy = unique_sibling("before-restore")
restore_stage = unique_sibling("restoring")
swap_id = f"{stamp}-{os.getpid()}-{secrets.token_hex(6)}"

source_hashes, total_bytes = _stream_tree_hashes(backup_dir, skip_transient=True)
free_bytes = shutil.disk_usage(parent).free
if free_bytes < total_bytes:
    raise SystemExit(
        f"insufficient disk space in {parent} to stage restore: need {total_bytes} bytes, have {free_bytes} bytes"
    )

intent = {
    "swap_id": swap_id,
    "transaction_id": tx_id,
    "tx_token": tx_token,
    "app_root": str(app_root),
    "state_root": str(state_root),
    "backup_dir": str(backup_dir),
    "failed_copy": str(failed_copy),
    "restore_stage": str(restore_stage),
    "mode": mode,
    "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
}

restore_stage.mkdir(mode=0o700)
try:
    os.chmod(restore_stage, 0o700)
    for r_str, d_names, f_names in os.walk(backup_dir, followlinks=False, onerror=tm_fp_lib.raise_walk_error):
        rel = Path(r_str).relative_to(backup_dir)
        dst_dir = restore_stage / rel
        dst_dir.mkdir(parents=True, exist_ok=True)
        for dn in list(d_names):
            src_sub = Path(r_str) / dn
            rel_sub = src_sub.relative_to(backup_dir)
            if tm_fp_lib.is_transient(rel_sub):
                d_names.remove(dn)
                continue
            dst_sub = dst_dir / dn
            dst_sub.mkdir(exist_ok=True)
            if rel_sub == Path("secrets"):
                os.chmod(dst_sub, 0o700)
            else:
                os.chmod(dst_sub, stat.S_IMODE(src_sub.lstat().st_mode))
        for fn in f_names:
            src_f = Path(r_str) / fn
            rel_f = src_f.relative_to(backup_dir)
            if tm_fp_lib.is_transient(rel_f):
                continue
            dst_f = dst_dir / fn
            shutil.copy2(src_f, dst_f, follow_symlinks=False)
            if rel_f.parts and rel_f.parts[0] == "secrets":
                fmode = 0o600 if rel_f == Path("secrets/trading_max.env") else (stat.S_IMODE(src_f.lstat().st_mode) & 0o600)
                os.chmod(dst_f, fmode)

    os.chmod(restore_stage, 0o700)
    (restore_stage / "runtime").mkdir(exist_ok=True, mode=0o700)
    if (restore_stage / "secrets").is_dir():
        os.chmod(restore_stage / "secrets", 0o700)
    if (restore_stage / "secrets/trading_max.env").is_file():
        os.chmod(restore_stage / "secrets/trading_max.env", 0o600)

    _verify_replica(restore_stage, source_hashes, label="staged restore replica")

    # Preserve existing upgrade-history.jsonl into restored state if any existed.
    old_hist = state_root / "runtime" / "upgrade-history.jsonl"
    if old_hist.is_file() and not old_hist.is_symlink():
        dst_hist = restore_stage / "runtime" / "upgrade-history.jsonl"
        shutil.copy2(old_hist, dst_hist, follow_symlinks=False)
        os.chmod(dst_hist, 0o600)

    # Pre-seed non-terminal 'restoring' journal inside restore_stage BEFORE rename 1
    # so the swapped live directory is never exposed without a blocking journal.
    restoring_journal = _seed_restoring_journal(restore_stage, intent)
except BaseException:
    shutil.rmtree(restore_stage, ignore_errors=True)
    raise

# Commit durable swap intent OUTSIDE state_root (and in checkout journal) BEFORE rename 1.
_atomic_write_json(swap_file, intent)
if checkout_journal is not None:
    _atomic_write_json(checkout_journal, restoring_journal)

# Perform two-step directory swap; only catch synchronous OSError on rename 2 so hard kill remains replayable.
os.rename(state_root, failed_copy)
_fsync_dir(parent)
try:
    os.rename(restore_stage, state_root)
    _fsync_dir(parent)
except OSError as exc:
    try:
        os.rename(failed_copy, state_root)
        _fsync_dir(parent)
        swap_file.unlink(missing_ok=True)
        _fsync_dir(parent)
        reverted_msg = f"restored original path {state_root} from {failed_copy}"
    except OSError as revert_exc:
        reverted_msg = (
            f"CRITICAL: failed to revert {failed_copy} back to {state_root} ({revert_exc}); "
            f"staged copy remains at {restore_stage}"
        )
    raise SystemExit(f"failed to move {restore_stage} to {state_root}: {exc}; {reverted_msg}") from exc

clear_device_sessions(intent)
result_file.write_text(
    json.dumps({
        "failed_copy": str(failed_copy),
        "restored_from": str(backup_dir),
        "swap_id": swap_id,
        "resumed": "",
    }),
    encoding="utf-8",
)
PY

  if ! run_supervised "restore-swap" "$APP_ROOT" "$py" "$swap_script" \
    "$APP_ROOT" "$STATE_ROOT" "$validated_backup" "$validated_manifest" \
    "$RESTORE_SWAP_FILE" "$CHECKOUT_JOURNAL_FILE" "$TX_ID" "$TX_TOKEN" "$MODE" \
    "$TMP_WORK_DIR" "$swap_result_file" "$PREVIOUS_COMMIT" "$PREVIOUS_LABEL" \
    "$TARGET_TAG" "$TARGET_COMMIT"; then
    rm -f "$swap_script" "$swap_result_file"
    die 1 "restore swap failed"
  fi
  if [[ ! -f "$swap_result_file" ]]; then
    rm -f "$swap_script"
    die 1 "restore swap exited without reporting result"
  fi
  local swap_result
  swap_result="$(cat "$swap_result_file")"
  rm -f "$swap_script" "$swap_result_file"

  local failed_copy swap_id
  failed_copy="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["failed_copy"])' "$swap_result")"
  swap_id="$("$py" -c 'import json,sys; print(json.loads(sys.argv[1])["swap_id"])' "$swap_result")"

  STATE_JOURNAL_FILE="$STATE_ROOT/runtime/upgrade-journal.json"
  LAST_RESTORED_SWAP_ID="$swap_id"
  RESTORE_SWAP_JSON=""

  if [[ "$has_journal" -eq 1 ]]; then
    if ! verify_checkout_runtime_for_commit "$PREVIOUS_COMMIT" "$SAVED_RUNTIME_DIR" "$PREVIOUS_RUNTIME_SOURCE" "$PREVIOUS_VERIFIED_WEB_BUILD_ID"; then
      die 1 "previous checkout runtime verification failed before closing journal; backups preserved"
    fi
    if target_pi_nm_stash_pending; then
      die 1 "stashed target helper directory was not restored before closing journal; backups preserved"
    fi
  fi

  local audit_details
  audit_details="$("$py" -c 'import json,sys; print(json.dumps({"backup_dir": sys.argv[1], "backup_kind": sys.argv[2], "preserved_failed_state": sys.argv[3], "swap_id": sys.argv[4]}))' "$validated_backup" "$validated_kind" "$failed_copy" "$swap_id")"
  append_audit_record "restored_from_backup" "$audit_details" || die 1 "failed to record restore audit entry"
  write_journal "restored" "restored verified backup $validated_backup" || die 1 "failed to close upgrade journal after restore"

  "$py" - "$RESTORE_SWAP_FILE" <<'PY'
from __future__ import annotations
import os, sys
from pathlib import Path
p = Path(sys.argv[1])
p.unlink(missing_ok=True)
try:
    dfd = os.open(p.parent, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
except OSError:
    pass
PY

  cleanup_transaction_artifacts

  log "State directory restored cleanly from $validated_backup"
  log "Preserved previous failed state directory at: $failed_copy"
  if [[ "$MODE" == "service" ]]; then
    log "Start login services with: uv run python deploy/local/install-macos-service.py install --app-root $(printf '%q' "$APP_ROOT") --state-root $(printf '%q' "$STATE_ROOT")"
  else
    log "Start foreground services with: TRADING_MAX_STATE_ROOT=$(printf '%q' "$STATE_ROOT") deploy/local/start.sh"
  fi
  return 0
}

cleanup_temp() {
  release_locks
  if [[ -n "$TMP_WORK_DIR" && -d "$TMP_WORK_DIR" ]]; then
    rm -rf "$TMP_WORK_DIR"
  fi
}

on_signal_during_cutover() {
  if [[ "$STOP_STARTED" -eq 1 && "$CUTOVER_STARTED" -eq 0 && "$ROLLBACK_ACTIVE" -eq 0 ]]; then
    if [[ "$MODE" == "service" ]]; then
      reconcile_and_restore_loaded_services || true
    fi
    write_journal "stop_failed" "interrupted during stop/post-stop phase" || true
  elif [[ "$CUTOVER_STARTED" -eq 1 && "$ROLLBACK_ACTIVE" -eq 0 ]]; then
    rollback "upgrade interrupted by signal" || true
  fi
  cleanup_temp
  exit 130
}

main() {
  parse_args "$@"
  check_checkout_root
  TMP_WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/trading-max-upgrade.XXXXXXXX")"
  chmod 700 "$TMP_WORK_DIR"
  trap cleanup_temp EXIT
  trap on_signal_during_cutover INT TERM
  _write_fingerprint_lib "$TMP_WORK_DIR/tm_fp_lib.py"

  local py
  py="$(resolve_python)"
  TX_TOKEN="$("$py" -c 'import secrets; print(secrets.token_hex(16))')"

  acquire_lock_file "$GIT_DIR/trading-max-upgrade.lock" "checkout" CHECKOUT_LOCK_PID

  if [[ "$ACTION" == "recover" ]]; then
    recover_from_journal
    exit $?
  fi
  if [[ "$ACTION" == "restore" ]]; then
    restore_from_backup
    exit $?
  fi

  check_unfinished_journal "$CHECKOUT_JOURNAL_FILE"
  detect_mode_and_state_root
  validate_state_root
  acquire_state_locks
  check_pending_restore_swap
  check_unfinished_journal "$STATE_JOURNAL_FILE"

  if [[ ! -f "$STATE_ROOT/latest.json" ]]; then
    die 64 "Missing latest.json. If a snapshot was published, follow the offline pointer repair checks. Otherwise complete the first sync on the current version before upgrading."
  fi

  check_git_and_tag
  check_tools
  check_service_ports_and_inventory
  check_foreground_state

  TX_ID="$(date -u +%Y%m%dT%H%M%SZ)-$$"
  TX_STARTED_EPOCH="$("$py" -c 'import time; print(f"{time.time():.6f}")')"
  QUIESCENT_FINGERPRINT_FILE="$GIT_DIR/upgrade-quiescent-${TX_ID}.json"
  ONLINE_FINGERPRINT_FILE="$GIT_DIR/upgrade-online-${TX_ID}.json"

  log "Upgrading $APP_ROOT from $PREVIOUS_LABEL to $TARGET_TAG ($MODE mode, state: $STATE_ROOT)"
  write_journal "pre_stop_backup" "" || die 1 "failed to write initial upgrade journal"
  if ! backup_state_root "online"; then
    write_journal "rolled_back" "pre-stop online backup failed before stopping services" || true
    die 1 "failed pre-stop online backup of $STATE_ROOT; services left running untouched"
  fi

  stop_services

  write_journal "post_stop_backup" "" || {
    compensate_pre_checkout_services "failed to persist post_stop_backup journal" || true
    die 1 "failed to write post_stop_backup journal"
  }
  if ! backup_state_root "upgrade"; then
    warn "Quiescent post-stop backup failed before checkout; restoring original services"
    compensate_pre_checkout_services "quiescent post-stop backup failed before checkout" || true
    die 1 "failed post-stop quiescent backup of $STATE_ROOT; online backup kept at $ONLINE_BACKUP_DIR"
  fi

  if ! "$py" - "$APP_ROOT" "$TARGET_COMMIT" "$QUIESCENT_FINGERPRINT_FILE" <<'PY'
import json, subprocess, sys
from pathlib import Path

app_root = Path(sys.argv[1])
target_commit = sys.argv[2]
fp = json.loads(Path(sys.argv[3]).read_text(encoding="utf-8"))
target_migrations = set()
for mig_rel in ("hub/backend/migrations/", "backend/migrations/"):
    target_files = subprocess.check_output(
        ["git", "-C", str(app_root), "ls-tree", "--name-only", target_commit, "--", mig_rel],
        text=True,
    ).splitlines()
    found = {Path(item).name for item in target_files if item.strip().endswith(".sql")}
    if found:
        target_migrations = found
        break
db_migs = set((fp.get("dbs") or {}).get("trading_max.db", {}).get("migrations") or [])
unknown = sorted(db_migs - target_migrations)
if unknown:
    raise SystemExit(f"database contains migrations unsupported by target tag: {', '.join(unknown)}")
PY
  then
    warn "Post-stop schema check failed; restoring original services without changing code or state"
    compensate_pre_checkout_services "incompatible database schema detected after stop" || true
    die 64 "database schema incompatible with $TARGET_TAG"
  fi

  write_journal "saving_runtime" "" || {
    compensate_pre_checkout_services "failed to persist saving_runtime journal" || true
    die 1 "failed to write saving_runtime journal"
  }
  if ! save_previous_runtime; then
    warn "Failed to snapshot runnable previous environment before destructive cutover; restoring original services"
    compensate_pre_checkout_services "failed to snapshot previous runtime before cutover" || true
    die 1 "failed to snapshot previous runtime artifacts for offline rollback; services restored"
  fi

  TARGET_PI_NM_PREEXISTED=1
  TARGET_PI_NM_CREATED=0
  TARGET_PI_NM_STASH_DIR=""
  TARGET_PI_NM_STASHED=0
  TARGET_PI_NM_STASH_SHA256=""
  TARGET_PI_NM_RESTORING=0
  TARGET_PI_NM_RESTORE_TMP_DIR=""
  if [[ -n "$TARGET_BACKEND_REL" && "$TARGET_BACKEND_REL" != "$PREVIOUS_BACKEND_REL" ]]; then
    if [[ ! -e "$APP_ROOT/${TARGET_BACKEND_REL}/src/trading_max/synthesis/_pi/node_modules" && ! -L "$APP_ROOT/${TARGET_BACKEND_REL}/src/trading_max/synthesis/_pi/node_modules" ]]; then
      TARGET_PI_NM_PREEXISTED=0
    fi
  fi

  CUTOVER_STARTED=1
  PREVIOUS_RUNTIME_VERIFIED=0
  PREVIOUS_RUNTIME_SOURCE=""
  PREVIOUS_VERIFIED_COMMIT=""
  PREVIOUS_VERIFIED_WEB_BUILD_ID=""
  if ! write_journal "checkout" ""; then
    CUTOVER_STARTED=0
    compensate_pre_checkout_services "failed to persist checkout journal" || true
    die 1 "failed to persist checkout journal before switching commit"
  fi
  if ! run_supervised "checkout" "$APP_ROOT" git -C "$APP_ROOT" checkout --detach "$TARGET_COMMIT"; then
    rollback "failed to check out release commit $TARGET_COMMIT ($TARGET_TAG)" || true
    exit 1
  fi

  if ! write_journal "building" ""; then
    rollback "failed to persist building journal" || true
    exit 1
  fi
  local build_cleanup_rel=""
  if [[ "$PREVIOUS_PI_NM_SAVED" -eq 1 && -n "$PREVIOUS_BACKEND_REL" && "$PREVIOUS_BACKEND_REL" != "$TARGET_BACKEND_REL" ]]; then
    build_cleanup_rel="$PREVIOUS_BACKEND_REL"
  fi
  if ! build_current_checkout "$build_cleanup_rel" "1"; then
    rollback "build failed on $TARGET_TAG" || true
    exit 1
  fi

  if ! run_setup_migrations; then
    rollback "database migration or setup failed on $TARGET_TAG" || true
    exit 1
  fi

  CANDIDATE_WRITERS_STARTED=1
  if ! write_journal "starting" ""; then
    CANDIDATE_WRITERS_STARTED=0
    rollback "failed to persist starting journal" || true
    exit 1
  fi
  if ! start_services; then
    rollback "failed to start services on $TARGET_TAG" || true
    exit 1
  fi

  if ! write_journal "verifying" ""; then
    rollback "failed to persist verifying journal" || true
    exit 1
  fi
  if ! verify_services "${TRADING_MAX_UPGRADE_WAIT_SECONDS:-60}" 1 "$TARGET_VERSION" "$TARGET_COMMIT" candidate; then
    rollback "readiness, worker health or web overview check failed on $TARGET_TAG" || true
    exit 1
  fi

  CUTOVER_STARTED=0
  if [[ "$MODE" == "foreground" ]]; then
    if [[ "$FOREGROUND_WAS_RUNNING" -eq 0 ]]; then
      if ! stop_started_foreground || ! verify_no_active_writers; then
        report_surviving_listeners
        write_journal "rollback_failed" "temporary verification processes failed to stop or release ports" || true
        die 1 "temporary verification processes failed to stop or release ports ($API_PORT, $WEB_PORT); backup kept at $BACKUP_DIR"
      fi
      log "Upgraded to $TARGET_TAG and verified /ready and worker health"
      log "Stopped temporary foreground processes. Start Trading Max with: TRADING_MAX_STATE_ROOT=$(printf '%q' "$STATE_ROOT") deploy/local/start.sh"
    else
      log "Upgraded to $TARGET_TAG. Foreground services running in background (pid $STARTED_FG_PID, log: $STATE_ROOT/logs/start-foreground.log)"
      log "To stop detached foreground services later, verify $STATE_ROOT/runtime/start.pid and send kill -TERM"
    fi
  else
    log "Upgraded to $TARGET_TAG. Login services are running and /ready is healthy"
  fi

  write_journal "completed" "" || die 1 "upgrade succeeded, but failed to persist completed journal"
  append_audit_record "upgraded" "$( "$py" -c 'import json,sys; print(json.dumps({"backup_dir": sys.argv[1], "online_backup_dir": sys.argv[2]}))' "$BACKUP_DIR" "$ONLINE_BACKUP_DIR" )" || true
  cleanup_transaction_artifacts
  log "Verified post-stop backup kept at: $BACKUP_DIR"
  log "Pre-stop online backup kept at:    $ONLINE_BACKUP_DIR"
}

main "$@"
