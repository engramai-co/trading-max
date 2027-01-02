# Local installation and web app (PWA)

Run Trading Max locally from source and open it in a browser or as an installed web app. (The former Tauri macOS desktop App was retired on 5 December 2026 and removed from `main`; see [docs/archive/desktop-tauri.md](../archive/desktop-tauri.md).)

## Requirements

- macOS (primary supported single-user platform; Linux desktop requires a working Secret Service keyring)
- Git, Python 3.12, [uv](https://docs.astral.sh/uv/). Use Python linked to SQLite 3.51.3+ or a verified fixed backport. Check for SQLite warnings even if `doctor` passes.
- Node.js 22 LTS (`22.19` or newer — enforced by `trading-max onboard`; the login-service installer only requires 22.x; `apps/web/package.json` alone accepts `^22.12.0 || ^24.0.0 || >=26.0.0`)

## Install

```bash
git clone https://github.com/engramai-co/trading-max.git
cd trading-max
```

For a specific release, set `TARGET_TAG` to the verified tag and run `git switch --detach "refs/tags/$TARGET_TAG"`. For a custom state directory, export `TRADING_MAX_STATE_ROOT` as an absolute path outside the checkout and keep it set for every command.

Choose one setup method.

- **Configure accounts later in Settings** and [start Trading Max](#run) separately.
  ```bash
  uv run --package trading-max-backend trading-max onboard --non-interactive --skip-service
  ```
- **Interactive setup** prompts for accounts and offers to install login services on macOS (default Yes).
  ```bash
  uv run --package trading-max-backend trading-max onboard
  ```

`onboard` requires a clean checkout, installs locked Python/Node dependencies, builds the web app, creates an external state directory outside the checkout (default on macOS: `~/Library/Application Support/Trading Max`; Linux: `${XDG_DATA_HOME:-~/.local/share}/trading-max`; override with `TRADING_MAX_STATE_ROOT`), creates `secrets/trading_max.env` (mode `0600`), and leaves scheduled collection disabled initially.

Both options check the local API and may start a temporary API process. `--skip-service` skips login services. If npm lifecycle scripts are disabled globally, use `--non-interactive --skip-service` and run `npm --prefix apps/web run postbuild` before starting Trading Max. This copies static assets and installs the standalone HTTP guard.

**Treat `secrets/trading_max.env` as sensitive:** it retains `TRADING_MAX_API_TOKEN` and matching `PORTFOLIO_BACKEND_TOKEN` for the Hub, web proxy, setup and rollback (and older hosts may retain unmigrated provider credentials). Broker and model credentials entered via onboarding or Settings go to the OS credential manager, which is the only place the Hub reads them. If you previously used environment variables for Trading 212 or model keys, or shared Keychain entries for Trading 212 or DeepSeek, reconnect in **Settings** before upgrading and remove obsolete keys after verification. When troubleshooting, check only the file's path, permissions and needed non-sensitive fields — never print the whole file. Keep state, logs and credentials outside Git.

## Browser sessions

Browser sessions are off by default. When enabled, each browser registers automatically and keeps the same access on phone and desktop. To revoke a session, choose **Settings → Preferences → Registered devices → End session**. An active online page clears its cached portfolio and research data on the next session check. For a lost device, also remove it from Tailscale. A device that still has access can register again.

## Run

Default loopback addresses: web UI `http://127.0.0.1:3413`, API `http://127.0.0.1:8421`. Run **either** the foreground launcher **or** login services, not both on the same ports.

- **Foreground** (when you used `--non-interactive --skip-service` or answered **No** to login services):
  ```bash
  deploy/local/start.sh
  # Stop interactively with Ctrl-C.
  # If detached (e.g. restarted by upgrade.sh), check runtime/start.meta and send kill -TERM to runtime/start.pid.
  ```
- **Per-user macOS login services** (three LaunchAgents: `com.engram.trading-max.local.{api,worker,web}`; legacy pre-1.97.16 `backup` plist is removed automatically on install):
  ```bash
  uv run python deploy/local/install-macos-service.py install \
    --state-root "${TRADING_MAX_STATE_ROOT:-$HOME/Library/Application Support/Trading Max}"
  ```
  If interactive `onboard` already installed and started these services, do not run `deploy/local/start.sh` — open `http://127.0.0.1:3413` directly. `install` checks existing LaunchAgent ownership first and refuses to replace services registered to another checkout or state root. Logs live under `<state-root>/logs/{api,worker,web}.log` (foreground) or `~/Library/Logs/Trading Max` (login services). Ensure Node 22.19+ is visible to LaunchAgents (pass `TRADING_MAX_NODE_BINARY` if outside default `PATH`).

## Connect an AI agent

On the computer running Trading Max, finish the [first sync](#first-sync-and-local-verification)
and confirm the broker totals in Accounts & data. Keep the Hub running and online.
No additional service, open port or second set of Trading 212 keys is needed.
If a managed Mac already runs the services under `deploy/macos`, use its
[host confirmation step](../../deploy/macos/README.md#connected-ai).
Keep that installation in place.

1. Open [Settings → Connected AI](http://127.0.0.1:3413/settings?tab=connected-ai)
   and choose **Connect**. Check the code on the Max Connect page against Settings.
   Sign in or create a passkey and approve this machine. If the browser blocks the
   window, open the link shown in Settings.
2. Once connected, copy the Muse instruction or use **Copy MCP URL** in a client
   that supports Streamable HTTP and OAuth with PKCE. The endpoint is
   `https://connect.tradingmax.engramai.co/mcp`. Approve only `portfolio.read`
   for the intended client. This authorisation is separate from linking the Hub.
3. Ask “What are my three largest direct holdings by weight? Include the date
   and source links.” Open a link while signed in to check the figure. Check
   the observation date before relying on a reading. The latest published
   snapshot can be older than the connection.

**Pause** suspends sharing until **Resume**. A network interruption retries
automatically. **Manage** opens [Max Connect](https://connect.tradingmax.engramai.co/)
to revoke one agent. **Disconnect** removes this Hub. If revocation is pending,
retry Disconnect once the network is available. A replacement Hub requires new
agent consent. See [what is shared](../../PRIVACY.md#connected-ai).

## Install as a web app (PWA)

The web app manifest follows the selected interface language (`apps/web/app/manifest.webmanifest/route.ts`, `display: "standalone"`):

- **macOS (Safari 17+ / macOS 14+):** open `http://127.0.0.1:3413` (or your private HTTPS host) and choose **File → Add to Dock…**.
- **iPhone (iOS Safari 16.4+):** open your private HTTPS URL, tap **Share → Add to Home Screen**.

## Connect providers in Settings

Open **Settings** (`/settings`) — never paste API keys into chat, flags, files or logs; secrets are saved in the OS credential manager:

- **Accounts & data:**
  - If the first refresh returns 503 because the Hub cannot read account credentials, unlock the credential manager and check for an active refresh before retrying.
  - **Trading 212:** enter read-only API credentials for Invest and/or Stocks ISA, run **Test connection** and save. *(Note: the connection test does not run the strict balance reconciliation check, so it can pass even if the first sync reports a balance mismatch.)*
  - **Market data (optional Alpaca):** enter Paper/live market-data API Key ID and Secret for US IEX/SIP quotes and SIP/BOATS intraday reconstruction, then **Save and enable** ([details](../guides/data-and-metrics.md#optional-alpaca-market-data)).
  - **Index data (optional EODHD):** add an EODHD key for native daily history on TOPIX, Hang Seng TECH, CSI 300 and KOSPI 200 (20 calls/UTC day limit).
- **Model connections (optional).** With no model connected, open [Settings → Model connections](http://127.0.0.1:3413/settings?tab=models) and select **Choose a provider → OpenAI → Continue**. The terminal wizard accepts API keys for models. For [ChatGPT login](../adr/0133-python-device-login.md), choose **Keep current analysis configuration** in the wizard and finish in Settings.
  - For **ChatGPT sign-in**, choose **Sign in with ChatGPT**, copy the one-time code and select **Open OpenAI authorisation**. Keep the Settings dialog open. Enter the code only on the official OpenAI page. Return to Settings after approval. The dialog closes automatically when connected.
  - For a separately billed API connection, select **API Key**, enter the key in Settings and choose a model. Select **Test connection**, then **Save connection**. If you edit the key or model, test again before saving.
  - Anthropic and Google also use API keys. For MaxAI only, local loopback Ollama and LM Studio support optional keys. DeepSeek and OpenCode are retained for legacy compatibility only.
- Set the Hub’s daily and monthly API limits under **Settings → Model connections**. Defaults are $3 per UTC day and $30 per UTC calendar month. Zero blocks paid requests. ChatGPT sign-in and local models use no budget. Unpriced API routes are blocked.
- **MaxAI (optional):** hidden until you turn on **Show MaxAI in the interface**; configure quick/complex model tiers, privacy toggles and assistant consent.
- **Update schedule:** enable live/intraday anchors (default 600 s, 210-day retention), performance (1800 s) or research & daily reconciliation as desired.

## First sync and local verification

Operational monitoring and issue history live in the standalone Admin Dashboard (`admin/`, [ADR-0146](../adr/0146-decouple-operational-status-from-product-ui.md)) rather than the product workspace. For local installation checks:

1. Open **Settings → Accounts & data** (`/settings?tab=accounts`) and check for an active or completed initial refresh first: after installing login services, `onboard` waits for the API, a healthy worker, the web runtime heartbeat and an HTTP 200 response from the loopback web UI (using `TRADING_MAX_WEB_PORT` from `secrets/trading_max.env`, defaulting to `3413`) before reporting services running, while leaving the first sync and broker-total confirmation separate. If interactive `onboard` both connected a Trading 212 profile and installed macOS login services, it already queued `scope=all` via `/v1/jobs/refresh`. Otherwise start the first sync once from **Settings → Accounts & data → Start first sync** (or **Overview** when empty; on an empty workspace, **Update data** shows **Continue account setup**, which opens the setup view in **Settings → Accounts & data**). Keep services running until the job finishes.
2. **Configuration check** (`doctor` checks checkout, canonical remote, bootstrap env and schema, and warns if Python lacks SQLite 3.51.3+ or a verified fixed backport — not live providers or running servers; diagnostic DB copies cap WAL at 64 MiB):
   ```bash
   # Offline check:
   uv run --package trading-max-backend trading-max doctor

   # Also compare local HEAD with canonical main (runs git ls-remote; requires network):
   uv run --package trading-max-backend trading-max doctor --check-updates
   ```
3. **Runtime readiness.** Before the first snapshot, `/ready` can return HTTP 200 with `status` set to `not_ready`. After the first successful sync, verify that `status` is `ready`, `bootstrapError` is `null` and `worker.healthy` is `true`.
   ```bash
   curl -s http://127.0.0.1:8421/health
   curl -s http://127.0.0.1:8421/ready
   ```
4. **Verify workspace routes:** `/`, `/holdings`, `/analytics`, `/sectors`, `/research`, `/review`, `/settings`.
5. **Confirm real broker totals** against Trading 212 in the **Settings → Accounts & data** setup panel before treating setup as complete. A partial refresh can leave previously verified balances visible. Retry the sync until every connected account has a current balance from the same refresh.
6. **First-sync recovery:** cash-only CSV export windows may legitimately omit ticker, quantity and price columns. Deterministic CSV/auth errors stop without automatic retries; transient network errors use bounded retries. Preserve the last valid snapshot; never delete the state directory to force a refresh.

Connect each Trading 212 account only once. You can rotate keys for the same account and environment. If a refresh reports a duplicate or a changed account, the previous publication stays in place. In **Settings → Accounts & data**, disconnect the duplicate or reconnect the original account. Use a separate state directory for a different account or environment.

## Export and removal

Use the absolute path of your local state directory for `STATE_ROOT`. Export to a new private directory outside the checkout and workspace.

```bash
uv run python deploy/local/workspace.py export --state-root "$STATE_ROOT" --output "$HOME/Trading Max export"
```

The latest published snapshot supplies one `portfolio.json` and separate CSV files for accounts, holdings, individual trade fills, external cash flows, daily values and CFD events. Unpublished categories are empty. The files contain private portfolio data and exclude credentials. Keep a separate backup for restoration.

Disconnecting DeepSeek or Trading 212 in Settings also removes the matching old Keychain entries on the default installation.

If Max Connect is linked, choose **Settings → Connected AI → Disconnect** while online. If revocation is pending, keep the workspace and credentials and retry **Disconnect** when online. Wait for **Not connected** before stopping the Hub. Offline erase removes the local device credential if it can read the reference from the workspace database. Only an online disconnect can revoke the gateway link. Follow the [workspace erase procedure](../../deploy/local/README.md#erase-a-workspace) to stop services, clear browser and installed web app site data on every device and erase the workspace.

## Upgrades, rollback and uninstall

Wait for the first sync to publish a snapshot before upgrading. The upgrade script checks that the new web server can deliver a readable Overview summary before marking the upgrade complete.

Use the [target tag script](../../deploy/local/README.md) when moving from Pi login to native Python login or migrating an older bootstrap file or LaunchAgent from `TRADING_MAX_DATA_ROOT` to `TRADING_MAX_STATE_ROOT`. Otherwise use `deploy/local/upgrade.sh <vMAJOR.MINOR.PATCH>` (`v1.97.19+`) for tag-verified, locked in-place upgrades with online and quiescent backups under `~/Backups/Trading Max` (or `TRADING_MAX_BACKUP_ROOT`), automatic rollback on compatible failures, `--recover` and `--restore-backup`. Standalone scheduled backups were removed in `v1.97.16`. See [deploy/local/README.md](../../deploy/local/README.md) for the full procedure and uninstall steps (always pass `--state-root` for custom roots).

Before the next upgrade, check `<state-root>/runtime/upgrade-journal.json` for the matching `transaction_id`, `previous_commit`, `target_commit`, `updated_at` and `phase`. Keep the journal private. It contains a token. A `rolled_back` phase can also mean the upgrade stopped before checkout. Confirm the running version and [runtime readiness](#first-sync-and-local-verification) after restart. If the phase is `stopped_incompatible`, keep services stopped and follow [rollback and state restore](../../deploy/local/README.md#rollback-and-state-restore).

## Removing a former Tauri desktop App

1. Quit the App and move `Trading Max.app` to Trash.
2. Keep the user-selected desktop folders or [erase each workspace](../../deploy/local/README.md#erase-a-workspace) using its original folder and manifest.
3. To erase legacy desktop upgrade recovery files, remove `workspace-recovery/<workspace-UUID>` (and any pre-1.97.16 `repository` directory) under `~/Library/Application Support/com.engram.trading-max.desktop-preview`.
4. Delete any `com.engram.trading-max.workspace.<UUID>` items in Keychain Access if no longer needed (deleting the App does not revoke broker API keys).
