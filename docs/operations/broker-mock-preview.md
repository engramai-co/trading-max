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
  PORTFOLIO_BACKEND_URL=http://127.0.0.1:8424 \
  node apps/web/.next/standalone/server.js
```

To exercise automatic browser registration, set `TRADING_MAX_WEB_SESSIONS=1` on the preview web server. Open <http://127.0.0.1:3415>. Keep `--web-port`, `PORT` and `PORTFOLIO_BACKEND_URL` aligned if overriding ports. Stop each process with `Ctrl-C`.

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

### Candlesticks

From `apps/web`, run `node_modules/.bin/vitest bench --run --reporter=verbose workspace/research-price-candles.bench.ts`.
On an Apple M5 Pro with Node 22.22.2, preparing 50,000 synthetic five-minute
bars with gaps took 9.06 ms mean and 11.92 ms p99 over 111 samples.
This measures OHLC validation and slot layout only. For rendering, trace
`/research?ticker=NVDA&view=technical` on the same seeded build. Select
Candles, switch ranges, and move the crosshair. Record load, range change
and interaction timings with browser, hardware, viewport and sample count.
Keep these separate from the two index lines in `chart-performance.spec.ts`.

### Accessibility evidence

Use the workspace routes in `e2e/routes.spec.ts` and every new page as the
WCAG-EM sample. Test each complete flow in Chinese and English. Record one
entry per applicable A/AA criterion and state with commit, route, device,
browser, locale, steps, expected and observed behaviour, and evidence link.
Keep untested items open. Require zero unexempted axe violations and record
manual results separately.

- Use the keyboard to navigate Overview, Analytics, Sectors and Settings.
  Check visible focus, command search, Escape and focus return.
- In Settings, open the Trading 212 and Alpaca connection forms at 320 CSS px
  with 200% text. Check that the test and save labels fit their buttons and
  stay distinct while a synthetic connection test is pending.
- In Analytics → Return comparison at 320 CSS px and 200% text, check that
  “Period drawdown” fits between the two plots on screen and in the exported PNG.
- On Holdings, distinguish missing ISA data from a confirmed £0 balance.
  Clear filters, expand all 141 companies, navigate to the last one and close
  exposure details. Check row headers, result announcements and restored focus.
  At 320 CSS px with 200% text, check the filter count fits its badge, close
  Weight help and reach both fund actions without scrolling sideways.
- In Research and Review, verify chart readings and print recovery across
  refreshes. In MaxAI, scroll a long answer and retry with the keyboard open.
- At 320 CSS px with 200% text, check that Overview shows a label beside
  each holding metric, Review keeps signed amounts whole, and Settings
  actions fit the screen in English and Chinese.
- Check 320 CSS px reflow and 200% text, then browser zoom at 200%. Repeat
  with VoiceOver in Safari on Mac, its Add to Dock app and the iPhone PWA.
  In MaxAI at 200% text, check Close at 320 CSS px in portrait. With the
  keyboard open in landscape, check that the draft, Holdings and Send stay
  fully visible while typing multiple lines.

## Browser checks in CI

Run release E2E on GitHub using the [two manual workflows](../../CONTRIBUTING.md#checks)
on the same commit. Only the critical PR subset gates merging. Main can
publish while the full browser suite runs.

- PRs run `@critical` on two shards per project. All four must pass for
  `CI required`, including on the first attempt of each test. Each checks readiness and
  the research lens before exercising onboarding, portfolio views, recovery,
  preferences, navigation and 404s.
- Main pushes and manual CI observe three desktop and four mobile shards on Linux.
  Shard 2 runs `@solo` with one worker before the parallel batch. A pass on
  retry still fails the job.
- [Nightly macOS](../../.github/workflows/browser-nightly.yml) runs at 02:41 UTC
  or manually. Five jobs have one worker and 50 minutes each. Desktop
  `@mac-desktop` and mobile `@solo` run separately. Three shards cover
  every other mobile test, including `@mac-mobile`. Use the Mac tags only for
  the affected project after comparing both platforms. The default local
  config includes both tags.

For a separate browser and number formatting check, run
`gh workflow run compatibility.yml --ref <branch>` on GitHub.
[Web compatibility](../../.github/workflows/compatibility.yml) checks chart
labels and currency formatting on Node.js 22, 24 and 26, and reports the
ICU version for each. Its separate Firefox jobs select the
latest stable patch of each of the two newest Firefox majors from
[Mozilla’s release list](https://product-details.mozilla.org/1.0/firefox.json).
Each Ubuntu job verifies the archive against Mozilla’s SHA-512 manifest
and checks the version reported by WebDriver. On the isolated Chinese
preview it checks the GBP account value, history chart, Tab and Enter
from Overview to Holdings, an AAPL position and the Settings account tab.
This manual check leaves the release suites and VoiceOver review separate.

Desktop shards use Chromium’s headless shell. Mobile shards need WebKit
and the same Chromium shell for native PDF tests. Linux reports system
packages and browser downloads in separate steps. On Azure runners, the install
step gives the image’s existing HTTPS Ubuntu mirrors priority over the
Azure mirror. A fast index request does not predict package download
speed. The Azure mirror remains a fallback. A private mount leaves the
runner’s mirror list and signing keys unchanged.

Check the install, build and test step durations separately in each Mac job.
The test log lists individual attempts and durations. A pass on retry still
fails the job. To check the mobile market error and MaxAI keyboard handoff
ten times each, enable `repeat_mobile` on a manual run. These extra checks
use a fresh preview in the mobile `@solo` job.

After installing dependencies (including Poppler, Inter and Noto CJK), the workflow
builds and serves inside a loopback-only network namespace. Each job generates
its own data, SQLite files and worker state. The synthetic provider uses a
fixed business date, including broker events, FX, statements and fund holdings.
It never consumes an online preview. See [ADR-0172](../adr/0172-ci-preview.md).

To reproduce one shard on Linux, install the workspace dependencies, both
Playwright engines and the CI clock, then run the script in a fresh network
namespace from the repository root.

```bash
uv pip install --no-deps time-machine==2.19.0
sudo unshare --net bash -ec '
  ip link set lo up
  ip link add signal type dummy
  ip link set signal addrgenmode none
  ip addr add 192.0.2.1/32 scope host dev signal
  ip link set signal up
  exec "$@"
