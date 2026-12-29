# ADR-0028: Portfolio projections, NAV returns, history cache, and decision review contracts

## Status

Accepted (draft)

## Context

The Hub publishes account, research, live-broker overlay, and decision-review scopes on independent cadences and serves portfolio history across multiple accounts (Invest, ISA, CFD, household). Ad-hoc per-endpoint blending or averaging causes inception-day distortions, stale position prices masquerading as live totals, cross-account date drift, and broken window boundary metadata.

## Decision

- **Dashboard wire formats.** Lens and history responses omit default values to keep scoped payloads small. Both lens versions may omit unavailable cost and FX observations. Only v2 may omit unavailable weights. Required nullable keys still travel as `null`. The aggregate dashboard uses stricter `Holding` and `NavPoint` models so an omitted observation key cannot silently pass full snapshot validation.
- **Independent scope publishing & participating accounts:** Account refreshes publish independently so fresh installations show a usable portfolio dashboard with empty research summaries before the first research run. The canonical broker snapshot defines participating accounts: an unconnected account has no NAV, while a missing connected NAV is an error. `DashboardLensSnapshot.review_as_of` records the account observation timestamp of the review replay (which can trail `broker_as_of` when a later lightweight snapshot carries the review forward).
  - [dashboard.py](../../hub/api/trading_max_api/dashboard.py) (`build_dashboard_data`)
  - [dashboard_models.py](../../hub/api/trading_max_api/dashboard_models.py) (`DashboardLensSnapshot.review_as_of`)
  - [routes/system.py](../../hub/api/trading_max_api/routes/system.py) (`dashboard_lens`)
- **Canonical NAV ledger & combined returns:** Headline account returns come from the canonical NAV ledger, never downstream risk-metric derivatives. Combined strategy return divides the change in aggregate NAV less net external flow by opening aggregate NAV plus the sum of time-weighted flows. Equal and opposite Invest↔ISA transfers with the same timing weight cancel in both sums. A zero net amount alone cannot identify a transfer. A deposit followed by an equal withdrawal still contributes capital for the intervening time. Intraday projections include both reconstructed and observed valuations with explicit provenance, and neither certifies cash-flow-adjusted returns.
  - [dashboard.py](../../hub/api/trading_max_api/dashboard.py) (`build_dashboard_data`)
  - [projections/nav.py](../../hub/api/trading_max_api/projections/nav.py) (`nav_series`)
- **Live broker overlay reconciliation** — Each account's intraday summary supplies invested value and unrealised P&L together. For older summaries without unrealised P&L, sum the live rows only when they reconcile and every row reports a finite amount. Otherwise retain the previous unrealised P&L. Citations date unrealised P&L independently of realised P&L, which stays on the full snapshot. Metrics production moves embedded pie cash out of investments before `_verified_live_positions` checks reconciliation. Missing or unreconciled positions retain the last verified rows and their quote timestamp.
  - [projections/broker.py](../../hub/api/trading_max_api/projections/broker.py) (`_verified_live_positions`, `overlay_live_broker_snapshot`)
  - [projections/day_change.py](../../hub/api/trading_max_api/projections/day_change.py) (`holding_day_changes`)
  - [research.py](../../hub/api/trading_max_api/research.py) (`_account_holdings`)
- **Holding units, funds, and day-change matching:** `Holding.snapshot_fx_rate_native_per_gbp` stores quote units per GBP including the GBX unit scale. `Holding.is_fund` marks look-through funds resolved through issuer holdings regardless of whether those holdings are already fetched (company research scores do not apply). `Holding.day_change_gbp` measures change since the London trading day's first observation (`day_change_date`, `YYYY-MM-DD`) for shares held continuously through it, returning `None` when opened today, unreconciled, cross-observation, or ambiguous. When older artifacts lack instrument/listing metadata, display-ticker joins occur only for a unique 1:1 match and never across two known different listings.
  - [dashboard_models.py](../../hub/api/trading_max_api/dashboard_models.py) (`Holding`)
  - [projections/day_change.py](../../hub/api/trading_max_api/projections/day_change.py) (`_match`)
- **Trade-marker listing resolution:** US export codes preserve their venue when uppercased, whereas case-erased London codes require a matching broker instrument in the same snapshot. For ticker-only CSV rows, resolution uses the fill's own text—never the daily marker label, which may follow an ISIN across listings. On `ResearchPriceSeries`, `unresolved_trade_accounts is None` distinguishes "no marker rows published" from an empty list, and dates keep quality scoped to the requested window.
  - [projections/trade_markers.py](../../hub/api/trading_max_api/projections/trade_markers.py) (`chart_trade_markers`)
  - [dashboard_models.py](../../hub/api/trading_max_api/dashboard_models.py) (`ResearchPriceSeries`)
- **History projection & expendable SQLite query index:** Household views derive an explicit CFD proxy from daily totals, and the total/household detail table compares sums of both model values. `project_intraday` preserves the original first usable point, first broker point, and latest point as boundary context outside the sliced window because the client resolves observed/reconstructed boundaries *before* windowing. In `HistoryReader`, every daily ledger may contribute calendar dates even when its balances are out of scope, and a missing sibling removes only its calendar contribution, never the selected ledger. The reader's SQLite index is expendable (`auto_vacuum = FULL` to return freed pages immediately); on cache failure, the damaged file is preserved for diagnosis while immutable source records remain unaffected.
  - [history_projection.py](../../hub/api/trading_max_api/history_projection.py) (`scope_points`, `project_intraday`)
  - [history_reader.py](../../hub/api/trading_max_api/history_reader.py) (`_other_ledger_dates`, `HistoryReader.read`)
- **Flow diagnostics caching:** `SnapshotFlowDiagnostics` caches only *successful* immutable reads so missing or corrupt files restored out-of-band are retried on subsequent calls, and aligns its status with the dashboard's effective `flowStatus` (newer reconciled flow artifacts can verify an older raw anchor marked unverified).
  - [flow_diagnostics.py](../../hub/api/trading_max_api/flow_diagnostics.py) (`SnapshotFlowDiagnostics.status`, `SnapshotFlowDiagnostics._read`)
- **Decision review & habits consent hint:** `TradeDecision.market_return_horizon` is measured in GBP over the same window; `observed_days` counts sessions strictly after the decision's session through the latest final/settled close (`0` means not yet judgeable; absent prior to `decisions-v3`); `events` covers one week prior through the horizon; `AccountDecisions.observing_count` is review-lens only. Carried-forward rows evaluated only with the fixed floor withhold new `holding_moves` evidence until replayed with `session_move_volatility`. `review_habits_consented` reserves layout space on the first review response without checking credentials and degrades cleanly on `sqlite3.Error` so preferences failures never hide published decisions; live tool and reading access still checks full readiness.
  - [dashboard_models.py](../../hub/api/trading_max_api/dashboard_models.py) (`TradeDecision`, `AccountDecisions`, `DashboardLensSnapshot`)
  - [routes/system.py](../../hub/api/trading_max_api/routes/system.py) (`_review_evidence`, `dashboard_lens`)

## Consequences

- Cross-page portfolio metrics, intraday boundary markers, and decision-review timestamps remain coherent even when broker overlays, research snapshots, and review replays refresh at different times.
- Derived index corruption is non-destructive and self-isolating, leaving diagnostic evidence on disk.
- Callers must inspect `None` vs `[]` and provenance flags rather than collapsing missing metadata to zero or assuming all sub-scopes share `broker_as_of`.
