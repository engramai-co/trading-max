# Privacy and local data

Trading Max is a self-hosted, single-user application. It does not operate a
Trading Max cloud account service and does not include product analytics or
advertising trackers.

## Data stored locally

The selected external state root may contain:

- broker account snapshots, positions, transactions, and derived performance;
- watchlists, research inputs, valuation assumptions, and alerts;
- immutable research and analysis artifacts;
- job state, health state, and application logs;
- a local SQLite database.

Credentials are stored separately by the operating-system credential manager.
They are not returned to the browser.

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
- The configured AI provider (such as OpenCode, DeepSeek, or OpenAI) receives
  the bounded portfolio or research context
  needed for an explicitly configured analysis route.

The fake LLM provider sends no data externally. The application does not send
the internal FastAPI token to any external provider.

Provider handling, retention, and training policies are controlled by those
providers and their terms. Users should not configure a provider unless its
terms are acceptable for their data.

## Retention, export, and deletion

Immutable snapshots and analysis artifacts are retained in the external state
root until the user removes them. Trading Max keeps no backup copies.

To delete all local product data, stop every Trading Max process, preserve any
copy you need, remove the external state root, and delete the relevant Trading
Max entries from the native credential manager. The desktop App also keeps
upgrade recovery data, including data from a failed first start, in
`workspace-recovery` inside its Application Support folder. Remove that folder
too. Releases before 1.97.16 may
also have left a `backups` directory beside the service and a `~/Backups/Trading Max`
directory. Remove those as well.

Uninstalling the macOS LaunchAgents deliberately preserves state.

## Logs and support

Application logs must not contain stored credential values. Before attaching a
log or support bundle to an issue, review it for portfolio values, account
identifiers, hostnames, filesystem paths, and provider responses. Never post a
credential or private financial snapshot to a public issue.

Security reports follow [SECURITY.md](SECURITY.md). General support follows
[SUPPORT.md](SUPPORT.md).
