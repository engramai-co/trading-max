# Local workstation upgrades, rollback and uninstall

**Use the target tag’s script** when moving from Pi login to native Python
login or when migrating a bootstrap file or LaunchAgent that uses
`TRADING_MAX_DATA_ROOT`. Older scripts can try to install a removed package
or treat the key rename as an incompatible state change. Fetch and verify
the target tag first. Run from the checkout as the usual service user
with the same state root.

```bash
(
  set -eu
  : "${TARGET_TAG:?Set TARGET_TAG to the verified release tag}"
  runner="$(mktemp)"
  trap 'rm -f "$runner"' EXIT
  git show "refs/tags/$TARGET_TAG:deploy/local/upgrade.sh" > "$runner"
  TRADING_MAX_APP_ROOT="$PWD" /bin/bash "$runner" "$TARGET_TAG"
)
```


Maintains a source checkout in `local_workstation` mode, either in the foreground with [start.sh](start.sh) or as three per-user macOS login services (`com.engram.trading-max.local.{api,worker,web}`) via [install-macos-service.py](install-macos-service.py). For first-time setup, see [local installation](../../docs/installation/local-installation.md).

[run-web.sh](run-web.sh) exports only the backend URL and proxy token, deployment and environment settings, state root, allowed hosts, and loopback listener settings to the web server.

## Upgrade to a release tag

```bash
deploy/local/upgrade.sh v1.97.19
# Custom external state root:
TRADING_MAX_STATE_ROOT=/path/to/trading-max-state deploy/local/upgrade.sh v1.97.19
deploy/local/upgrade.sh --state-root /path/to/trading-max-state v1.97.19
# Override checkout root if running a copied upgrade.sh outside the repository:
TRADING_MAX_APP_ROOT=/path/to/trading-max /path/to/upgrade.sh v1.97.23
```

Preconditions checked before stopping any service:

- clean Git checkout at the repo root with no unfinished upgrade journal;
- exclusive locks on checkout and state root (blocks concurrent `upgrade.sh`, `start.sh` and `install-macos-service.py install`);
- `vMAJOR.MINOR.PATCH` tag verified against an authenticated HTTPS or SSH `engramai-co/trading-max` remote, matching `VERSION` (annotated/signed checks when available); pass `--trust-local-tag` only for offline/air-gapped checkouts to trust local annotated tags;
- no downgrade below the current version or already-applied migrations;
- initialised external state root with `secrets/trading_max.env` in `local_workstation` mode and no symlinks inside the state tree;
- Node.js 22 LTS (`22.19+` for login services, or current/target `engines.node` in foreground mode);
- verified process ownership (including orphaned workers) and free API/Web loopback ports (defaults `8421` and `3413`).

Steps performed:

1. **Online backup** to `~/Backups/Trading Max/online-<timestamp>-<from>-to-<tag>` (override with `TRADING_MAX_BACKUP_ROOT`, never a symlink) using SQLite read-only online backup and `PRAGMA integrity_check`.
2. **Stop** running `com.engram.trading-max.local.*` LaunchAgents or verified foreground `start.sh` and worker processes; wait for writers and ports to close.
3. **Quiescent backup** to `~/Backups/Trading Max/upgrade-<timestamp>-<from>-to-<tag>` (`0700`/`0600`), excluding transient PID/lock files, verifying `latest.json`, manifests and referenced objects. Backups are never deleted automatically; never restore `.partial-*` directories.
4. **Runtime snapshot** of `.venv`, `.next` and helper dependencies so offline rollback needs no network.
5. **Checkout & rebuild** (`uv sync --all-packages --frozen`, `npm --prefix apps/web ci --ignore-scripts --no-audit --no-fund`, `npm --prefix apps/web run build`), run `trading-max setup`, start services and verify `/ready`, worker PID and fresh heartbeat, `/health` metadata, `/v1/snapshots/latest` and web root. If foreground `start.sh` was stopped before the run, temporary verification processes are stopped afterward.

