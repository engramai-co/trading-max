# Portfolio, broker ingestion and performance

## Trading 212 ingestion

Modules: `hub/backend/src/trading_max/ingestion/brokers/trading212.py`, `application/broker_sync.py`, `application/broker_stages.py` (`broker-sync-v4`), `domain/broker_balance.py`.

- **Allowlisted read-only API v0 endpoints** (never calls order-placement routes): `GET /equity/account/summary` (5 s), `/equity/positions` (1 s), `/equity/orders` (5 s), `/equity/history/dividends` (3 s), `/equity/history/orders` (3 s), `/equity/history/transactions` (3 s), `/equity/history/exports` (60 s), `POST /equity/history/exports` (30 s). Signed export downloads strip Basic Auth (`auth=None`).
- **History backfill:** `BrokerSyncRequest.complete_history` defaults to `True`, walking every preceding 365-day slice back to `TRADING_MAX_BROKER_EXPORT_FLOOR` (default `2016-01-01`) even when live positions already reconcile, stopping early only when an immediately preceding annual slice returns 0 rows.
- **Deduplication:** rows with a broker `ID` deduplicate by `ID` (allowing revisions to `Name`, `Merchant name`, `Merchant category`); rows without `ID` fall back to row-field tuples. [Cash replay](../adr/0007-historical-nav-and-cash-flow-replay.md) matches each export row once at most, first by reference, then by second and finally by business date for external flows. Both time-based passes require matching currency and signed pennies. Transfers remain external even during wallet conversions. Position reconciliation matches by ISIN, falling back to normalised `position.ticker` (with `_US_EQ` / `l_EQ` stripped, not raw `broker_ticker`).
- **Balance reconciliation (`domain/broker_balance.py`):** shared exact `Decimal` tolerance `max(£0.02, |basis| × 0.05%)` (inclusive `<=`):
  - `cash_total` always includes `availableToTrade + reservedForOrders`. Uninvested pie cash (`cash.inPies`) is added to `cash_total` **only** when doing so moves `cash + investments_value` closer to `totalValue`; positive `inPies` left outside `cash_total` is treated as `pie_cash_in_investments` (subtracted from `investments_value` when checking positions and reclassified to `cash_gbp` in `account_snapshot_metrics`).
  - Two checks run: `positions_match_investments` (basis `|investments_value|`) and `cash_plus_investments_matches_total` (basis `|total_value|`).
  - Daily replay (`analytics/historical_nav.py`, `analytics/nav.py`) enforces the **same** tolerance (`reconcile_broker_components`) and keeps any within-tolerance difference as an explicit `BrokerResidualGBP` column rather than folding it into cash.
  - Share-quantity tolerance: `Decimal("0.0000001")` in `reconcile_positions`, `1e-6` in NAV/intraday replay.
  - **Settings connection test caveat:** `POST /v1/settings/integrations/trading212/{profile}/test` calls raw `client.snapshot()` without strict balance validation, so it can pass while the first sync fails strict reconciliation.
- **Settlement currency & card debits:** CSV `Total` is net/fee-inclusive; `analytics/ledger.py` converts totals, `Currency conversion fee` and `Result` separately via `analytics/fx.py` (completed daily closes, max age 7 days, never backfills future rates). `Card debit` rows are omitted from API exports; an unexplained terminal cash gap sets `PerformanceStatus = "missing_dated_cash_events"`.
- **Reconciliation statuses & strict mode:** `verified`, `mismatch`, `unverified`, `unavailable`. Strict sync (`TRADING_MAX_STRICT_BROKER_RECONCILIATION=true` default) fails before writing snapshot/cash-feed/manifest.
- **Storage roots:** production workers write under `<TRADING_MAX_STATE_ROOT>/trading212` (mode `0700` dirs / `0600` files); `T212_DATA_DIR` (`~/.local/share/trading-max/trading212`) applies only to the standalone adapter default. Note: `AccountSnapshotStage._snapshots` and `typed_jobs.latest_raw_account_metrics` still probe private snapshot files across `state_root/trading212`, `state_root/raw/trading212` and `state_root`.
- **Broker environment** — Settings saves the tested `live` or `demo` environment in each profile’s credential record. Only older records without an environment use `T212_ENVIRONMENT` (default `live`). Reconnect the original environment or use a separate state directory when switching an account with retained history.
- **Other env vars:** `TRADING_MAX_BROKER_EXPORT_LOOKBACK_DAYS` (`1..365`, default `365`), `TRADING_MAX_BROKER_EXPORT_START`, `TRADING_MAX_BROKER_RECONCILIATION_COVERAGE` (`complete`), `TRADING_MAX_BROKER_RECONCILIATION_COVERAGE_NOTE`.

