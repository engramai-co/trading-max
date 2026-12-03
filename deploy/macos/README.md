# Advanced macOS service deployment

> **Not the first-run installer.** This profile is for an operator-managed,
> unattended macOS host. New users and coding agents should use
> `uv run --package trading-max-backend trading-max onboard` and `deploy/local` instead.

Trading Max runs as four user LaunchAgents:

- `com.engram.trading-max-api` on `127.0.0.1:8421`
- `com.engram.trading-max-web` on `127.0.0.1:3413`
- `com.engram.trading-max-worker` for durable refresh jobs
- `com.engram.trading-max-backup` for daily recovery and 15-minute pending-work retries

The web process talks to the API server-side. If an operator adds a private
reverse proxy, it must expose only the web process so API credentials never
reach the browser.

## Host allowlist and DNS rebinding protection

At startup, `deploy/macos/run-web.sh` reads the host's own Tailscale DNS name
and IPv4/IPv6 addresses (`Self.DNSName` and `Self.TailscaleIPs`) from
`tailscale status --json` and passes them to the Next.js standalone server.
Requests are accepted only for:

- `localhost`, `127.0.0.1`, and `[::1]` (any port or none);
- the host's tailnet DNS name (with or without a trailing dot, any port or none);
- the host's tailnet IPv4 and IPv6 addresses (any port or none);
- optional extra hosts listed in `TRADING_MAX_ALLOWED_HOSTS` (comma-separated).

Requests with any other `Host`, duplicate `Host`, disallowed absolute-URI
authority, or `CONNECT` tunnel requests receive HTTP `403` before any page or
API proxy runs.

Automatic discovery is treated as complete only when `tailscale status --json`
reports `BackendState: "Running"` and `Self.DNSName`, at least one valid IPv4
address, and at least one valid IPv6 address in `Self.TailscaleIPs` are all
present and valid (with no invalid entries).

**Fail-open trade-off:** if automatic discovery fails, Tailscale is not
`Running` (for example unavailable, stopped, or still starting), or the
discovered identity is incomplete or invalid (for example DNS only, IPs only,
or missing IPv4 or IPv6), the web server logs a warning to `web.error.log` and
disables the Host allowlist check (allowing all hosts) rather than risking
locking out remote tailnet access. This fail-open rule applies regardless of
whether `TRADING_MAX_ALLOWED_HOSTS` is configured: `TRADING_MAX_ALLOWED_HOSTS`
only appends extra aliases when complete Tailnet discovery is active. `CONNECT`
requests still always receive `403` without creating a tunnel.

The only supported automation boundary is:

```bash
deploy/macos/deploy.sh <40-character-main-commit-sha>
```

The target must already be reachable from the freshly fetched `origin/main`.
Builds require Node.js 22. Set `TRADING_MAX_NODE_BINARY` to an existing Node 22
executable when the host default differs. The deployer retains that executable
inside the candidate release and uses it for both the build and web service;
it does not replace the host's global Node installation. Rollback restores the
previous release's runtime choice along with its service definitions.

Branch names, pull-request refs, and unrelated commits fail before the running
release is changed. Override `TRADING_MAX_SERVICE_ROOT`,
`TRADING_MAX_APP_ROOT`, or `TRADING_MAX_STATE_ROOT` only when the host was
provisioned with matching paths.

The API is the control plane: it writes refresh requests to `trading_max.db` and
returns immediately. The worker LaunchAgent claims jobs with a lease, executes
typed application stages, publishes the immutable snapshot, and can be
restarted without losing the queue.

The environment file belongs at:

```text
~/Library/Application Support/Trading Max/secrets/trading_max.env
```

The host configurator enables the lightweight alert monitor by default:
held positions refresh every 300 seconds and the remaining watchlist every
900 seconds. Override `TRADING_MAX_ALERT_HELD_INTERVAL_SECONDS` or
`TRADING_MAX_ALERT_WATCHLIST_INTERVAL_SECONDS` in the environment file when a
different cadence is needed.

