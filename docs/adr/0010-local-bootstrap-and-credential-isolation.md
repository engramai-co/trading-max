# ADR-0010: Local CLI Bootstrap and Credential Namespace Isolation

## Status

Accepted

## Context

Users and local operators can initialize multiple independent Trading Max state roots via the CLI (`trading-max setup` / `init`), alongside the historical default local workstation directory. Without explicit bootstrap defaults, custom state roots would share one operating-system credential-manager namespace with the default installation, partial `.env` files could leave API and web-backend authentication mismatched or overwrite operator-configured tokens, and first-run onboarding would stall trying to enrich the entire look-through ETF constituent universe at once.

## Decision

In [`hub/backend/src/trading_max/cli.py`](../../hub/backend/src/trading_max/cli.py):

- **Credential namespace isolation** ([`_new_credential_service`](../../hub/backend/src/trading_max/cli.py#L80-L85)): Preserve `DEFAULT_CREDENTIAL_SERVICE` when the resolved `state_root` equals `default_state_root()` so the conventional local installation keeps its historical keychain entries. Assign a unique `DEFAULT_CREDENTIAL_SERVICE.<32-hex>` namespace (`secrets.token_hex(16)`) to every custom state root so independent local installations never collide in the OS credential store.
- **Shared internal token default without overwriting** ([`setup`](../../hub/backend/src/trading_max/cli.py#L114-L138)): Both the API server and web backend authenticate with one internal token. On initialization or re-run, derive `token` from an existing `TRADING_MAX_API_TOKEN`, an existing `PORTFOLIO_BACKEND_TOKEN`, or a fresh `secrets.token_urlsafe(48)` secret, and fill only missing keys via `setdefault` without modifying an explicitly configured existing value.
- **Incremental first-run security catalog budget** ([`_bootstrap_defaults`](../../hub/backend/src/trading_max/cli.py#L88-L111)): Default `TRADING_MAX_SECURITY_PROFILE_REQUEST_BUDGET` to `48` in newly written local workstation bootstrap configuration so initial onboarding finishes promptly instead of blocking on the full look-through ETF constituent universe. Subsequent refreshes reuse durable catalog records and converge through deferred constituents (see [`a-security-master-indices-and-msci-sectors.md`](0015-security-master-indices-and-msci-sectors.md)).

## Consequences

- Custom state roots remain isolated from the default workstation installation's OS credentials, while re-running `setup` preserves existing explicit `TRADING_MAX_CREDENTIAL_SERVICE` and token entries (keeping `secrets/trading_max.env` mode `0600`). The CLI creates a private temporary file with `mkstemp` before writing any bootstrap values, then replaces the file atomically.
- If an operator already configured conflicting values for `TRADING_MAX_API_TOKEN` and `PORTFOLIO_BACKEND_TOKEN`, `setup` leaves them intact rather than silently overwriting them (`doctor` flags broken internal auth separately).
- First-run workstations trade complete single-pass look-through enrichment for fast onboarding; tail ETF constituents emit deferred warnings and converge over subsequent refreshes unless the operator raises `TRADING_MAX_SECURITY_PROFILE_REQUEST_BUDGET`.
- Verified by [`hub/backend/tests/unit/test_cli.py`](../../hub/backend/tests/unit/test_cli.py) (`test_setup_creates_external_bootstrap_and_latest_schema`, `test_setup_is_idempotent_and_preserves_existing_configuration`, `test_custom_state_roots_receive_distinct_credential_namespaces`, `test_doctor_allows_the_historical_namespace_at_the_default_state_root`).