## CFD transfer verification

Account and full refreshes check transfers against daily NAV for the accounts in the current selection. A CFD-only refresh uses the selection and NAV from the same published snapshot. A missing selected ledger blocks the refresh. Transfers involving an unselected account remain unverified even when an older ledger is available.

## Offline Invest and ISA journal

[`analytics.shadow_ledger`](../../hub/backend/src/trading_max/analytics/shadow_ledger.py) accepts [synthetic statements](../../hub/backend/tests/unit/test_shadow_ledger.py). It has no broker connection or publication step.

- Pass `Statement("invest", csv_bytes)` or `Statement("isa", csv_bytes)` to `replay(statements, as_of=aware_datetime)`. Omit the cutoff for each account's latest entry. `ledger.snapshots[account]` holds Decimal `cash` by currency and `shares` by `isin:` or fallback `ticker:`. Check `unsourced` for the first negative balance per unit. Cash is checked after simultaneous events and shares after each movement.
- `ledger.entries` links each event and its postings to `ledger.originals` by account, SHA-256 digest and one-based CSV data record. Postings sum to zero separately for each currency and security. A signed `Transfer` records only its own account's leg. No pairing is inferred from a shared timestamp.
- The UTF-8 CSV uses `Action`, `Time (UTC)`, decimal `Total` and `Currency (Total)` for cash. An explicit offset overrides UTC. Use one `Opening cash` row per starting currency, including an explicit zero for an empty account, and `Opening shares` rows at the same instant for existing holdings. The opening covers everything through that instant. Share movements use `ISIN` or `Ticker` and positive `No. of shares`. Opening shares and split legs carry zero total.
- Buy and sell totals are positive net settlement magnitudes. Fees and withholding use their own currency columns and never move cash twice. The synthetic `Currency conversion` action requires a negative total and a positive `Converted total` with `Currency (Converted total)`. These opening and conversion fields are fixture conventions.
- The highest explicit integer `Revision` per account and `ID` wins, starting at zero. Conflicts at the same revision fail. Anonymous overlaps retain within-file multiplicity. `import_batch(directory, statements)` atomically checkpoints the originals after replay. Use one writer and a private directory outside Git. Resume with new statements or an empty list.

### Monthly statements and parallel daily checks

Use the [offline comparison](../../hub/backend/src/trading_max/analytics/statement_reconciliation.py) in two passes. Keep the journal originals, closing balances and independent prices separate. Store all captures and reports outside Git.

1. Call `compare_months(originals, closes, marks)` with two adjacent monthly statement dates per account. Use the printed cutoff and offset for each account.
2. Call `compare_days(originals, observations, marks)` with one capture from the existing reader per account on each of at least 14 consecutive London dates, including weekends. Keep the snapshot reference and status for each capture. Never fill a missing day from the journal or an earlier capture.

For both passes, supply an `AccountClose` per account and cutoff with a distinct source reference, total GBP and a `Balance` per currency and security. Record Decimal quantities, GBP values and optional broker GBP unit prices. Each cutoff must represent the same instant across accounts and have independent `Marks` in GBP per unit. Convert quote keys to UTC before building the mapping so a repeated local hour cannot overwrite a quote.

Read every row. The delta is replay minus statement. Cash and shares must match exactly, with no `unsourced` history. An `explained` valuation requires matching units and a broker price that reproduces the reported line. A statement sum discrepancy appears separately. A matching total can hide offsetting errors.