It also enables broker-value intraday anchors around the clock, seven days a
week in Europe/London. One idempotent slot runs every 600 seconds and retains 210 days
in `account/nav/intraday_anchors.json`. This path only reads live account
values; it does not request Trading 212 history exports or run research/LLM
stages. Unified history supports cash-flow-aware money P&L when reconciled
evidence covers the interval; it does not certify intraday TWR. Older hosts may explicitly retain 40 or 120 days: raise retention to 210 days
to cover the full six-month view. Existing explicit settings survive upgrades.
A subsequent accounts refresh reconstructs the additional period where historical
prices are available; daily-only history stays daily and broker gaps stay gaps. See
[valuation history](../../docs/architecture/unified-nav-history.md). Disable collection with
`TRADING_MAX_INTRADAY_ENABLED=false`.

While research automatic updates are on, the API also refreshes the Sectors
boards in 10-minute slots from each market's open until 30 minutes after its
close (never during the Hong Kong lunch break), then settles them on official
closes. Each refresh reads cached iShares holdings files and requests Yahoo
prices in batches of twenty symbols; a rate limit pauses sector refreshes for
30 minutes. Boards are stored under `state/sectors/` in the state root. Disable
the sector monitor with `TRADING_MAX_SECTOR_MONITOR_ENABLED=false`.

It must be mode `0600` (stricter `0400` permissions are also preserved). Snapshots,
artifacts, the SQLite queue, and broker raw state live below the configured state
root; logs live in `~/Library/Logs/Trading Max`.

## Operator logging, rotation and secrets layout

Services write directly to their LaunchAgent paths (`launchd` opens
`StandardOutPath` and `StandardErrorPath` with `O_APPEND`) without an
intermediate log wrapper, avoiding pipe-buffer backpressure or wrapper signal
interference while application and LaunchAgent log writes remain synchronous
disk I/O:

- **Structured rotating JSONL** (`~/Library/Logs/Trading Max`, or
  `TRADING_MAX_LOG_DIR`):
  - `trading-max-api.jsonl` and `trading-max-worker.jsonl` (`16 MiB` × `5`
    archives each, `INFO` and above by default via `TRADING_MAX_LOG_LEVEL`).
- **LaunchAgent stdout/stderr logs** (`~/Library/Logs/Trading Max`):
  - `api.log`, `api.error.log`, `web.log`, `web.error.log`, `worker.log`,
    `worker.error.log`, `backup.log`, `backup.error.log`.
  - API and worker stderr handlers emit `WARNING` and above from the application
    by default (`TRADING_MAX_STDERR_LOG_LEVEL`), and always emit `ERROR` and
    `CRITICAL` records (including exception tracebacks) from any logger
    including third-party providers. Noisy third-party provider messages below
    `ERROR` (`yfinance`, `pypdf`, `urllib3`, `curl_cffi`, `httpx`, `httpcore`)
    are suppressed from stderr by default while remaining in the structured
    JSONL logs (`TRADING_MAX_STDERR_PROVIDER_LOGS=true` re-enables them on
    stderr).
  - Background backup progress is written to `backups/repository/background-status.json`;
    `/ready` exposes the `backupFreshness` status summary (freshness state, age,
    and latest error summary) derived from that file. Routine progress lines
    stay out of `backup.error.log` by default
    (`TRADING_MAX_BACKUP_STDERR_PROGRESS=true` or `--progress-stderr` re-enables
    stderr progress when debugging).