The upgrade checks the existing directory before stopping services. The target
`trading-max setup` renames the bootstrap key to `TRADING_MAX_STATE_ROOT`
and the service installer regenerates all three LaunchAgents with that key.
For custom foreground installations, export `TRADING_MAX_STATE_ROOT` first.

After `SIGKILL` or power loss, inspect the journal and run:

```bash
deploy/local/upgrade.sh --recover
```

### Upgrading across the Hub layout move

`upgrade.sh` runs the full transaction from the script copy loaded at startup and does not re-execute the target tag's script. Releases before the bridge release only inspect `backend/migrations/` and only recognize `-m services.api.trading_max_api`, so they refuse upgrades to releases that move the Hub to `hub/backend/` and `hub/api/` and rename the API entry point to `-m trading_max_api`.

Upgrade existing legacy-layout checkouts in two steps:

1. Upgrade to the bridge release first (same legacy layout, dual-layout `upgrade.sh`):
   ```bash
   deploy/local/upgrade.sh v1.97.23
   ```
2. For a native-login target, use the target script shown at the top of this guide instead. For older targets, upgrade from the bridge release to the target `hub/` layout release (set `TARGET_TAG` to the accepted `hub/` layout release tag):
   ```bash
   deploy/local/upgrade.sh "${TARGET_TAG:?Set TARGET_TAG to the accepted hub-layout release tag}"
   ```

New installations can check out and install a `hub/` layout release directly. Downgrades remain disallowed; automatic rollback on compatible failures, `--recover` and `--restore-backup` resolve each commit's layout independently (`backend/` vs `hub/backend/`) and recognize both `-m services.api.trading_max_api` and `-m trading_max_api` processes. If you invoke a copied bridge `upgrade.sh` from outside the checkout, pass `TRADING_MAX_APP_ROOT=/path/to/trading-max`.

## Rollback and state restore

`upgrade.sh` automatically rolls back code, runtime and services only if failure occurs before `trading-max setup`/startup, or if post-stop checks confirm all SQLite databases, protected state files, snapshot objects and bootstrap config remain backward-compatible.

If `trading-max setup` failed, migrations ran or persistent state changed incompatibly, `upgrade.sh` stops writers, unloads/removes LaunchAgents in service mode (so older code cannot open a migrated database), leaves the failed state untouched and prints the backup path and restore command.

To restore state from backup:

```bash
export STATE_ROOT="/path/to/trading-max-state"
export BACKUP_DIR="/path/to/Backups/Trading Max/upgrade-<timestamp>-<from>-to-<tag>"
```

1. Stop all processes and confirm writers exited and ports are closed.
   - **Login services** (`uninstall` checks checkout and `--state-root` ownership first; stop if it exits non-zero):
     ```bash
     uv run python deploy/local/install-macos-service.py uninstall --state-root "$STATE_ROOT"
     launchctl print "gui/$(id -u)/com.engram.trading-max.local.api"
     launchctl print "gui/$(id -u)/com.engram.trading-max.local.worker"
     launchctl print "gui/$(id -u)/com.engram.trading-max.local.web"
     ```
   - **Foreground `start.sh`**: press `Ctrl-C` if interactive, or if detached by `upgrade.sh`:
     ```bash
     cat "$STATE_ROOT/runtime/start.meta"
     START_PID="$(cat "$STATE_ROOT/runtime/start.pid")"
     ps -p "$START_PID" -o pid=,ppid=,pgid=,lstart=,args=
     kill -TERM "$START_PID"
     ```
   - Verify ports and processes:
     ```bash
     lsof -nP -iTCP:8421 -iTCP:3413 -sTCP:LISTEN
     pgrep -fl "trading_max_api"
     ```
