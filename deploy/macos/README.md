# Advanced macOS service deployment

Operator-managed, unattended macOS host profile. For ordinary local setup use [local installation](../../docs/installation/local-installation.md) and `deploy/local`.

## Services and boundaries

Three user LaunchAgents bind to loopback:

- `com.engram.trading-max-api` (`127.0.0.1:8421`) — control plane; writes jobs to `trading_max.db`.
- `com.engram.trading-max-web` (`127.0.0.1:3413`) — Next.js standalone server talking to the API server-side. Expose only the web process behind any private reverse proxy.
- `com.engram.trading-max-worker` — executes leased refresh jobs and publishes immutable snapshots.

Legacy `com.engram.trading-max-backup` (up to `1.97.15`) was removed in `1.97.16`; each deployment unloads it and deletes its plist. This profile does not create state backups (unlike `deploy/local/upgrade.sh` for local workstations). Operational monitoring is moving out of the product to a separate admin dashboard.

## Host allowlist

`deploy/macos/run-web.sh` reads `Self.DNSName` and `Self.TailscaleIPs` from `tailscale status --json` at startup. Accepted `Host` values (any port or none): `localhost`, `127.0.0.1`, `[::1]`, the host's tailnet DNS name (with or without trailing dot), its tailnet IPv4/IPv6 addresses, and comma-separated aliases in `TRADING_MAX_ALLOWED_HOSTS`. Other hosts, duplicate `Host` headers, disallowed absolute-URI authorities and `CONNECT` tunnels return HTTP `403`.

**Fail-open caveat:** automatic discovery requires `BackendState: "Running"` plus a valid `Self.DNSName`, IPv4 and IPv6 entry (with no invalid entries). If discovery fails or is incomplete, the web server logs a warning to `web.error.log` and disables the `Host` allowlist (even when `TRADING_MAX_ALLOWED_HOSTS` is set) to avoid remote lockout; `CONNECT` still always returns `403`.

## Deploy

```bash
deploy/macos/deploy.sh <40-character-main-commit-sha>
```

- Target must be reachable from freshly fetched `origin/main` (branch names and PR refs are rejected).
- Requires Node.js 22; set `TRADING_MAX_NODE_BINARY` if the host default differs. The chosen binary is retained inside the candidate release and restored on rollback.
- Override `TRADING_MAX_SERVICE_ROOT`, `TRADING_MAX_APP_ROOT` or `TRADING_MAX_STATE_ROOT` only when matching host provisioning.
- Builds in `releases/<sha>-<unique-id>` without modifying the active `app` symlink; host lock wait is capped at 30 seconds.

Cutover sequence:

1. Capture service definitions and env under `state/secrets/deployment-backups`.
2. Stop the three services (and legacy backup agent), rotate oversized LaunchAgent logs by rename, snapshot non-secret model metadata.
3. Retain the previous release and atomically switch `app` to the candidate.
4. Normalise bootstrap config (`configure-host.py --preserve-credentials`), apply additive migrations, start services and verify `/ready`, worker health and dynamic web routes.

## Configuration and schedules

Bootstrap env file (**sensitive** — mode `0600`; stricter `0400` preserved):

```text
~/Library/Application Support/Trading Max/secrets/trading_max.env
```

It stores the internal Bearer write tokens `TRADING_MAX_API_TOKEN` and matching `PORTFOLIO_BACKEND_TOKEN`, and older hosts with deferred or preserved migration may retain unmigrated provider credentials. When troubleshooting, inspect only path, permissions and needed non-sensitive fields — never print the whole file. Provider secrets belong in the login Keychain under `com.engram.trading-max.credentials`. `deploy.sh` runs `configure-host.py --preserve-credentials` without opening Keychain; credential migration requires an explicit operator run in an unlocked login session.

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

**Before deploying:** verify backward compatibility of schema migrations, configuration and model-tier settings during release acceptance before upgrading (preflight target SHA reachability with `TRADING_MAX_DEPLOY_VALIDATE_ONLY=true deploy/macos/deploy.sh <sha>`). Because this profile keeps no state backup and never rewinds the database, keep retained release directories and private configuration backups under `state/secrets/deployment-backups` until acceptance and the rollback retention period end.

Post-cutover failure restores only the retained release directory, `.venv`, web build, env, plists and prior `integration_settings` / `llm_route_policy` metadata without network downloads or rebuilds. Keychain credentials and `assistant_preferences` are untouched; account records, jobs, broker settings and applied migrations stay in place.

**GPT-6.x rollback caveat:** read-time normalisation leaves older pre-upgrade model columns unchanged, but after explicitly saving a `6.x` model in Settings, rolling back to `1.97.10` requires re-selecting the model in Settings (if both quick and complex tiers were saved as `6.x`, change both in the same save; `1.97.10` rejects changing one tier at a time with HTTP 422).

After an uncatchable interruption, recover with the retained controller and mode-`0600` record in `service-root/deployments`:

```bash
releases/<candidate>/.venv/bin/python releases/<candidate>/deploy/macos/release-manager.py \
  --recover deployments/<transaction>.json
```

Pass `TRADING_MAX_SERVICE_ROOT` and `TRADING_MAX_STATE_ROOT` if non-default. Deployments never delete old release directories; see [storage maintenance](../../docs/operations/storage-maintenance.md) for the installation census and shared dependency pool.