Run the [synthetic rehearsal](../../hub/backend/tests/unit/test_statement_reconciliation.py) with `uv run --frozen pytest hub/backend/tests/unit/test_statement_reconciliation.py`. It restores a journal copy in isolation, takes both journal directories offline and reads the original synthetic broker snapshots through the existing account reader. It compares both bytes and typed balances with their pre-rehearsal values.

| Synthetic cutoff | Account | Closing cash | Shares | Statement GBP | Replay GBP |
|---|---|---|---|---:|---:|
| 2026-01-31 | Invest | GBP 150, USD 60 | A 1.25 | 310.50 | 310.50 |
| 2026-01-31 | ISA | GBP 50 | B 2 | 150 | 150 |
| 2026-02-28 | Invest | GBP 150, USD 60 | A 1 | 293 | 294 |
| 2026-02-28 | ISA | GBP 75 | B 4 | 183 | 183 |

The February Invest difference is one share at £99 in the independent marks and £98 on the statement. The daily rehearsal covers 31 January through 13 February. It detects a stale ISA quantity on the split date even when the total matches.

Calendar coverage alone cannot establish elapsed observation time. Live acceptance still requires two adjacent manually exported statements per enabled account, at least 14 days of observed parallel operation, matching snapshot and status across web, iOS and MaxAI, and owner confirmation of real totals. The rehearsal leaves production reads unchanged.

## Unified intraday valuation history

Stage `accounts.intraday_nav` (`valuation-history-v7`), schema v2 (`IntradayAnchorSeries`), artifact `account/nav/valuation_history.json` (legacy `account/nav/intraday_anchors.json` remains readable). Default retention: `210` days (`TRADING_MAX_INTRADAY_RETENTION_DAYS`).

- **Broker anchors:** supports single-account (`A` or `B`) or combined (`A`, `B`) selections within one collection interval. On subsequent full refreshes, an out-of-window timing error publishes accounts without appending a value point; on the **first** publication (`previous is None`) and on live jobs, `AnchorTimingError` fails the stage (`account.intraday_nav_invalid`). Broker observations win same-bucket ties while retaining paired `invest_model_value_gbp`/`isa_model_value_gbp`, `model_at` and `model_price_cadence_seconds`.
- **Reconstruction (`analytics/intraday_reconstruction.py`):** replays timestamped fills, splits and native-currency cash events on a 10-minute grid (`600` s) using `1h` bars across the full window and `5m` bars across the latest ~59 days (`prepost=True`, cache `{symbol}:{interval}:extended-v3` under `<state_root>/cache/nav-prices`), optionally enhanced by Alpaca SIP `5Min` / BOATS `1Min` bars (16-min cutoff, 10-min overnight freshness cap).
- **Ranges, scopes & folding:** API keys use `"1W"` (UI `5D`) and `"ALL"` (UI `All`). Fixed UTC display buckets: `1D` 10 m, `1W` 30 m, `1M` 60 m, `3M` 120 m, `6M` 240 m, `YTD` dynamic (daily beyond 6 m), `1Y`/`ALL` 1440 m daily (`cfd` scope — and `household` without a CFD value — always falls back to daily). `6M`/`YTD`/daily views allow an earlier daily prefix (`allowDailyPrefix`). Weekend folding: `1W` and `1M` fold only Sat `02:00`–Sun `21:59` London time (`wholeDays=false`); `3M`–`ALL` omit full Saturdays and Sundays (`wholeDays=true`).
- **Display rendering & sampling:**
  - `portfolioMoney` (mirrored in `hub/backend/src/trading_max/portfolio_math/`) computes the 4 headline metrics on **all** stored observations before display sampling (`null` if any P&L point is missing).
  - For chart rendering, `timelineOption()` passes non-drawdown, non-step lines through `sampleLine()` (LTTB with pixel budget `max(3, floor(width * 2))`, retaining per-bucket `low` and `high` local extrema). `prepareHistory()` preserves drawdown peak/trough points; `includeDailyMarkers()` injects intraday markers into daily timelines.
  - Dashed strokes mark reconstructed segments; dotted connectors cross gaps. The area fill layer sets `connectNulls: false` (breaks across gaps; rendered when `≥3` non-null values). Cumulative net deposits render as a **dashed grey** step line (`--muted-foreground`, `step: "end"`). Overview plots `Period net P&L` from zero.