2. Restore (`--restore-backup` requires a quiescent post-stop backup by default; add `--allow-online-backup` to restore an online backup):
   ```bash
   deploy/local/upgrade.sh --state-root "$STATE_ROOT" --restore-backup "$BACKUP_DIR"
   ```
   Requires the committed backup manifest; refuses `.partial-*`, symlinks, mismatched transactions, foreign LaunchAgents, active writers, corrupt databases (including secondary SQLite files) or digest mismatches. Records a swap intent for safe retry, moves the failed state to `${STATE_ROOT}.before-restore-<timestamp>`, appends `runtime/upgrade-history.jsonl` and closes the upgrade journal.
   After replica verification the script clears device sessions before closing the journal. Retry an interrupted restore with the same command. For a manual database restore or rollback, keep services stopped, verify the restored database, then run `BEGIN IMMEDIATE; DELETE FROM device_sessions; COMMIT;` against the restored `trading_max.db` if the table exists. Restart only after commit. Ordinary restarts and code-only rollbacks preserve sessions.
3. Restart and verify `/ready`:
   ```bash
   uv run python deploy/local/install-macos-service.py install --state-root "$STATE_ROOT"
   # or foreground:
   TRADING_MAX_STATE_ROOT="$STATE_ROOT" deploy/local/start.sh
   ```

Keychain credentials are untouched by state backups or restores.

## Uninstall

Remove only this checkout's macOS login services (preserving state, databases, snapshots, backups and Keychain credentials). Always name the state root. Without `--state-root` the command falls back to `TRADING_MAX_STATE_ROOT`; with neither, it only checks the checkout and also removes services that serve another state root from the same checkout.

Default state root:

```bash
uv run python deploy/local/install-macos-service.py uninstall --state-root "$HOME/Library/Application Support/Trading Max"
```

Custom state root:

```bash
uv run python deploy/local/install-macos-service.py uninstall --state-root "$STATE_ROOT"
```

## Erase a workspace

[Export published account data](../../docs/installation/local-installation.md#export-and-removal) first if needed. If Connected AI is linked, disconnect it in **Settings → Connected AI** while online to unlink the machine from Max Connect. Stop all foreground processes and uninstall login services as above. Run as the service user with the OS credential manager unlocked.

1. Before deleting the state root or checkout, inspect every location that may still hold account copies:
   - configured `TRADING_MAX_BACKUP_ROOT` (if used) and default `~/Backups/Trading Max` (including sibling `.<backup>.manifest.json` files);
   - `<state-root>/runtime/upgrade-history.jsonl`, `<git-dir>/trading-max-upgrade-history.jsonl` and any `upgrade-journal.json` / `trading-max-upgrade-journal.json` for recorded `backup_dir`, `online_backup_dir` and `preserved_failed_state` paths;
   - sibling `<state-root>.before-restore-*` directories beside `<state-root>` (left after every successful `--restore-backup`, even with default paths) and any interrupted `<state-root>.restoring-*` staging directory.
2. Confirm individually which backup or preserved-state copy to keep or remove.
3. Set `STATE_ROOT` to the absolute workspace path and review the printed directory and every service/account pair before typing `DELETE`. Anything else cancels.

   ```bash
   uv run python deploy/local/workspace.py erase --state-root "$STATE_ROOT"
   ```

   The command refuses directories containing a Git checkout or another workspace. It deletes and verifies the workspace’s credentials, including a native Keychain check on macOS, before removing **everything** inside the directory. It keeps workspace markers until the data is gone so an interrupted removal can be retried. It covers both Codex slots, the configured providers and broker profiles. Only the default source installation includes shared legacy DeepSeek and Trading 212 slots. Former desktop workspaces use their UUID manifest or desktop preview marker. If a credential cannot be removed, fix access and repeat the command. An absent workspace is a no-op.
4. Separately remove any confirmed copies, exports, login-service logs and the checkout. Remove any externally configured environment keys and revoke keys at their providers as needed.
