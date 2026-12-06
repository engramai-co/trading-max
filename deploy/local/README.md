# Local workstation upgrades, rollback and uninstall

Use these scripts to maintain a source checkout running in `local_workstation` mode, either in the foreground with [start.sh](start.sh) or as per-user macOS login services with [install-macos-service.py](install-macos-service.py).

## Upgrade to a release tag

```bash
deploy/local/upgrade.sh v1.97.17
```

For a custom external data directory, set `TRADING_MAX_STATE_ROOT` or pass `--state-root`:

```bash
TRADING_MAX_STATE_ROOT=/path/to/trading-max-state deploy/local/upgrade.sh v1.97.17
deploy/local/upgrade.sh --state-root /path/to/trading-max-state v1.97.17
```

Preconditions checked before stopping any service:

- clean Git checkout at the repository root with no unfinished upgrade journal
- exclusive locks on the checkout and external state directory (blocking concurrent upgrades, `start.sh`, and `install-macos-service.py install`)
- `vMAJOR.MINOR.PATCH` release tag verified against an authenticated HTTPS or SSH canonical `engramai-co/trading-max` remote, `VERSION` match, and annotated/signed tag checks when available
- no downgrade below the current checkout version or already-applied database migrations
- initialized external state directory containing `secrets/trading_max.env` in `local_workstation` mode, with no symlinks inside the state tree
- Node.js 22 LTS (`22.19` or newer for login services, or current and target `engines.node` requirements in foreground mode)
- verified process ownership (including orphaned workers with no open ports) and no port conflicts on API and Web loopback ports

For offline or air-gapped checkouts without an authenticated canonical remote, pass `--trust-local-tag` explicitly. That mode skips remote provenance checks and trusts annotated local tags in the current repository only.

Steps performed by `upgrade.sh`:

1. Takes an online pre-stop backup under `~/Backups/Trading Max/online-<timestamp>-<from>-to-<tag>` (override root with `TRADING_MAX_BACKUP_ROOT`, never a symlink). SQLite databases are opened read-only (`mode=ro`), copied with SQLite's online backup API under a bounded deadline, and verified with `PRAGMA integrity_check`.
2. Stops running `com.engram.trading-max.local.*` macOS login services or the verified foreground `start.sh` and worker processes, and waits for all writers and loopback ports to close.
3. Takes a single quiescent post-stop backup under `~/Backups/Trading Max/upgrade-<timestamp>-<from>-to-<tag>` with private `0700`/`0600` permissions, excluding transient PID and lock files, and verifies `latest.json`, snapshot manifests, and referenced objects. Backups are never deleted automatically. Do not restore `.partial-*` directories created by an interrupted backup attempt.
4. Snapshots the previous runnable `.venv`, `.next`, and helper dependencies before checkout so offline rollback does not require network package registries. Aborts and restores original services before touching the checkout if saving fails.
5. Checks out the verified commit SHA, rebuilds (`uv sync --all-packages --frozen`, `npm run oauth:install`, `npm --prefix apps/web ci --ignore-scripts --no-audit --no-fund`, `npm --prefix apps/web run build`), runs `trading-max setup`, starts services, and verifies `/ready`, a live worker PID and fresh post-start heartbeat, `/health` build metadata, `/v1/snapshots/latest`, and the web root.

If foreground `start.sh` was not running before the upgrade, `upgrade.sh` stops the temporary verification processes and confirms ports are closed after readiness passes.

If an earlier run was killed (`SIGKILL` or power loss), inspect the reported journal and run:

```bash
deploy/local/upgrade.sh --recover
```

## Rollback

### Automatic rollback vs manual state restore

`upgrade.sh` automatically switches back to the previous code and runtime and restarts the previous services only when:

- failure occurred before `trading-max setup` or service startup, or
- post-stop inspection confirms every baseline SQLite database, table content, protected state file, snapshot object, and bootstrap configuration remained backward-compatible during the failed attempt.

If `trading-max setup` failed, database migrations or schema changes ran, persistent database or snapshot data changed, a baseline database disappeared or was corrupted, or `TRADING_MAX_STATE_ROOT` state changed incompatibly:

1. `upgrade.sh` stops all API, worker, and web writers.
2. In login-service mode, `upgrade.sh` unloads and removes the LaunchAgents so an older worker never opens a migrated database.
3. `upgrade.sh` leaves the failed state directory untouched for diagnosis, exits non-zero, and prints the verified backup path and `--restore-backup` command.

