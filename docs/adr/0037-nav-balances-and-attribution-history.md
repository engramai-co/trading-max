# ADR-0037: Trading 212 cash composition, legacy NAV repair provenance, and day-attribution openings

## Status

Accepted

## Context

Historical Trading Max releases changed how Trading 212 cash sub-buckets, daily NAV residuals, and attribution baselines were stored:

- Trading 212's account summary `totalValue` includes `reservedForOrders` (omitted from `availableToTrade`). Uninvested pie cash (`cash.inPies`) is always disclosed alongside positions, but depending on the broker snapshot it may either be added separately into `totalValue` (outside `investments.currentValue`) or already be reflected inside `investments.currentValue` so `availableToTrade + reservedForOrders + investments.currentValue` already matches `totalValue`.
- Release `1.31.1` derived snapshots added `cash.inPies` into `CashGBP` without subtracting it from `InvestmentsGBP` even when `totalValue` did not count `inPies` separately.
- Release `1.97.2` (`nav-v6`) wrote 12-column daily NAV CSVs without `BrokerResidualGBP`, overwriting `SyntheticNAVGBP` to `cash + invested` (or rewriting `CashGBP = total - invested` on replay).
- Earlier `schema_version=1` attribution baselines predated per-account openings and could record a lagging account's prior trading day observation under a later `day`.

## Decision

1. **Trading 212 cash balance reconciliation ([`trading212.py`](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py), [`accounts.py`](../../hub/backend/src/trading_max/analytics/accounts.py)).** Always count `reservedForOrders` alongside `availableToTrade` (`base_cash = cash_available + cash_reserved_for_orders`), and handle `cash.inPies` conditionally based on whether `totalValue` already includes it separately from `investments.currentValue`, separating **disclosure**, **counting in `cash_total`**, and **reclassification**:
   - **Disclosure:** Always parse and retain `cash.inPies` as `snapshot.account.cash_in_pies` regardless of how it reconciles against `totalValue`.
   - **Counted directly in `cash_total` (when `totalValue` includes `inPies` separately):** In `BrokerAccountSummary.cash_total`, when `cash_in_pies` is non-zero and adding it moves `base_cash + investments_value` strictly closer to `total_value` (`abs(base_cash + cash_in_pies + investments_value - total_value) < abs(base_cash + investments_value - total_value)`), set `snapshot.account.cash_total = base_cash + cash_in_pies` and `pie_cash_in_investments_gbp = 0`. Derived `AccountSnapshotMetrics` keeps `cash_gbp = cash_total` and `investments_value_gbp = investments_value` with no shift (e.g., `test_pie_cash_counts_when_the_total_includes_it`: `total=610.00`, `investments.currentValue=100.00`, `positions=100.00`, `availableToTrade=10.00`, `reservedForOrders=0`, `inPies=500.00` yields `cash_total = cash_gbp = 510.00`, `investments_value_gbp = 100.00`, and still rejects missing positions with `position_delta_gbp=-100.00`).
   - **Excluded from `cash_total` and reclassified out of investments (when `totalValue` does not add `inPies` separately):** When `abs(base_cash + cash_in_pies + investments_value - total_value) >= abs(base_cash + investments_value - total_value)`, keep `snapshot.account.cash_total = base_cash` so `inPies` is never double-counted against `totalValue` (`test_pie_cash_is_not_counted_twice_against_the_total`). Whenever `cash_in_pies > 0` in this branch, `broker_snapshot_reconciliation` sets `pie_cash_in_investments_gbp = cash_in_pies`, checks filled share positions against `investments_value - pie_cash_in_investments_gbp` (with tolerance based on `investments_value`, without excusing gaps beyond tolerance — `test_pie_cash_does_not_excuse_an_unexplained_position_gap`), and `account_snapshot_metrics` reclassifies that amount from investments into derived cash (`cash_gbp = cash_total + pie_cash_in_investments_gbp`, `investments_value_gbp = investments_value - pie_cash_in_investments_gbp`, keeping `total_value_gbp` unchanged — covered by `test_snapshot_counts_reserved_cash_and_reclassifies_embedded_pie_cash` and `test_pending_pie_cash_reconciles_to_filled_positions`).
2. **Evidence-backed legacy NAV repair (`nav-v6` -> `nav-v7`, [`historical_nav.py`](../../hub/backend/src/trading_max/analytics/historical_nav.py)).**
   - `_match_raw_evidence` applies the same `gap_with_pies < gap_without_pies` condition (`broker_counted_pies`), accepts valid standard `(std_cash, std_invested, total)` and already-reclassified `(reclass_cash, reclass_invested, total)` rows, and strips double-counted pie cash from retained `1.31.1`-era rows (where `CashGBP` added `inPies` without deducting it from `InvestmentsGBP`) back to `(core_cash, evidence.investments, evidence.total)` only when matching raw broker snapshot provenance confirms `not broker_counted_pies`.
   - Restore original broker `total`, `CashGBP`, and explicit `BrokerResidualGBP` on `1.97.2` (`nav-v6`) 12-column rows (both `SyntheticNAVGBP = cash + invested` overwrites and `cash = total - invested` replay rewrites) only when unambiguous in-tolerance raw broker snapshot evidence matches the row's timestamp.
   - Never let legacy `1.31.1` derived metrics revert an already-repaired pie-cash row.
3. **Migration evidence read-error semantics (`_HistoricalObservationLookup`).**
   - Transient or unreadable OS errors (such as `PermissionError` or a missing object-pack index) fail closed without caching so `nav-v6` data stays preserved and retries succeed once storage is readable.
   - Permanently missing (`ENOENT`) or corrupt gzip chunk/compressed-JSON artifacts return and cache `None` so unrecoverable historical files do not wedge migration indefinitely.
4. **Cross-day legacy attribution baselines.** Ignore stored `schema_version=1` daily and multi-day window opening entries whose `captured_at` falls on an earlier trading day than the baseline's `day` key, starting window attribution from each account's first valid same-day opening without requiring a schema version bump.

## Consequences

- Verified by [`hub/backend/tests/unit/test_trading212_adapter.py`](../../hub/backend/tests/unit/test_trading212_adapter.py), [`hub/backend/tests/unit/test_historical_nav.py`](../../hub/backend/tests/unit/test_historical_nav.py), [`hub/backend/tests/unit/test_nav_stage.py`](../../hub/backend/tests/unit/test_nav_stage.py), and [`hub/backend/tests/unit/test_day_attribution.py`](../../hub/backend/tests/unit/test_day_attribution.py).
- Legacy user workspaces upgrade safely without corrupting repaired historical balances or misattributing cross-day returns.