- **Live cash-flow extension (`application/live_cash_flows.py`):** each selected account links its prior cash flows to its own current snapshot. The stage advances `covered_until` when ledger `source_digest` and `account_state_digest` match, or adds unledgered movements from `live_cash_transactions.json` (`complete=True`, `fetched_at >= observed`) only when share quantities match the baseline and all unledgered rows are whole-penny GBP `DEPOSIT`/`TRANSFER`/`WITHDRAW` summing exactly to the cash delta. Pending cash flows cut off all three money charts and headline metrics at the last common verified observation.
- **Simulated preview note:** `build_broker_preview.py` uses `regularMarketPrice` or the latest daily `Close`. [Serving the seed](../operations/broker-mock-preview.md) blocks live quotes and other external requests. `prepare_destination()` refuses nonempty unmarked directories or `SYNTHETIC_DEMO_ONLY`.

## Performance and risk metrics

- **Daily ledger replay (`analytics/historical_nav.py`, stage `accounts.nav` `nav-v12`):** Modified Dietz `r[t] = (V[t] - V[t-1] - external_flow[t]) / (V[t-1] + weighted_external_flow[t])`, with `_event_weight = clamp((interval_end - t) / duration, 0, 1)`. Flows enter the first interval ending at or after `event.timestamp` (`bisect_left`). Same-day broker mark replacement (`analytics/nav.py:append_valuation`) retains `ExternalFlowGBP` and re-weights `WeightedExternalFlowGBP`. Legacy marks lacking `ObservedAt` suppress performance (`unverified_broker_observation_time`) when a same-date external flow exists.
- A changed broker export or cash sidecar triggers [daily replay](../adr/0007-historical-nav-and-cash-flow-replay.md) for accounts awaiting dated cash events, even when all valuations came from the broker. NAV keeps its warning until the evidence reconciles.
- Invest and ISA replay checks each security after every trade and split, including securities absent from the closing snapshot. An [unsourced negative position](../adr/0149-unsourced-positions.md) suspends account returns and affected campaign results until the ledger explains the shares.
- [Daily FX evidence](../adr/0148-point-in-time-fx.md) prioritises broker settlement. Events use earlier published closes and completed daily valuations include the closing rate. Missing rates or rates over seven calendar days old suspend returns from the affected interval.
- **Interval-return primitives (`analytics/performance.py`, stage `AccountPerformanceStage` `performance-v5`):** consumes chained `TWRWealth` (`external_flow=0.0`, prepending `1.0` if `first_index > 0`):
  - `r[t] = V[t] / (V[t-1] + external_flow[t]) - 1` (requires denominator `> 0`)
  - `TWR = prod(1 + r[t]) - 1`; annualised return `(1 + TWR)**(periods_per_year / n) - 1`
  - Volatility and Sharpe use sample std (`ddof=1`, `n ≥ 2`); Sortino uses RMS of `min(excess, 0)` over all `n` intervals (`n ≥ 2`)
  - Drawdowns `curve[t] / peak - 1`; Calmar `annualised_return / |max_dd|` when `max_dd < 0`
  - Information ratio `mean(active) / sample_std(active) * sqrt(periods_per_year)` over equal-length benchmark returns
  - Missing/undefined denominators or `0` intervals return `null` (never zero).
- **Current stage defaults:** although `calculate_performance()` accepts custom inputs, `AccountPerformanceStage` currently uses default `periods_per_year=252.0`, `risk_free_per_period=0.0` (for `sharpe` and `sortino`) and hardcodes benchmark `VOO` (GBP, `auto_adjusted_close`).
