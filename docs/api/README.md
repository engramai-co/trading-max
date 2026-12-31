# API and contracts

[`contracts/openapi.json`](../../contracts/openapi.json) is the authoritative HTTP contract. Local endpoints: `http://127.0.0.1:8421/docs` and `http://127.0.0.1:8421/openapi.json`. Do not maintain a second handwritten endpoint inventory; CI rejects drift between backend models, OpenAPI JSON and frontend TypeScript types.

## CORS and origins

In production mode, requests with a disallowed `Origin` are rejected. `TRADING_MAX_ALLOWED_ORIGINS` configures the comma-separated allowlist (`.env.example` sets `http://127.0.0.1:3413,http://localhost:3413`). When unset or empty, the API defaults to `http://127.0.0.1:3412` and `http://localhost:3412` for legacy local setups. The Next.js web app proxies requests server-side and does not rely on CORS.

## Route groups

| Prefix | Purpose |
|---|---|
| `/health`, `/ready` | JSON health and runtime readiness (HTTP 200 alone is not readiness) |
| `/admin/v1/state`, `/admin/v1/issues` | Read-only Hub diagnostic state snapshot and cursor-paginated issue history (OVH admin credential only; see [admin credentials](../operations/admin-credentials.md)) |
| `/v1/dashboard` | Legacy compatibility aggregate plus `/lens/{view}` (pass `detail=summary`), `/history`, `/etfs` and `/etfs/{isin}` |
| `/v2/dashboard/lens/{view}` | Current dashboard views with optional holding weights |
| `/v1/research`, `/v2/research` | Instrument directory, ticker shell, lenses, prices, history, estimate history, citations, drafting, events, journal and family-aware v2 valuation preview/maintenance |
| `/v1/indices`, `/v1/sectors`, `/v1/securities` | Market index catalog/quotes/history/context/research, global contribution/sectors, regional sector boards and security search |
| `/v1/watchlist` | Local ticker collection, reorder and per-ticker refresh |
| `/v1/assistant` | MaxAI chat streaming (`POST /v1/assistant/chat?format=prose\|references`), conversations and role readings |
| `/v1/analysis` | Optional typed LLM synthesis runs and immutable outputs |
| `/v1/valuation` | Versioned DCF assumptions, history and local new-evidence notices |
| `/v1/jobs`, `/v1/job-history`, `/v1/refresh-state`, `/v1/refresh-attention` | Durable job admission, status, logs, outcomes, cancellation and schedule/attention state |
| `/v1/snapshots`, `/v1/artifacts` | Immutable manifests, artifact downloads, insights and events |
| `/v1/alerts` | Alert monitor status and manual refresh |
| `/v1/imports` | Historical Trading 212 CFD export import |
| `/v1/profile`, `/v1/settings`, `/v1/local-workspace` | User preferences, integration credentials/tests, model route policy, assistant config and local workspace status/confirmation |

Use `/v2/dashboard/lens/{view}` to see current holdings. An absent `allocationPct` means the portfolio weight is unavailable. The v1 dashboard, overview, positions and look-through views replay the latest retained aligned snapshot when numeric weights are unavailable. Each investment account must match by profile, broker environment and account ID. They return 503 without one. A pinned v1 positions request never changes snapshots and returns 404 if the requested weights are unavailable.

Pass `detail=summary` on dashboard lenses unless you need embedded history (`detail=full` embeds complete NAV and intraday history and can reach ~15 MB on long-running installs). Read pinned chart history from `/v1/dashboard/history` using the lens's `runId`; see [on-demand portfolio history](../architecture/interface-and-ui.md#on-demand-portfolio-history).

Both lens versions and the full dashboard return `null` for unavailable diluted cost and FX observations. NAV rows in dashboard, lens and history responses keep required keys such as `total` and `isaTwr` with `null` for unavailable or out-of-scope values. An absent `intraday` means a daily point. The [nightly scan](../../hub/api/tests/nightly_openapi.py) validates successful JSON responses against the published schema.

`/health` and `/ready` can return HTTP 200 with `degraded` or `not_ready`. Readiness requires a published snapshot, no `bootstrapError` and a healthy worker (main and `-live` lanes). It does not prove broker totals were reconciled by the user. `trading-max doctor` checks source, bootstrap and schema offline without querying these routes.

## Holding attribution migration

Regenerate clients from [OpenAPI](../../contracts/openapi.json) and remove reads of `HistorySnapshot.unavailableDays` and `FXSplit.unavailable_days`. [Ledger replay](../adr/0141-historical-holding-attribution.md) no longer produces a list of missing days.

- On `/v1/dashboard/history`, read `rangeAttribution.accounts` for `invest`, `isa` and `total` outside the `1D` and `1W` ranges. Treat a missing account or missing attribution as unavailable.
- On `/v1/snapshots/{run_id}/insights/holding-fx`, check `status` and `quality.issues` before using `data.items` and `data.accounts`. A `partial` result can include GBP contributions without separate price and FX effects. When `data` is `null`, check `quality.reason_code`.

You can still read retained snapshots without republishing them. If a snapshot lacks a securities replay, its NAV history remains available. A long-period holding query can return `position_attribution_unavailable` even when the chart shows balances.

## Write authorisation

Mutating routes require the server-side write token generated at setup (`production` mode enforces it alongside loopback binding, allowed origins, Fetch Metadata, request-size limits and rate limits). Browsers send writes through the Next.js server proxy; the token never reaches client JavaScript. Integration credentials are tested before saving and stored in the OS credential manager; responses return metadata only, never secrets.

## Data and error semantics

- CFD CSV imports accept decimal points and optional thousands separators, for example `12.50` and `"1,250.00"`. Invalid grouping such as `"12,50"` returns HTTP 422 with the row and column before any file or manifest changes.
- If an older import contains invalid separators, its status warnings identify the file, row and field. Re-upload each affected CSV in full, keeping the headers, row order and other cells unchanged. For example, replace `"12,50"` with `12.50`. Refresh after the last correction. The original files remain private and intact. Retiring the account changes reminders only.
- Snapshot reads return the last fully published immutable run; missing required data returns a typed error, never a fabricated zero.
- Accepted refresh and analysis requests return durable job/run IDs. A failed stage records stage, timing, return code and redacted diagnostics while keeping the previous valid snapshot.
- Research responses include provenance and freshness; detail reads pin to the loaded context revision so quotes, statements and saved models are not mixed.
- Requested range, effective interval and actual returned coverage are distinct; bounded reads may hold partial history.
- GET requests propagate client cancellation and bounded deadlines; failures remain local to each lens.

## Regenerate and check

```bash
uv run python tools/generate_openapi.py --check
npm --prefix apps/web run check:api-types

# After changing backend models:
uv run python tools/generate_openapi.py
npm --prefix apps/web run generate:api-types
```
