# Advanced macOS service deployment

Operator-managed, unattended macOS host profile. For ordinary local setup use [local installation](../../docs/installation/local-installation.md) and `deploy/local`.

## Services and boundaries

Three user LaunchAgents bind to loopback:

- `com.engram.trading-max-api` (`127.0.0.1:8421`) — control plane; writes jobs to `trading_max.db`.
- `com.engram.trading-max-web` (`127.0.0.1:3413`) — Next.js standalone server talking to the API server-side. Expose only the web process behind any private reverse proxy.
- `com.engram.trading-max-worker` — executes leased refresh jobs and publishes immutable snapshots.

Hosts upgrading from `1.97.15` or earlier must first retire `com.engram.trading-max-backup` using a release such as `1.97.16`. This profile does not create state backups (unlike `deploy/local/upgrade.sh` for local workstations). Operational monitoring is moving out of the product to a separate admin dashboard.

## Host allowlist

`deploy/macos/run-web.sh` reads `Self.DNSName` and `Self.TailscaleIPs` from `tailscale status --json` at startup. Accepted `Host` values (any port or none): `localhost`, `127.0.0.1`, `[::1]`, the host's tailnet DNS name (with or without trailing dot), its tailnet IPv4/IPv6 addresses, and comma-separated aliases in `TRADING_MAX_ALLOWED_HOSTS`. Other hosts, duplicate `Host` headers, disallowed absolute-URI authorities and `CONNECT` tunnels return HTTP `403`.

**Fail-open caveat:** automatic discovery requires `BackendState: "Running"` plus a valid `Self.DNSName`, IPv4 and IPv6 entry (with no invalid entries). If discovery fails or is incomplete, the web server logs a warning to `web.error.log`, disables the `Host` allowlist (even when `TRADING_MAX_ALLOWED_HOSTS` is set) to avoid remote lockout, and reports `host_guard: "degraded"` in `runtime/web-runtime.json` so the admin dashboard surfaces the degradation; `CONNECT` still always returns `403`.

## Connected AI