### Restoring state from backup

Always set explicit `STATE_ROOT` and `BACKUP_DIR` variables before restoring:

```bash
export STATE_ROOT="/path/to/trading-max-state"
export BACKUP_DIR="/path/to/Backups/Trading Max/upgrade-<timestamp>-<from>-to-<tag>"
```

1. Stop all running processes and confirm every writer exited (including any background `worker_main`) and ports are closed.

   For login-service mode, pass `--state-root "$STATE_ROOT"`. `uninstall` checks that every installed or loaded `com.engram.trading-max.local.*` service belongs to this checkout and state directory before stopping any service or deleting any plist. Stop and resolve ownership if `uninstall` exits non-zero.

   ```bash
   uv run python deploy/local/install-macos-service.py uninstall --state-root "$STATE_ROOT"
   launchctl print "gui/$(id -u)/com.engram.trading-max.local.api"
   launchctl print "gui/$(id -u)/com.engram.trading-max.local.worker"
   launchctl print "gui/$(id -u)/com.engram.trading-max.local.web"
   ```

   For foreground `start.sh` started interactively in the current terminal, press `Ctrl-C`. If `upgrade.sh` restarted `start.sh` in the background, `Ctrl-C` in the original terminal will not reach it. Inspect the recorded PID and metadata, verify the command and state root, then send `TERM`:

   ```bash
   cat "$STATE_ROOT/runtime/start.meta"
   START_PID="$(cat "$STATE_ROOT/runtime/start.pid")"
   ps -p "$START_PID" -o pid=,ppid=,pgid=,lstart=,args=
   kill -TERM "$START_PID"
   ```

   Confirm no API, worker, or web process remains on the configured loopback ports (default `8421` and `3413`) or in the process table before restoring `$STATE_ROOT`:

   ```bash
   lsof -nP -iTCP:8421 -iTCP:3413 -sTCP:LISTEN
   pgrep -fl "services.api.trading_max_api"
   ```

2. Run the fail-fast backup restore command:

   ```bash
   deploy/local/upgrade.sh --state-root "$STATE_ROOT" --restore-backup "$BACKUP_DIR"
   ```

   `--restore-backup` accepts final post-stop backups by default and requires `--allow-online-backup` for earlier pre-stop online backups, both during an active transaction and after a transaction has finished. It requires the committed backup manifest, and refuses incomplete `.partial-*` directories, symlinked paths, mismatched transaction backups, LaunchAgents owned by another checkout, active writers, missing or corrupt databases (including secondary SQLite files, opened read-only), incompatible migrations, row or file digest mismatches against the backup manifest, and missing or corrupt snapshots. It holds a lock outside `$STATE_ROOT`, records a durable swap intent before renaming so an interrupted restore can be safely retried with the same command, preserves the failed state at `${STATE_ROOT}.before-restore-<timestamp>`, records an audit entry in `upgrade-history.jsonl`, and closes the blocked upgrade journal before removing temporary rollback evidence.

3. Start services again and verify `/ready`:

   ```bash
   uv run python deploy/local/install-macos-service.py install --state-root "$STATE_ROOT"
   # or, for foreground mode:
   TRADING_MAX_STATE_ROOT="$STATE_ROOT" deploy/local/start.sh
   ```

Broker and model credentials remain in the operating-system keychain and are unaffected by state backups or restores.

## Uninstall

Remove only this checkout's macOS login services while keeping all external account data, databases, snapshots, bootstrap configuration, backups, and keychain credentials. `uninstall` verifies checkout ownership (and `--state-root` when provided) before stopping or deleting any plist:

```bash
uv run python deploy/local/install-macos-service.py uninstall
```

For interactive foreground mode, press `Ctrl-C` in the terminal running `deploy/local/start.sh`, or verify `$STATE_ROOT/runtime/start.pid` and send `kill -TERM` when running detached.

If you want to remove the software completely after confirming services are stopped:

1. Remove the source checkout directory.
2. Archive or remove your external state directory (`~/Library/Application Support/Trading Max` or custom `TRADING_MAX_STATE_ROOT`) and `~/Backups/Trading Max` only when you no longer need the data.
3. Remove any Trading Max entries in macOS Keychain Access if you no longer want saved credentials retained.
