# ADR-0070: Overview Return Attribution Reconciliation and Thresholds

## Status

Accepted

## Context

Overview displays return attribution (`dayDrivers`) across all ranges beneath the headline P&L. Mixing thinned chart points, unaligned openings, or conflated thresholds makes parts contradict the headline or hides genuine holding moves.

## Decision

- Compute the parts from raw amounts so they add up: `named + other === accountChange` when the residual is immaterial, or `named + other + unexplained === accountChange` when `unexplained` (`accountChange - explained`) is shown separately ([day-drivers.tsx](../../apps/web/workspace/day-drivers.tsx#L88-L107), [day-drivers.test.ts](../../apps/web/workspace/day-drivers.test.ts)). Each row is rounded to the penny on its own for display, so displayed rows need not add up to the displayed total (two holdings contributing £0.006 each show +£0.01 each against a +£0.01 total).
- Stay silent during cash-flow cutoffs, outside `SYNC_MS` account/observation alignment, or without explicit timestamp offsets (`driverOpenings` drops malformed instants silently so the chart still loads). Keep Friday's drivers for weekend observations of Friday's trading day, and anchor late openings to un-thinned opening P&L points (`DriverSpan`: 1D vs chained 5D).
- Keep three thresholds distinct ([day-drivers.tsx](../../apps/web/workspace/day-drivers.tsx#L21), [day-drivers.tsx](../../apps/web/workspace/day-drivers.tsx#L89-L106), [day-drivers.tsx](../../apps/web/workspace/day-drivers.tsx#L149-L155)):
  - **Named holdings & `Other` (`>= £0.005`):** filters `named` before sorting and slicing to `limit` (three by default; the overview headline passes two), and gates rendering of `Other`. Holdings beyond the limit fold into `Other`.
  - **Whole-strip silence (`MIN_EXPLAINED_GBP = £0.01`):** hides the strip (`null`) *only* when `!named.length && Math.abs(accountChange) < 0.01`.
  - **Unattributed residual (`max(£5, 25% × |accountChange|)`):** gates *only* whether `unexplained` renders as its own `Unattributed` tag (`other = explained - namedTotal`); below it, `unexplained` folds into `Other` (`other = accountChange - namedTotal`).
- For ranges longer than 5D, the daily replay supplies interest and fees unrelated to a security as `cashIncomeGbp`. This amount counts towards `explained` and is included in the calculation of `Other` ([ADR-0141](0141-historical-holding-attribution.md)).
- [OverviewDrivers](../../apps/web/workspace/overview.tsx#L419-L431) shows `"Holding attribution unavailable."` on [any range](../../apps/web/workspace/overview.tsx#L459-L471) when drivers are absent, no cash-flow cutoff applies and the absolute P&L is at least £5.

## Consequences

- The raw parts reconcile to the headline. Only the largest holdings up to `limit` are named; smaller contributors appear in `Other`.
- `£5` is duplicated in `day-drivers.tsx:98` and `overview.tsx:427`. Share one constant if ever tuned.