' isolated \
  runuser -u "$(id -un)" -- env PATH="$PATH" HOME="$HOME" RUNNER_TEMP=/tmp \
  bash tools/run_ci_preview.sh desktop 1 pull_request
```

Use `workflow_dispatch` instead of `pull_request` to reproduce a full Linux shard.

For the seed alone use `uv run --frozen --with time-machine==2.19.0 python -m tools.ci_preview --state-root "$preview_state"` with a fresh external directory.
Serving this state also requires the clock package. Use the default Playwright
config for the online-built seed.

## Resume, markers and refresh scopes

- **Resume:** pass `--resume` to retry an interrupted build (`--broker-fixture` is still required by the CLI parser, though tickers are read from `preview-build.json`). Retried stages invalidate their dependents even on failure. Checkpoints without a `stage_artifacts` index rerun all stages with the saved broker inputs. Start a fresh state root when changing fixtures.
- **Safety markers:** requires an empty directory or `BROKER_MOCK_ONLY`; refuses nonempty unmarked directories and legacy `SYNTHETIC_DEMO_ONLY` states.
- **Refreshes (`Settings → Accounts & data → Update data`):** only `broker.sync` is replaced. **Performance** (`performance`) replays **daily** NAV and performance only (not 10-minute intraday reconstruction, which requires `accounts` or `all`). Scopes that require live quotes or research can fail offline. Rebuild the seed online to update market data. Historical reconstruction stays marked as reconstruction and never backfills gaps as observed broker rows.
- `preview-provenance.json` records `run_id`, `published_at`, `producers` and `failures`. See [portfolio & broker architecture](../architecture/portfolio-and-broker.md).

## Rehearse upgrades on GitHub

The [manual rehearsal](../../.github/workflows/upgrade-rehearsal.yml) runs on disposable Linux hosts. Choose a published target with two prior releases that support the synthetic preview and workspace export. Start with one forced offline build failure, automatic rollback and retry.

```bash
gh workflow run upgrade-rehearsal.yml --ref main -f tag="$TARGET_TAG"
```

Add `-f full=true` for three runners. Each builds a previous release, runs foreground onboarding against blank state, then prepares a separate synthetic portfolio. Two use the preceding release with short and full histories. The third starts two releases back. Each tests normal settings, legacy state-root migration, custom ports, paths with spaces and a failed build followed by recovery, with device sessions both off and on.

For a failure after a real schema migration, run the following case separately.

```bash
gh workflow run upgrade-rehearsal.yml --ref main -f tag=v1.104.0 -f migration=true
```

This case forces a failure after the v1.104.0 Overview check succeeds. It requires migration 0039 and its index, a blocked v1.103.5 restart, and an explicit restore from the quiescent backup. It checks the preserved failed state, the original snapshot pointer and portfolio export, then retries the same upgrade without fault injection. Record both transaction IDs from the job summary.

Before network isolation the workflow checks annotated tags, main ancestry, publication and the three asset names and sizes, then installs locked dependencies. The isolated runs trust those local tags. Each successful transaction must pass the upgrade script's readiness, worker and Overview checks, keep both backup pointers and manifests, and reproduce the full portfolio export. Count distinct passing cases in the job summaries. Recovery times include the failed attempt. Real installation, broker confirmation and login services require separate checks.