- **Deploy-time rename-only log rotation**:
  - Before `stop()`, `release-manager.py` reads and validates the exact absolute
    `StandardOutPath` and `StandardErrorPath` entries recorded in the
    installed LaunchAgent plists (`~/Library/LaunchAgents/com.engram.trading-max-*.plist`),
    independent of `TRADING_MAX_LOG_DIR` (which continues to apply only to
    structured rotating JSONL logs), verifies parent directory ownership and
    identity via `O_DIRECTORY|O_NOFOLLOW` + `fstat` (excluding `state/secrets`
    across path and case aliases), rejects colliding plans where an active
    log path matches any numbered slot `.1`..`.N` (including directory and case
    aliases), and validates `TRADING_MAX_LOG_ROTATE_BYTES` (default `16 MiB`)
    and `TRADING_MAX_LOG_ROTATE_KEEP` (default `3`, capped at the documented
    maximum `MAX_LOG_ROTATE_KEEP = 10`, falling back to `3` with a warning when
    out of range).
  - Only in the `release-manager.py` deploy path between `stop()` and `start()`
    (never during `rollback()`), rotation opens each pre-verified parent
    directory once with `O_DIRECTORY|O_NOFOLLOW`, confirms via `fstat` that
    its `(st_dev, st_ino)` matches the preflight plan, and executes a constant
    number of `dir_fd`-relative metadata operations on those targets.
  - Before touching any generation, the active file and every existing numbered
    slot `.1`..`.N` across the whole plan are inspected via `fstatat` through
    the validated `dir_fd` without following symlinks or opening any existing
    log or archive (requiring a regular file owned by the service user, never a
    symlink or FIFO, and rejecting both sides before any modification if any
    numbered slot shares a name alias or inode with an active log). On any
    active-file, slot-collision, or numbered-slot anomaly, rotation skips the
    affected log(s) with a warning before deleting or renaming anything.
  - When a file's size exceeds the threshold (`16 MiB` by default), rotation
    verifies that the parent directory's filesystem supports atomic same-directory
    exchange (`renameatx_np` with `RENAME_SWAP`, skipping that log with a warning
    if unsupported), then stages and verifies an empty replacement file under
    one deterministic temporary name per planned log inside `dir_fd` with
    `O_CREAT|O_EXCL|O_NOFOLLOW` and the rotated file's mode (`0600`, etc.); if
    creating or enforcing mode on the replacement fails, rotation removes only
    that verified empty placeholder and preserves the original active inode and
    all generations. Once staged, rotation blocks `SIGTERM`/`SIGINT` across the
    brief swap-and-shift window and performs one atomic
    `renameatx_np(..., RENAME_SWAP)` exchange between `name` and the
    deterministic temporary placeholder relative to `dir_fd` before touching any
    generation. If the swap fails or is interrupted before committing, cleanup
    verifies both names by inode through `dir_fd`, removes only the empty
    placeholder, and leaves the active file and all `.1`..`.N` generations
    untouched. Only after the swap succeeds does rotation drop the oldest
    generation when full, shift `name.(i)` to `name.(i+1)`, and rename the
    temporary name (now holding the old active log) to `name.1`. Cleanup on any
    error or signal never deletes a temporary file holding log data, and a
    subsequent run checks only those fixed per-log temporary names through the
    bound `dir_fd` without enumerating the log directory—converging any
    leftover data-holding temporary file into `.1`..`.N` while keeping
    stop-window work bounded by the fixed plan size regardless of unrelated
    files. No file reading, compression, or truncation runs.
  - Renaming is lossless even if an existing writer (such as a running backup)
    still holds the file open: that writer continues appending into the
    renamed `name.1` inode without data loss, while `launchd` opens the
    recreated `name` inode when starting services at `start()`. Any rotation
    error is logged with its reason and deployment continues. Unrecognized
    files in `~/Library/Logs/Trading Max` are never modified or deleted. Use
    `tail -F` when following LaunchAgent logs across deployments.
- **Secrets validation and permissions**:
  - Before stopping services, `release-manager.py` verifies without following
    symlinks that `state/secrets`, `state/secrets/deployment-backups`, and any
    active `trading_max.env` have valid types, ownership, and readability. An
    unreadable or symlinked active config aborts before cutover.
  - `configure-host.py` replaces `trading_max.env` atomically within
    `state/secrets`, refusing symlinks and preserving a stricter `0400` mode
    (logging a warning without failing if an existing directory rejects mode
    updates).
  - Best-effort `tighten_secrets_permissions` runs only before `stop()` (never
    between `stop()` and `start()` or retried after services stop during
    rollback): it enforces `0700` on newly created or accessible `state/secrets`
    directories and clamps regular files to at most `0600`, keeping stricter
    modes (`0400`, `0000`), skipping symlinks, and logging a warning on any
    permission or traversal error without blocking deploy or rollback.

`configure-host.py` creates this file with a stable internal API token and the
production paths. Deployment uses `--preserve-credentials`: it normalizes
bootstrap paths without opening the Keychain or migrating credentials. Credential
migration remains an explicit operator action from an unlocked login session.

LLM analysis initially runs with `TRADING_MAX_LLM_PROVIDER=fake`, so the complete
nightly/on-demand pipeline can be smoke-tested before any external credential
exists. Provider secrets are configured from the Settings page or the host
configurator and stored in the operating-system credential store; they must
never be committed or exposed to browser JavaScript.

