# Simulated-broker preview

Simulates **Trading 212 inputs only** (balances, quantities, fills, cash flows). Market prices, FX, benchmarks, financials, estimates, options, profiles and ETF holdings use production adapters against live public sources. Unavailable providers stay unavailable. Automated unit tests use fully synthetic fixtures.

## Setup and fixture

Keep fixtures, state, caches and logs outside the checkout. Install all workspace packages first:

```bash
uv sync --all-packages --group dev --frozen
```

Supply an external JSON fixture with:

- `start_date` and `deposit_date` (ISO dates);
- `fills`: array of `{date, fraction}` summing to `1` (earliest fill must be first and after any stock split; split-crossing fixtures are refused);
- `accounts.invest` and `accounts.isa`: `positions` (symbol → quantity), `cash_gbp`, optional `cash_flows` (`{action, date, amount}` in signed GBP);
- optional `research_tickers`.

`tools/extend_broker_preview.py` appends mock closes/reopens to an existing preview. Initial builds default `locale` to `"zh"`.

## Build and serve

```bash
# Terminal 1: build and start loopback API + embedded worker (no OS credentials loaded)
uv run python tools/build_broker_preview.py \
  --state-root "$preview_state" --broker-fixture "$broker_fixture"
uv run python tools/serve_broker_preview.py \
  --state-root "$preview_state" --port 8424 --web-port 3415

# Terminal 2: build and start standalone Next.js server
npm --prefix apps/web run build
HOSTNAME=127.0.0.1 PORT=3415 \
  PORTFOLIO_BACKEND_URL=http://127.0.0.1:8424 PORTFOLIO_BACKEND_TOKEN= \
  node apps/web/.next/standalone/server.js
```

Open <http://127.0.0.1:3415>. Keep `--web-port`, `PORT` and `PORTFOLIO_BACKEND_URL` aligned if overriding ports. Stop each process with `Ctrl-C`.

## Playwright E2E suite

Run from the repository root with `PLAYWRIGHT_BASE_URL=http://127.0.0.1:3415`. Without a reachable backend, ~70 specs fail environmentally. Read the summary's failed count (the tail lists failures, not skips).

On macOS, the WebKit half (`mobile` project, including native WebKit width and phone scroll checks) cannot run reliably while the screen is locked or the display is asleep. Keep the machine unlocked and wrap the run with `caffeinate -dimsu` to prevent system and display sleep:

```bash
caffeinate -dimsu env PLAYWRIGHT_BASE_URL=http://127.0.0.1:3415 \
  npm --prefix apps/web run test:e2e
```

Millisecond performance threshold gates (`@perf`: 5,100-company 4× CPU look-through timing and 50k-point chart benchmarks) are skipped by default because background load or sleep invalidates wall-clock timings. Enable them on an unlocked, low-load machine with `TRADING_MAX_RUN_PERF_E2E=1` and `--workers=1` so the chart and large-table benchmarks do not contend for CPU:

```bash
caffeinate -dimsu env PLAYWRIGHT_BASE_URL=http://127.0.0.1:3415 \
  TRADING_MAX_RUN_PERF_E2E=1 npm --prefix apps/web run test:e2e -- \
  --project=desktop --grep @perf --workers=1
```

## Resume, markers and refresh scopes

- **Resume:** pass `--resume` to retry an interrupted build (`--broker-fixture` is still required by the CLI parser, though tickers are read from `preview-build.json`). Retried stages invalidate their dependents even on failure. Start a fresh state root when changing fixtures.
- **Safety markers:** requires an empty directory or `BROKER_MOCK_ONLY`; refuses nonempty unmarked directories and legacy `SYNTHETIC_DEMO_ONLY` states.
- **Refreshes (`Settings → Accounts & data → Update data`):** only `broker.sync` is replaced. **Performance** (`performance`) replays **daily** NAV and performance only (not 10-minute intraday reconstruction, which requires `accounts` or `all`); **Latest account state** (`live`) updates simulated quotes; **Research** updates company data. Historical reconstruction stays marked as reconstruction and never backfills gaps as observed broker rows.
- `preview-provenance.json` records `run_id`, `published_at`, `producers` and `failures`. See [portfolio & broker architecture](../architecture/portfolio-and-broker.md).
