# ADR-0104: Portfolio history selection, display bucketing, and math parity

## Status

Accepted

## Context

Portfolio charts and metrics combine daily historical rows, 10-minute intraday broker observations, persisted outage reconstructions, and separate CFD balances across multiple ranges (`1D` through `ALL`, `YTD`) and scopes (`total`, `invest`, `isa`, `household`, `cfd`). The Hub API projects intraday observations for Invest and ISA separately and together, and carries the latest CFD balance into daily rows. TypeScript (`apps/web/lib/portfolio/`, `apps/web/lib/chart-domain.ts`) and Python share parity fixtures for these calculations.

## Decision

1. **History selection, provenance, and accounting cutoff** (`apps/web/lib/portfolio/history.ts`; tested in `apps/web/lib/portfolio/history.test.ts`, `apps/web/workspace/history-continuity.test.ts`):
   - `tradingDay` assigns Saturdays and Sundays to Friday. Portfolio windows use `Europe/London` (closing intraday display days at `23:50` London time, as exercised in `apps/web/e2e/chart-tooltip.spec.ts`); the decision ledger passes `UTC`.
   - `historyDisplayInterval` chooses `YTD`'s display cadence from elapsed span since 1 January rather than fixing `YTD` to daily (`1440` min).
   - `selectPortfolioHistory` selects sources automatically. Display sampling reduces only `timeline.rowIndexes`; `points` remains unthinned for financial calculations (including intraday extrema and the cash-flow cutoff even on daily ranges).
   - `cfdAnchor` reads strictly the last daily row (`dailyRows.at(-1)`). A trailing `null` invalidates earlier CFD values (for example when FX conversion evidence is missing) rather than carrying stale balances forward. For `household` intraday views, the explicit historical CFD proxy (`cfdValue` and `cfdFlowOffset`) is added on top of `total` intraday rows and exposed as `carriedCfdValue`.
   - Persisted outage reconstructions keep `valuationSource: "reconstructed"` so charts and statistics can disclose estimates. At an exact timestamp collision, a non-reconstructed broker observation always wins over a reconstruction.
   - `dailyPrefix` contains only daily rows strictly earlier than `firstIntradayDay`; older daily records stay daily and never fill missed intraday broker slots.
   - When `requireCashFlows` is true and any observation lacks `NetContributionsGbp`, `pendingCashFlows` is true. If any point has contributions, keep points through the last such observation (`cashFlowCutoffAt`). If none do, retain all observed values and leave the cutoff and P&L null.
   - Both adjacent row indexes around a `valuationSource` or `NetContributionsGbp` transition are retained in `timeline.anchors` so thinning preserves source transitions without inventing gaps.

2. **Calendar display bucketing, gap boundaries, and source strokes** (`apps/web/lib/portfolio/nav.ts`, `apps/web/lib/portfolio/series.ts`; tested in `apps/web/workspace/timeline-axis.test.ts`, `apps/web/workspace/portfolio-value-lines.test.ts`, `apps/web/e2e/chart-tooltip.spec.ts`):
   - `observedNav` trims only leading and trailing empty slots so internal missing observations remain visible.
   - `historySeries` first buckets readings onto fixed UTC epoch intervals (`Math.floor(ms / interval)`) so overlapping ranges align across DST transitions and a single missed 10-minute observation never punches a hole in an otherwise populated `30min`/`1h`/`2h`/`4h` display bucket.
   - Adjacent daily-prefix observations are treated as contiguous daily records (within `<= 144` folded 10-minute steps, with folded weekends occupying one step), not as 143 missed intraday samples.
   - Genuine unobserved spans emit both leading and trailing `null` boundaries so numeric-axis hover finds a null inside the gap instead of snapping to a distant valid reading.
   - Only original readings are kept (first after a genuine display gap, then last in every populated bucket); values are never averaged or interpolated.
   - `historyGapSeries` connectors carry exact endpoints only (never estimated readings or filled areas).
   - `historySourceSeries` splits strokes at source boundaries: any edge touching an estimated reading is painted as `reconstructed` (sharing its adjacent broker endpoint), while missing slots break both strokes.

3. **Display-only line sampling** (`apps/web/lib/portfolio/line-sampling.ts`; tested in `apps/web/lib/portfolio/line-sampling.test.ts`):
   - `sampleLine` runs LTTB per bucket for silhouette points while also keeping each bucket's high and low, segment endpoints, and caller-named `keep` anchors.
   - Contiguous `null` runs collapse to a single `null` because one null suffices to break a stroke and gap connectors store their own exact endpoints. Callers keep raw observations for readout, risk math, and export.