Use Settings → Models to connect OpenAI through ChatGPT sign-in or a separate
API key, or select Anthropic or Google. The durable route policy controls the
actual workload route. DeepSeek/OpenCode remain compatible with historical
records but are retired from new connections and disabled by the upgrade.

Credentials live in the login Keychain under
`com.engram.trading-max.credentials`; the environment file contains only
non-secret bootstrap configuration. ChatGPT authorization runs on the Mac mini:
complete its device-code link in your browser. Tokens remain in the server's
Keychain and Pi handles refresh. A separate local installation needs its own
authorization; do not copy rotating refresh tokens between active hosts.

Historical CFD records are imported once into the external state root by the
approved migration procedure. They remain a clearly labelled realized-cash
proxy for household net-worth history and never enter Invest/ISA portfolio or
strategy risk metrics.

## Isolated upgrades and recovery

The deploy script validates an exact protected-main commit, then builds Python
and the web app in a new `releases/<sha>-<unique-id>` directory. The active
`app` directory is untouched during dependency installation and compilation.
A host lock rejects concurrent deployments. After a successful build:

1. Capture an independent pre-migration checkpoint while the current application
   stays available, including SQLite WAL and the pinned current snapshot. Queue
   full archival separately. Capture the existing service definitions
   and bootstrap env in `state/secrets/deployment-backups`.
2. Stop the existing services, including scheduled backup, and wait for their
   processes to exit. Rotate oversized LaunchAgent logs by rename, then capture
   the non-secret model configuration for rollback. Backup compression no
   longer extends this downtime.
3. Retain the complete previous release and atomically point `app` at the new
   directory. The first upgrade converts the original directory to this layout.
4. Normalize bootstrap configuration, apply additive migrations, start the
   existing services, and check readiness, worker and dynamic web routes.
5. Kick the existing low-priority backup LaunchAgent, without waiting for history
   archival. It resumes queued checkpoints, verifies all physical bytes and
   dependencies, then publishes complete recovery points. Its durable status
   distinguishes queued checkpoints from verified backups; see
   [background recovery](../../docs/architecture/background-recovery.md).

Background maintenance yields to deployment requests at safe file boundaries.
The host lock wait is bounded to 30 seconds, and an unsuccessful background
launch leaves a durable queue item for the next 15-minute retry.

A failure after cutover starts restores the retained application, its installed
Python dependencies, web build, env, service definitions and prior integration
and synthesis route-policy metadata. Keychain credentials are not exported or
changed, and the assistant settings table (`assistant_preferences`) is never
modified by deploy or rollback (so assistant provider switches, consent
revocations, and unrelated toggles remain intact). Rollback never
requires a package download or rebuild. It does not restore the database:
account records, jobs, broker settings and compatible migrations remain intact;
only the pre-upgrade `integration_settings` and `llm_route_policy` metadata are
restored. Read-time normalization and unrelated Settings saves leave existing
pre-upgrade `GPT-5.6` columns unchanged; however, **after explicitly selecting a
`6.x` model in Settings, a rollback to `1.97.10` needs the model re-selected in
Settings.** If both the quick and the complex tier were saved as `6.x`, change
both tiers in the same Settings save; changing one tier at a time is rejected
with 422 by `1.97.10`. Release acceptance must verify backward compatibility before
upgrading. General state restore is a separate operation; see
[backup/restore](../../docs/archive/onboarding/local-installation.md#backup-and-recovery).

Deployment records are mode `0600` in `service-root/deployments`. After an
uncatchable interruption, recover with the retained controller and the exact
record path (stop other deployment attempts first):

```bash
releases/<candidate>/.venv/bin/python releases/<candidate>/deploy/macos/release-manager.py \
  --recover deployments/<transaction>.json
```

Use the configured `TRADING_MAX_SERVICE_ROOT` and `TRADING_MAX_STATE_ROOT` when
the host uses non-default locations. Recovery restores existing services;
it never configures network exposure. Keep retained runtimes and private
configuration backups until acceptance and the rollback retention period end.
No release-directory deletion runs during deployment. See
[storage maintenance](../../docs/operations/storage-maintenance.md) for the
separate, bounded cleanup procedure and recovery-copy retention policy.
