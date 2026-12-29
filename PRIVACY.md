# Privacy and local data

Trading Max is a self-hosted, single-user application. Local use requires
no cloud account. An optional Max Connect account lets you authorise external
AI agents. Trading Max does not include product analytics or advertising trackers.

## Data stored locally

The selected external state root may contain:

- broker account snapshots, positions, transactions, and derived performance;
- watchlists, research inputs, valuation assumptions, and alerts;
- immutable research and analysis artifacts;
- job state, health state, and application logs;
- a local SQLite database.

Provider credentials are stored separately by the operating-system credential
manager. They are not returned to the browser.

With browser sessions enabled, each browser receives a 90-day HttpOnly
session cookie. The Hub
stores a token digest, session ID, client type, display label and timestamps.
Selected portfolio and research snapshots can remain in browser storage
for 24 hours. An active page clears those copies and local research drafts
when it detects revocation. Offline devices cannot receive that signal.

## Data sent to providers

Account connections and optional model routes are user-configured. Research
also uses built-in public providers when the user requests or refreshes data:

- Trading 212 receives its API credential and account-data requests;
- Yahoo-compatible market and instrument-identity providers receive ticker,
  search, identifier, or issuer queries;
- optionally enabled Alpaca receives its API credentials, US ticker symbols
  and requested time windows for US market prices and account value
  reconstruction; its market-data requests include no orders, account
  quantities or balances;
- optionally enabled EODHD receives its API key and index symbols for daily
  index history;
- public filing and issuer endpoints receive document requests, including
  SEC EDGAR and supported issuer or filing mirrors;
- server-proxied company-logo services receive a ticker or domain request;
- hosted AI providers explicitly configured on an active analysis or assistant
  route (OpenAI/ChatGPT, Anthropic, Google, assistant-only OpenRouter, or
  legacy OpenCode/DeepSeek where explicitly retained) receive the bounded
  portfolio or research context needed for that request;
- optional local loopback model servers configured for MaxAI (Ollama or
  LM Studio on `127.0.0.1` or `localhost`, with or without an API key) receive
  the bounded assistant context locally without sending it to a remote host.

The fake LLM provider sends no data externally. The application does not send
the internal FastAPI token to any external provider.

Provider handling, retention, and training policies are controlled by those
providers and their terms. Users should not configure a provider unless its
terms are acceptable for their data.

## Connected AI

Sharing starts only after you link a confirmed local workspace and approve an
agent. The Hub initiates the connection to [Max Connect](https://connect.tradingmax.engramai.co/).
Requests and replies pass through the gateway. It processes them in transit and
does not store tool arguments or portfolio answers. A linked workspace shares
security symbols, weights, returns, classifications, counts, selected event and
trade dates, and source timestamps. Even without monetary amounts, share
quantities or account identifiers, this can reveal which investments you hold.
The agent provider may retain replies under its own terms.

Max Connect stores account and device records, passkey public keys, authorisations
and OAuth records. It keeps call metadata (agent, tool, time, outcome and duration)
for 30 days. The Hub keeps its device credential in the operating-system
credential manager. It keeps up to 4,096 shared facts in the local database
for verification while the source snapshots remain available. Disconnecting
the Hub clears those local verification records.

Pause stops new calls. You can also revoke an individual agent in Max Connect.
Neither action deletes information an agent has already received.

On a managed Mac, Trading Max checks the identities in its full and live
broker snapshots locally. It binds the link to the approved accounts using
a keyed digest. The broker identifiers and the digest stay on the Mac.

## Retention, export, and deletion

Immutable snapshots and analysis artifacts are retained in the external state
root until the user removes them. Scheduled backups were removed in 1.97.16;
`deploy/local/upgrade.sh` (from 1.97.19) saves local upgrade backups under
`~/Backups/Trading Max` (or `TRADING_MAX_BACKUP_ROOT`) and does not delete them
automatically.

1. [Export](docs/installation/local-installation.md#export-and-removal) anything
   you need. Record saved research indices first. They live only in site storage.
2. If Max Connect is linked, choose **Settings → Connected AI → Disconnect**
   on the Hub machine while online. If revocation is pending, keep the workspace
   and credentials intact and retry **Disconnect** when online. Wait for
   **Not connected**. Offline erasure cannot revoke the gateway link.
3. Stop all Trading Max processes and uninstall login services. Close all
   Trading Max tabs and installed web apps on every device.
4. Clear site data in every browser profile for each address used, including
   `127.0.0.1`, `localhost`, private HTTPS hosts and different ports. Check and
   clear each Home Screen or Dock app’s storage separately. Cached portfolio
   snapshots must be younger than 24 hours to be read. No timer deletes them.
5. Follow the [workspace erase procedure](deploy/local/README.md#erase-a-workspace).
   Before deleting the state root or checkout, inspect these locations:

- the active external state root;
- any backup root configured via `TRADING_MAX_BACKUP_ROOT` as well as the
  default `~/Backups/Trading Max` (including sibling `.<backup>.manifest.json`
  files) and any pre-1.97.16 `backups` directory beside the service;
- recorded `backup_dir`, `online_backup_dir` and `preserved_failed_state` paths
  in `<state-root>/runtime/upgrade-history.jsonl`,
  `<git-dir>/trading-max-upgrade-history.jsonl` and any upgrade journal;
- sibling `<state-root>.before-restore-*` directories beside the state root
  (left after a successful `--restore-backup`, even with default paths) and any
  interrupted `<state-root>.restoring-*` staging directory;
- relevant Trading Max entries in the native credential manager;
- `workspace-recovery` inside a former desktop App's Application Support folder
  (the desktop App was retired on 5 December 2026 and kept upgrade recovery
  data there, including data from a failed first start).

Confirm individually which backup or preserved-state copy to retain or remove.

Uninstalling the macOS LaunchAgents deliberately preserves state.

## Logs and support

Application logs must not contain stored credential values. Before attaching a
log or support bundle to an issue, review it for portfolio values, account
identifiers, hostnames, filesystem paths, and provider responses. Never post a
credential or private financial snapshot to a public issue.

Security reports follow [SECURITY.md](SECURITY.md). General support follows
[SUPPORT.md](SUPPORT.md).