On the Mac running these services, open
[Connected AI](http://127.0.0.1:3413/settings?tab=connected-ai) directly.
The private HTTPS view cannot control sharing. Keep the existing service
profile, ports and account settings.

1. If needed, go to **Settings → Accounts & data → Update data**.
   Select **Accounts & history**, then **Start update**.
   Wait for the existing job when an update is already running.
2. Compare **Overview** with Trading 212 for each enabled account. When they
   agree, confirm the totals in **Settings → Connected AI** and choose
   **Connect**. A changed publication requires a new confirmation.
3. Follow the [device and agent approval steps](../../docs/installation/local-installation.md#connect-an-ai-agent).

This profile keeps its own onboarding rules. Linking requires a healthy worker,
a successful synced accounts or full refresh, current account histories and
matching live broker identities. Missing or conflicting identities block
sharing. A change of accounts or credentials requires disconnecting the old
link, syncing, checking the totals and approving the new link.

## Rehearse deployment account isolation

Use a disposable Mac with synthetic data, the default paths and two separate
logins. Run a trusted copy of the [offline check](../../tools/deployment_isolation.py)
in each account, substituting the same service short name both times.

```bash
python3 -I tools/deployment_isolation.py service <service-user>
python3 -I tools/deployment_isolation.py runner <service-user>
```

The first checks ownership and modes. Keep the service's `Library` and
`Services/trading-max` private (0700), with no group or other writes on parent
directories. The second checks the `tm-runner` identity, privileged groups and
directory access. Neither command opens files in those directories, contacts
a service or changes permissions. Check custom paths separately.

For a file access check, create a new marker in the synthetic state directory
as the service user. Stop if the marker already exists.

```bash
(umask 077; set -C; printf 'synthetic\n' > "$HOME/Library/Application Support/Trading Max/.deployment-isolation-canary")
```

Repeat the commands with `--check-canary` in service, runner, service order.
The service must be able to open its regular marker both times. Only a
permission denial passes the runner check. Neither account reads the contents.
Remove the marker as the service user after the rehearsal.

The [hosted rehearsal](#rehearse-on-hosted-apple-silicon) runs the same
filesystem check in an offline Linux container and on a fresh hosted Mac.
Linux uses UIDs 12001 and 12002. On macOS the job runs as the existing
non-admin identities `_www` and `daemon` with a synthetic home. It creates no
login accounts. The first identity activates a candidate directory and rolls
back the `app` link. The second must be denied access to the marker and the
link before activation, while active and after rollback. The first must
retain the same marker device and inode. Neither exercise checks login
sessions, Keychain, network access or a live deployment.

Before any authorized change to production, record the following in private.

1. Verify the runner process UID, no elevation or writable service tools, and
   denial of a synthetic state file and Keychain item readable by the service.
2. Verify the service can use both listeners while the runner cannot read
   private data or enroll on either API or web, including through the private
   proxy. A loopback bind alone is insufficient. Stop on any successful access.
3. Rehearse a [service-owned poll](../../docs/adr/0152-rollback-hold-and-smoke.md),
   compare deployed HEAD with the authorized release, force a smoke failure,
   and verify rollback, hold and explicit resume. Record SHAs and outcomes only.

## Deploy

```bash
deploy/macos/deploy.sh <40-character-main-commit-sha>
```

- Target must be reachable from freshly fetched `origin/main` (branch names and PR refs are rejected).
- Requires Node.js 22; set `TRADING_MAX_NODE_BINARY` if the host default differs. The web service runs only the binary retained inside the release, including after rollback.
- Override `TRADING_MAX_SERVICE_ROOT`, `TRADING_MAX_APP_ROOT` or `TRADING_MAX_STATE_ROOT` only when matching host provisioning.
- Builds in `releases/<sha>-<unique-id>` without modifying the active `app` symlink; host lock wait is capped at 30 seconds.

Cutover sequence:

1. Capture service definitions and env under `state/secrets/deployment-backups`.
2. Try to restrict owned product logs to at most `0600`. Stop the three services, rotate oversized LaunchAgent logs by atomic swap, then snapshot non-secret model metadata.
3. Retain the previous release and atomically switch `app` to the candidate.
4. Run `configure-host.py --preserve-credentials` to replace the legacy root key with `TRADING_MAX_STATE_ROOT` in the bootstrap file. Apply additive migrations, start services and verify `/ready`, worker health and dynamic web routes. Before recording `healthy`, run the installed smoke and, if different, the protected-main smoke staged by `deploy.sh` (ops pins main for implicit releases and the target for explicit SHAs). Either failure triggers rollback.
5. After `healthy` is recorded and before releasing `.deployment.lock`, run bounded cleanup of older release directories under `releases/` (warnings only; cleanup errors never fail or roll back the deploy).

## Configuration and schedules

Bootstrap env file (**sensitive** — mode `0600`; stricter `0400` preserved):

```text
~/Library/Application Support/Trading Max/secrets/trading_max.env
```

The file retains `TRADING_MAX_API_TOKEN` and matching `PORTFOLIO_BACKEND_TOKEN` for Hub, web proxy and rollback compatibility, and older hosts with deferred or preserved migration may retain unmigrated provider credentials. When troubleshooting, inspect only path, permissions and needed non-sensitive fields — never print the whole file. Provider secrets belong in the login Keychain under `com.engram.trading-max.credentials`. `deploy.sh` runs `configure-host.py --preserve-credentials` without opening Keychain; credential migration requires an explicit operator run in an unlocked login session.

The API and worker ignore provider keys in the environment. Reconnect via **Settings → Model connections** before upgrading an environment-only installation.

`run-web.sh` clears inherited exports before starting Node. Tailnet discovery gets only the search path and optional Tailscale binary override. The default web server requires the existing `PORTFOLIO_BACKEND_TOKEN`. Only opt-in session mode withholds both tokens from Node. The standalone wrapper keeps the state path for the runtime heartbeat and gives the app an opaque cache scope. See [device sessions](../../docs/adr/0140-device-sessions.md) for browser and Hub acceptance gates.

Before switching web modes, ensure all scheduled and release checks run from the release root with `TRADING_MAX_STATE_ROOT` set as in the release manager. The script generates a short-lived proof for its four product reads. No session is created.

Defaults written by `configure-host.py`:

- **Alert monitor:** enabled (`300` s held via `TRADING_MAX_ALERT_HELD_INTERVAL_SECONDS`, `900` s watchlist via `TRADING_MAX_ALERT_WATCHLIST_INTERVAL_SECONDS`).
- **Intraday valuation anchors:** enabled 24/7 in `Europe/London`, every `600` s, retaining `210` days (older hosts with explicit `40` or `120` retain their value; raise to `210` for the full 6M range). Disable with `TRADING_MAX_INTRADAY_ENABLED=false`. See [portfolio & broker architecture](../../docs/architecture/portfolio-and-broker.md).
- **Sector monitor:** refreshes `state/sectors/` when research automation is enabled (10–30 min slots while open, settling 30 min after close; pauses 30 min on rate limit). Disable with `TRADING_MAX_SECTOR_MONITOR_ENABLED=false`.
- **LLM default:** `TRADING_MAX_LLM_PROVIDER=fake` initially so smoke tests run without keys. Connect OpenAI (ChatGPT device-code login or API key), Anthropic or Google in **Settings → Model connections** (DeepSeek/OpenCode remain compatible only for historical records). Do not copy rotating ChatGPT OAuth refresh tokens across hosts.
- **Historical CFDs:** imported once as a realised-cash proxy for household net worth; excluded from Invest/ISA strategy risk metrics.

## Logging, rotation and secrets permissions

Services write directly to LaunchAgent files (`O_APPEND`, no pipe wrapper); follow across deploys with `tail -F`:

- **Structured rotating JSONL** (`~/Library/Logs/Trading Max` or `TRADING_MAX_LOG_DIR`): `trading-max-api.jsonl` and `trading-max-worker.jsonl` (`16 MiB` × `5` archives, default `INFO` via `TRADING_MAX_LOG_LEVEL`).
- **LaunchAgent stdout/stderr** (`~/Library/Logs/Trading Max`): `{api,web,worker}.log` and `{api,web,worker}.error.log`. Stderr emits `WARNING+` for app logs (`TRADING_MAX_STDERR_LOG_LEVEL`) and `ERROR+` for all loggers; noisy third-party loggers (`yfinance`, `pypdf`, `urllib3`, `curl_cffi`, `httpx`, `httpcore`) stay suppressed below `ERROR` on stderr unless `TRADING_MAX_STDERR_PROVIDER_LOGS=true`.
- **Deploy-time rename-only rotation:** between `stop()` and `start()` (never during `rollback()`), `release-manager.py` validates plist `StandardOutPath`/`StandardErrorPath` targets without following symlinks (excluding `state/secrets` aliases and colliding `.1`..`.N` slots). Files exceeding `TRADING_MAX_LOG_ROTATE_BYTES` (default `16 MiB`) are atomically swapped (`renameatx_np` `RENAME_SWAP`) with a fresh empty file of the same mode and shifted up to `TRADING_MAX_LOG_ROTATE_KEEP` (default `3`, max `10`), with no truncation or compression. Rotation errors log warnings and do not abort deploy.
- **Secrets permissions:** pre-cutover checks abort on symlinked/unreadable `state/secrets`, `deployment-backups` or `trading_max.env`. Best-effort tightening clamps newly created/accessible `state/secrets` dirs to `0700` and regular files to `<= 0600` (preserving `0400`/`0000`) before `stop()`.

See [log redaction](../../docs/operations/logging-redaction.md) for the redaction contract and `0600` log rules.

## Rollback and recovery

- After a successful automatic rollback, `deploy.sh` exits with **80**. Ops skips automatic retries of that SHA and runs the restored version's smoke. A new release is eligible immediately. Manually dispatch **Deploy Trading Max** with the failed SHA in `ref` to retry it.
- An explicit downgrade holds all implicit upgrades. After direct `--recover`, establish the same hold before the next poll by manually dispatching **Deploy Trading Max** with **hold** checked and the restored full SHA in **ref**. This works before the next tag exists. To resume, check only **resume** and leave **ref** empty. See [ADR-0152](../../docs/adr/0152-rollback-hold-and-smoke.md).

**Before deploying:** verify backward compatibility of schema migrations, configuration and model-tier settings during release acceptance before upgrading (preflight target SHA reachability with `TRADING_MAX_DEPLOY_VALIDATE_ONLY=true deploy/macos/deploy.sh <sha>`). Because this profile keeps no state backup and never rewinds the database, keep retained release directories and private configuration backups under `state/secrets/deployment-backups` until acceptance and the rollback retention period end.

Post-cutover failure restores only the retained release directory, `.venv`, web build, env, plists and prior `integration_settings` / `llm_route_policy` metadata without network downloads or rebuilds. Keychain credentials and `assistant_preferences` are untouched; account records, jobs, broker settings and applied migrations stay in place.

**GPT-6.x rollback caveat:** read-time normalisation leaves older pre-upgrade model columns unchanged, but after explicitly saving a `6.x` model in Settings, rolling back to `1.97.10` requires re-selecting the model in Settings (if both quick and complex tiers were saved as `6.x`, change both in the same save; `1.97.10` rejects changing one tier at a time with HTTP 422).

After an uncatchable interruption, recover with the mode-`0600` record in `service-root/deployments` using the current controller under `app`:

```bash
app/.venv/bin/python app/deploy/macos/release-manager.py \
  --recover deployments/<transaction>.json
```

On `ENOSPC`, check the reported phase and journal. Services stay up if writing `stopping` fails. If only the final `healthy` write fails, the accepted release keeps serving and the journal stays at `checking`. During cutover, rollback uses a pre-created link and keeps the last valid journal if a write fails. If even replacing the link runs out of space, the controller removes the candidate symlink. When recovery is requested, free space without deleting either runtime or the configuration backup, then run `--recover` with the interrupted candidate's controller, even if `app` is missing or already points back to the old release.

If cutover was interrupted before `app` switched (for example during `stopping` or `activating`, including first-time directory conversion), run the interrupted deployment's new candidate controller (`releases/<interrupted-candidate>/.venv/bin/python releases/<interrupted-candidate>/deploy/macos/release-manager.py --recover deployments/<transaction>.json`). Always invoke a controller that includes the current-target `--recover` guard—never an older historical release's `release-manager.py`.

Pass `TRADING_MAX_SERVICE_ROOT` and `TRADING_MAX_STATE_ROOT` if non-default. `--recover` and `deployments/` scanning accept only regular deployer transaction files (`<12-hex>-<8-chars>.json`, checked with `lstat` before reading) whose filename stem matches `candidate` and whose `phase` is a known deployer phase; other JSON files in `deployments/` are ignored during scanning and rejected by `--recover`. `--recover` only permits restoring the **current rollback target** (or restoring services in place if a first-time directory conversion stopped before renaming `app`). A completed rollback (`rolled-back`) is terminal, so older records cannot be chained for multi-hop rollback. Records with phase `preflight-backup` or a retired `backup` service are ineligible for recovery. Missing targets or non-regular, unreadable, corrupt, mismatched, or unknown-phase deployer transaction records are rejected before stopping services (reporting the offending filename).

## Release retention and cleanup

`releases/` is owned exclusively by `release-manager.py`. Do not place local edits, working checkouts, notes, or manual backups inside `releases/`.

- **Timing and failure isolation:** runs at the end of a healthy deploy inside `.deployment.lock`, after health and smoke checks pass and `healthy` is written. Any cleanup error logs a warning and never changes the deploy outcome or triggers rollback.
- **Retention:** inspects only direct children of `releases/` that are real directories (`lstat`, never symlinks) matching release directory names (`<12-hex>-<8-chars>` or `previous-<12-hex>-<8-chars>`). Always preserves the directory resolved by `app`, the current rollback target, and the newest `10` release directories by creation time (`st_birthtime`, falling back to `st_mtime`).
- **Staged deletion and resume:** at the start of every cleanup pass, pre-existing real `releases/.trash-*` directories are removed first to finish any interrupted removal. Each remaining eligible candidate (oldest first) is checked with `git -C <dir> status --porcelain`; non-empty output or a Git error skips it with a warning. Clean candidates are atomically renamed to `releases/.trash-<name>` and removed via a short-lived `shutil.rmtree` child process bounded by the remaining budget (never following symlinks inside the tree); if a removal times out, the child is terminated and the `.trash-*` directory stays for the next deploy.
- **Per-deploy bounds:** counts **successful deletions only** up to `TRADING_MAX_RELEASE_CLEANUP_MAX_DELETE` per deploy (default `20`), within a wall-clock budget of `TRADING_MAX_RELEASE_CLEANUP_BUDGET_SECONDS` seconds (default `60`) and a per-pass failure cap (`10`) to prevent spinning on systemic errors. The deadline is also checked during the initial `releases/` scan; if scanning does not finish within the budget, cleanup ends the pass without deleting anything so the next deploy can retry. Failed staged removals log a warning and cleanup continues to subsequent items; remaining eligible directories are deferred to subsequent deploys.

See [storage maintenance](../../docs/operations/storage-maintenance.md) for the installation census and shared dependency pool, and [ADR-0118](../../docs/adr/0118-macos-release-directory-cleanup.md) for the retention contract and threat model.

## Compare a staged runtime offline

Use the [manifest tool](../../tools/runtime_manifest.py) only in an isolated
rehearsal. Keep the candidate read-only. Supply the approved tag, its full
commit and an immutable published GitHub Release JSON response independently.
The response must include SHA-256 digests for all three public source assets.

For tag `vX.Y.Z`, stage `trading-max-vX.Y.Z-macos-arm64.tar.gz` and
`trading-max-vX.Y.Z-macos-arm64.spdx.json`. The tar root must contain
`VERSION`, the release manager's `.build-info.json`, and regular files at
`.node-runtime/node`, `.venv/bin/python` and `apps/web/.next/standalone/server.js`.
Use the trusted checkout to record a baseline from the original build and
compare the transferred files with it.

```bash
python3.12 -m tools.runtime_manifest "$build" --tag "$tag" --commit "$commit" --release "$snapshot" > "$manifest"
python3.12 -m tools.runtime_manifest "$candidate" --tag "$tag" --commit "$commit" --release "$snapshot" --check "$manifest"
```

Keep both evidence files outside the package directories. A match binds the
build stamp, source release, archive and inventory bytes. It cannot establish
signer identity, native architecture, inventory coverage or safe extraction.
This check never installs a package or authorizes deployment.

## Rehearse on hosted Apple silicon

After the [manual workflow](../../.github/workflows/runtime-rehearsal.yml)
lands on protected `main`, run `gh workflow run runtime-rehearsal.yml --ref main`.
It selects the tag from `VERSION`. Missing immutable release evidence or
source provenance from the regular main publisher stops the run. Do not
change repository settings to make the rehearsal pass.

Two fresh Macs build and check a one-day Actions artifact. The second Mac
compares its manifest with a fresh release response, tests an altered archive,
checks arm64 library loads and loads Python and Node modules from a new path.
The check distinguishes a library's own install name from the dependencies
it loads, including when the library is packaged as a Python extension.
It starts no services. Deployment and rollback stay unchanged.

Signing defaults to off. Adding `-f attest=true` permanently records a
[public attestation](https://docs.github.com/en/actions/concepts/security/artifact-attestations)
for the rehearsal manifest. Only the separate signer has OIDC and attestation
write permissions. Its [verification](https://cli.github.com/manual/gh_attestation_verify)
binds the protected main workflow SHA. The manifest binds the published source
commit, which can be older. The signer also tests a different workflow name
and changed manifest bytes.
