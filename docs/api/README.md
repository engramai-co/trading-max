# API and contract guide

The generated OpenAPI document is the exhaustive Trading Max HTTP contract:

- source contract: [`contracts/openapi.json`](../../contracts/openapi.json);
- local interactive documentation: `http://127.0.0.1:8421/docs`;
- local OpenAPI JSON: `http://127.0.0.1:8421/openapi.json`.

In production mode the API rejects a request whose `Origin` is not allowed.
`TRADING_MAX_ALLOWED_ORIGINS` sets the list. When it is unset or empty, the
default allows `http://127.0.0.1:3412` and `http://localhost:3412`, so the
interactive documentation keeps working when the API listens on port 3412 and
older local setups keep their access. The web app calls the API from its own
server and does not depend on this list.

Do not maintain a second handwritten endpoint inventory. Backend response
models generate the contract, and `openapi-typescript` generates the frontend
schema. CI rejects drift on either side.

## Route groups

| Group | Prefix | Purpose |
|---|---|---|
| Health | `/health`, `/ready` | JSON health and runtime readiness; HTTP 200 alone is not readiness |
| Dashboard | `/v1/dashboard/lens/` | Overview, holdings, analytics, and account projections; pass `detail=summary` |
| Portfolio history | `/v1/dashboard/history` | Snapshot-pinned NAV and cash-flow history for the selected range/scope |
| Research | `/v1/research/` | Directory, ticker shell, lenses, prices, history, events, models, impact, and alerts |
| Watchlist | `/v1/watchlist` | Local ticker collection and per-ticker refresh |
| Jobs | `/v1/jobs` | Durable refresh submission, status, logs, and cancellation |
| Snapshots | `/v1/snapshots` | Immutable manifests and artifact retrieval |
| Alerts | `/v1/alerts` | Lightweight monitor status and forced refresh |
| Analysis | `/v1/analysis` | Typed optional LLM runs and immutable outputs |
| Settings | `/v1/settings` | Tested local integrations and LLM route policy |
| Valuation | `/v1/valuation` | Versioned per-ticker DCF assumptions and history |

The legacy aggregate `/v1/dashboard` remains a typed compatibility surface.
Interactive pages use interface-lens endpoints so unrelated price histories and
research payloads are not transferred on every navigation. Pass `detail=summary`
unless you need the embedded history: the compatible default, `detail=full`, also
returns the complete NAV and intraday history, which reaches many megabytes on a
long-running installation (about 15 MB for the account-analysis lens after a
year of 10-minute snapshots). Read history from `/v1/dashboard/history` and keep
the lens's returned `runId`. The [history data flow](../architecture/interface-lenses.md#on-demand-portfolio-history)
distinguishes the typed API response from the Next.js chart/detail projection.

Both health routes can return HTTP 200 with `degraded` / `not_ready`. Check the
JSON `status`: readiness requires a published snapshot, no bootstrap error and
a healthy worker. Neither endpoint proves broker totals have been reconciled
by the user. `doctor` separately checks source/bootstrap/schema without calling
these endpoints or testing provider access.

## Write authorization

Normal installations protect mutating routes with the server-side write token
generated during setup; production mode requires it. A direct local development
API can explicitly run without one. The browser sends
writes through the Next.js backend proxy; the token is never exposed to client
JavaScript. Production mode also enforces loopback binding, allowed origins,
Fetch Metadata, request-size limits, and rate limits.

Credentials are tested before persistence and stored by the operating-system
credential manager. API responses return connection metadata, never secret
values.

## Data and error semantics

- Snapshot reads return the last fully published immutable run.
- Missing required data fails visibly with a typed error; it is not represented
  as a fabricated zero.
- Accepted refresh and analysis requests return durable job/run identifiers.
- A stage failure records its stage, timing, return code, and error while leaving
  the previous valid snapshot available.
- Research payloads include provenance and freshness metadata where the source
  contract supports it. Detail requests bind to the loaded context revision
  so a quote, financial basis, and saved model are not silently mixed.
- Requested price range, effective bar interval, and actual returned coverage
  are distinct. A successful bounded response can still have partial history.
- Client cancellation and bounded provider deadlines prevent abandoned requests
  from occupying a view indefinitely; failure remains local to its lens.

## Contract checks

```bash
uv run python tools/generate_openapi.py --check
npm --prefix apps/web run check:api-types
```

When a backend model changes, regenerate both surfaces before opening a pull
request:

```bash
uv run python tools/generate_openapi.py
npm --prefix apps/web run generate:api-types
```