4. **Chart-domain timeline, gap bridges, and money-outcome rules** (`apps/web/lib/chart-domain.ts`; tested in `apps/web/lib/chart-domain.test.ts`):
   - `1D` keeps every 10-minute observation; longer windows reduce display density without changing collection cadence (`sampleTimeBuckets` retains exact first and last observations).
   - `isPortfolioWeekendDisplayTimestamp` folds closed weekend hours out of London portfolio displays as a presentation rule without altering retained observations or cash flows.
   - `naturalCalendarTimeline` keeps missing buckets as `null` without inventing observations. `summarizeTimelineCoverage` excludes future buckets past the last observed reading from outage counts and ignores a single absent bucket by default (`minimumGapBuckets = 2`) so brief job delays do not raise outage alarms.
   - `gapAwareTimeSeries` inserts a `null` midpoint across unobserved recording gaps; `gapBridgeSegments` emits one isolated dashed bridge series per internal gap (leaving leading and trailing gaps open) so ECharts never joins two separate gaps across a real observed section.
   - `paddedPriceDomain` computes padded non-zero value bounds framing spot, option walls, max pain, and gamma flip levels so ECharts does not pull positive price axes down to zero.
   - `netPnlRate` and `rebaseMoneyOutcome` measure money-on-contributed-capital (not TWR or IRR); non-positive net contributions yield `null`. Window rebasing zeros the first visible point and rebuilds drawdown from the window's running P&L peak.
   - `stableMoneyRateBase` selects one stable denominator per window: opening `|nav|` when `>= 0.01`, falling back to max `|contributions|` so imported CFD proxies opening at zero do not divide by near-zero values.

5. **Drawdown, money basis, and calendar return compounding** (`apps/web/lib/portfolio/drawdown-episodes.ts`, `math.ts`, `money.ts`, `return-periods.ts`):
   - `drawdowns` leaves missing readings `null` without resetting the running peak high.
   - `drawdownEpisodes` operates on an already-computed drawdown series and closes any active episode as `"interrupted"` on missing observations because missing data cannot prove recovery.
   - `money.ts` `drawdownEpisode` breaks peak ties (`drawdown === 0`) in favour of the last observed high before the trough.
   - `portfolioMoney` applies the identical cash-flow-adjusted basis `(value - opening) - (flows - openingFlows)` across every valuation cadence.
   - `returnPeriods` compounds quarters and years only over contiguous, complete calendar months; an internal missing month yields `null` instead of a zero return.

6. **Prepared history encoding and exact instant lookup** (`apps/web/lib/portfolio/prepared.ts`; tested in `apps/web/lib/portfolio/prepared.test.ts`, `apps/web/lib/history-server.test.ts`):
   - `prepareHistory` computes `portfolioMoney` from every eligible observation **before** chart reduction.
   - `CompactTimeline` run-length-encodes calendar grid geometry separately from observations (never interpolating account data).
   - Thinned row indexes are the union of `historySeries` selections across value, net contributions, and all money arrays (preserving single-field gaps and cash-flow/source anchors), plus explicit inclusion of `drawdownEpisode.peak` and `trough` without changing other series' cadence.
   - `exactInstant` requires an ISO date-time with seconds, explicit offset (`Z` or `±HH:MM`), and a real calendar day (rejecting timezone-less values and JS `Date` rollovers like `30 February` or `24:00`).
   - `pnlsAt` looks up the first timestamped observation in `[instant, instant + SYNC_MS]` (`SYNC_MS = 5 * 60_000` ms, one live sync) from the full unthinned series on the period figure's cash-flow-adjusted basis, returning `null` if absent or non-exact. `PreparedHistory.openings` is included only when openings were requested.

7. **Cross-language parity fixtures** (`apps/web/lib/portfolio/parity/cases.ts`, `parity.test.ts`):
   - `hub/backend/tests/fixtures/portfolio_math/typescript.json` pins 230 accounting, source provenance, raw coverage, DST transition, and weekend-fold scenarios (no holiday calendar is used; bank holidays stay regular weekdays). Display-only stroke sampling remains in the web unit suite.
   - `hub/backend/tests/portfolio_math/test_typescript_parity.py` compares finite nonzero floating-point expectations with `math.isclose` (`abs_tol=1e-9`, `rel_tol=1e-12`). Integers and the sign of zero must match exactly.
   - Fixtures serialize one JSON case per line with losslessly compacted timeline geometry so Git diffs stay localized; the generator test uses a 60-second timeout for shared CI runners.

## Consequences

- Financial figures, opening-instant attribution P&L, and drawdown extrema remain exact and invariant across display density, thinning, and server time zone.
- Missing observations and reconstructed estimates are visually and numerically disclosed rather than smoothed or fabricated.
- Missing CFD FX evidence drops `household` views back to daily history instead of fabricating intraday totals.
- Any change to selection, bucketing, or math rules must update both languages and regenerate the 230-case parity fixture.
