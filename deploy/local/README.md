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

Without `latest.json`, the upgrade exits before opening a transaction or
stopping services. On a new installation, complete the first sync on the
current version. Wait for any queued refresh to finish. If a snapshot was
already published, follow the [offline pointer repair checks](../../docs/operations/storage-maintenance.md#damaged-latest-snapshot-pointer).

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
3. **Quiescent backup** to `~/Backups/Trading Max/upgrade-<timestamp>-<from>-to-<tag>` (`0700`/`0600`), excluding transient PID/lock files. Backups are never deleted automatically; never restore `.partial-*` directories.
4. **Runtime snapshot** of `.venv` and `apps/web/.next` for offline rollback. Only releases that shipped the [legacy sign-in helper](../../docs/adr/0133-python-device-login.md) need its dependencies preserved.
5. **Checkout & rebuild** (`uv sync --all-packages --frozen`, `npm --prefix apps/web ci --ignore-scripts --no-audit --no-fund`, `npm --prefix apps/web run build`), run `trading-max setup`, start services and verify `/ready`, worker PID and fresh heartbeat, `/health` metadata, `/v1/snapshots/latest` and the web root. The script then requests the Overview summary through the local web proxy with `X-Trading-Max-Lens: 2` and `Accept-Encoding: br, gzip`. The [short-lived read proof](../../docs/adr/0140-device-sessions.md) also works with device sessions enabled. Restoring an older version does not require the new proxy check. Plain JSON and one layer of gzip or Brotli are supported. An unreadable or invalid summary triggers the same rollback checks as a readiness failure. If foreground `start.sh` was stopped before the run, temporary verification processes are stopped afterward.

Both backups and the restore preflight check the latest snapshot before committing
a copy or replacing state. Once a snapshot is published, `latest.json` must identify
its manifest by run ID and SHA-256. An incomplete latest publication or an unreadable
referenced object blocks the copy.

The upgrade checks the existing directory before stopping services. The target
`trading-max setup` renames the bootstrap key to `TRADING_MAX_STATE_ROOT`
and the service installer regenerates all three LaunchAgents with that key.
For custom foreground installations, export `TRADING_MAX_STATE_ROOT` first.

If disk space ran out while writing the latest snapshot receipt, free space
and retry with the target tag's script above. Before copying, it finishes
the receipt only when the current pointer, pending marker, manifest,
artifacts and queue evidence agree. This leaves the job outcome unchanged.
Keep all publication markers intact if verification fails.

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

Before restarting the previous release, `upgrade.sh` stops writers and checks backward compatibility. Once the quiescent fingerprint exists, these checks apply even before setup. If Python dependency installation was interrupted before setup, [recovery](../../docs/adr/0033-local-runtime-and-upgrade-invariants.md) uses the transaction's complete saved Python runtime when available to verify databases, protected files, snapshot objects and bootstrap configuration.

If `trading-max setup` failed or compatibility cannot be verified, `upgrade.sh` keeps writers stopped, unloads LaunchAgents in service mode and attempts to restore the previous code and runtime. It preserves the failed state and prints the backup path and restore command. Keep services stopped until state and runtime are both restored.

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
   After replica verification the script clears device sessions before closing the journals. If interrupted, keep services stopped and repeat the same command. Even after session deletion, retry finishes the pending swap and keeps the original `.before-restore-*` copy.

   For a recovery drill in another home, copy the entire backup and its hidden sibling `.<backup>.manifest.json` together into a private directory. Use the same absolute state path recorded at capture. A different default home path fails validation. Keep the bootstrap and manifest intact. Use an isolated host if the original path is in use or belongs to another user. After restart, enroll a new device and compare account totals and full history with the pre-backup values.

   For a manual database restore or rollback, keep services stopped, verify the restored database, then run `PRAGMA synchronous=FULL; PRAGMA fullfsync=ON; BEGIN IMMEDIATE; DELETE FROM device_sessions; COMMIT;` against the restored `trading_max.db` if the table exists. Restart only after commit. Ordinary restarts and code-only rollbacks preserve sessions.
3. Restart and verify `/ready`:
   ```bash
   uv run python deploy/local/install-macos-service.py install --state-root "$STATE_ROOT"
   # or foreground:
   TRADING_MAX_STATE_ROOT="$STATE_ROOT" deploy/local/start.sh
   ```

Keychain credentials are untouched by state backups or restores.

### Synthetic recovery drill

Run `gh workflow run recovery-drill.yml --ref main` on GitHub. Two offline
Linux containers under different non-root UIDs exercise the upgrade script's
backup, validation and swap routines. Only synthetic data crosses the local
pipe. The drill checks ownership, session reset, balances, history and the
admin age calculated from the drill's verified capture. It does not test
macOS login services, Keychain or an off-site storage provider.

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

1. [Export published account data](../../docs/installation/local-installation.md#export-and-removal) if needed. Note any saved research indices you want to keep. They are local to each browser profile or installed app.
2. If Max Connect is linked, choose **Settings → Connected AI → Disconnect** on the Hub machine while online. If revocation is pending, preserve the workspace and credentials and retry **Disconnect** when online. Wait for **Not connected**. Offline erase cannot revoke the gateway link.
3. Stop all foreground processes and uninstall login services as above. Close all Trading Max tabs and installed web apps on every device.
4. Clear site data in every browser profile for each address used. Check `http://127.0.0.1:3413`, `http://localhost:3413`, any private HTTPS host and other ports separately. Clear each Home Screen or Dock app’s data too. Removing its icon may leave data behind. The snapshot cache checks age (under 24 hours) on read or repack. It has no deletion timer.
5. Before deleting the state root or checkout, inspect every location that may still hold account copies:
   - configured `TRADING_MAX_BACKUP_ROOT` (if used) and default `~/Backups/Trading Max` (including sibling `.<backup>.manifest.json` files);
   - `<state-root>/runtime/upgrade-history.jsonl`, `<git-dir>/trading-max-upgrade-history.jsonl` and any `upgrade-journal.json` / `trading-max-upgrade-journal.json` for recorded `backup_dir`, `online_backup_dir` and `preserved_failed_state` paths;
   - sibling `<state-root>.before-restore-*` directories beside `<state-root>` (left after every successful `--restore-backup`, even with default paths) and any interrupted `<state-root>.restoring-*` staging directory.
6. Confirm individually which backup or preserved-state copy to keep or remove.
7. As the service user, unlock the OS credential manager. Set `STATE_ROOT` to the absolute workspace path and review the printed directory and every service/account pair before typing `DELETE`. Anything else cancels.

   ```bash
   uv run python deploy/local/workspace.py erase --state-root "$STATE_ROOT"
   ```

   The command refuses directories containing a Git checkout or another workspace. It deletes and verifies the workspace’s credentials, including a native Keychain check on macOS, before removing **everything** inside the directory. It keeps workspace markers until the data is gone so an interrupted removal can be retried. It covers both Codex slots, the configured providers and broker profiles. Only the default source installation includes shared legacy DeepSeek and Trading 212 slots. Former desktop workspaces use their UUID manifest or desktop preview marker. If a credential cannot be removed, fix access and repeat the command. An absent workspace is a no-op.
8. Separately remove any confirmed copies, exports, login-service logs and the checkout. Remove any externally configured environment keys and revoke keys at their providers as needed.

**Synthetic verification.** Before removal, load Overview and save an index in two isolated browser profiles. Confirm both have `trading_max-snapshot-cache` and `trading_max-research-indexes` in local storage. After step 4, check that both profiles have no site data for the test address. Reopen against an empty synthetic workspace at that address and verify neither shows the previous total or the saved index.
