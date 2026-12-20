# Simulated-broker preview

The builder simulates Trading 212 balances, quantities, fills and cash flows and fetches market data from public sources. Save a clean copy outside Git. Serving that copy for Playwright works offline. The API and worker use local data and report unavailable providers immediately. The web server uses the normal logo fallback in preview mode ([ADR-0156](../adr/0156-offline-broker-preview.md)).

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

The API requires a loopback Host header in previews too. Use localhost, 127.0.0.1 or [::1] with the selected port.

```bash
# Terminal 1: build once online, then serve a working copy offline
uv run python tools/build_broker_preview.py \
  --state-root "$preview_seed" --broker-fixture "$broker_fixture"
cp -R "$preview_seed" "$preview_state"
uv run python tools/serve_broker_preview.py \
  --state-root "$preview_state" --port 8424 --web-port 3415

# Terminal 2: build and start standalone Next.js server
npm --prefix apps/web run build
TRADING_MAX_BROKER_PREVIEW=1 HOSTNAME=127.0.0.1 PORT=3415 \
  PORTFOLIO_BACKEND_URL=http://127.0.0.1:8424 PORTFOLIO_BACKEND_TOKEN= \
  node apps/web/.next/standalone/server.js
```

Open <http://127.0.0.1:3415>. Keep `--web-port`, `PORT` and `PORTFOLIO_BACKEND_URL` aligned if overriding ports. Stop each process with `Ctrl-C`.

## Playwright E2E suite

Copy the seed to an unused `$preview_state` path before each run. Set `TRADING_MAX_BROKER_PREVIEW=1` on each Next.js server, including any desktop preview. Run from the repository root with `PLAYWRIGHT_BASE_URL=http://127.0.0.1:3415`. Without a reachable backend, ~70 specs fail environmentally. Read the summary's failed count (the tail lists failures, not skips).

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

- **Resume:** pass `--resume` to retry an interrupted build (`--broker-fixture` is still required by the CLI parser, though tickers are read from `preview-build.json`). Retried stages invalidate their dependents even on failure. Checkpoints without a `stage_artifacts` index rerun all stages with the saved broker inputs. Start a fresh state root when changing fixtures.
- **Safety markers:** requires an empty directory or `BROKER_MOCK_ONLY`; refuses nonempty unmarked directories and legacy `SYNTHETIC_DEMO_ONLY` states.
- **Refreshes (`Settings → Accounts & data → Update data`):** only `broker.sync` is replaced. **Performance** (`performance`) replays **daily** NAV and performance only (not 10-minute intraday reconstruction, which requires `accounts` or `all`). Scopes that require live quotes or research can fail offline. Rebuild the seed online to update market data. Historical reconstruction stays marked as reconstruction and never backfills gaps as observed broker rows.
- `preview-provenance.json` records `run_id`, `published_at`, `producers` and `failures`. See [portfolio & broker architecture](../architecture/portfolio-and-broker.md).
