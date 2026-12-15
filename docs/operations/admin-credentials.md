# Admin read-only credentials

Each Hub maintains its own diagnostics database (`<state-root>/diagnostics.db`) and accepts at most one active Hub-local OVH read-only bearer token on `GET /admin/v1/state` and `GET /admin/v1/issues`. Product tokens (`TRADING_MAX_API_TOKEN` / `PORTFOLIO_BACKEND_TOKEN`) and browser sessions are always rejected. See [ADR-0115](../adr/0115-hub-diagnostics-and-admin-api.md).

## Commands

Specify the Hub state root with `--state-root "$STATE_ROOT"` or configure `TRADING_MAX_DATA_ROOT` / `TRADING_MAX_STATE_ROOT` consistently. The CLI shares the Hub's state-root resolver and fails if the variables disagree or if neither `--state-root` nor an environment variable is set.

### Issue or rotate a credential

Prints the bearer token once; only its salted HMAC-SHA256 hash is stored in `diagnostics.db`. Issuing without `--replace` fails if an active credential already exists on this Hub.

```bash
uv run trading-max admin-credential issue --state-root "$STATE_ROOT" --label ovh-vps
```

Pass `--replace` to revoke the existing active credential and mint a replacement atomically in one transaction:

```bash
uv run trading-max admin-credential issue --state-root "$STATE_ROOT" --label ovh-vps --replace
```

### List credentials

Displays credential IDs, status, creation/revocation timestamps and labels without secrets:

```bash
uv run trading-max admin-credential list --state-root "$STATE_ROOT"
```

### Revoke a credential

Revoke one credential by ID (or all active credentials on this Hub with `--all`):

```bash
uv run trading-max admin-credential revoke --state-root "$STATE_ROOT" --id adm_000000000000
uv run trading-max admin-credential revoke --state-root "$STATE_ROOT" --all
```

Revocation writes directly to `diagnostics.db` with `PRAGMA synchronous=FULL` without running schema migrations and takes effect immediately on the next `GET /admin/v1/*` request without restarting the Hub API. While an upgrade migration is pending on a legacy database with multiple active credentials, cold-start reads return HTTP `503` (`diagnostics_unavailable`) until migration `0002` atomically retains the newest active key and revokes older duplicates.

The existing diagnostic loop reports `disk_space_low` on `storage:filings` when recognized
disclosure cache files still exceed 64 MB after [bounded eviction](storage-maintenance.md#disclosure-cache). Missing or unsafe
observations retain the previous issue until a successful measurement.
