# ADR-0072: Performance Money Equation and Reconstructed-History Provenance

## Status

Accepted

## Context

Multi-year performance series mix observed and reconstructed intervals, and rounding equation terms can create 1p drift. Flagging every point on mostly reconstructed series swamps tooltips, while hiding estimates misleads readers.

## Decision

- [Period net P&L](../../apps/web/lib/portfolio/money.ts) is the change in account value less the change in cumulative net deposits for the selected scope. [`prepareHistory`](../../apps/web/lib/portfolio/prepared.ts) calculates it before thinning chart points. Unknown flows stay unknown. Pending deposits or withdrawals can limit the period to the [last verified observation](../../apps/web/workspace/portfolio-value-lines.test.ts).
- The [Money & P&L summary](../../apps/web/workspace/performance-money.tsx) shows opening value + net deposits + net P&L = ending value when all four amounts are known, including zero deposits. [moneyEquation](../../apps/web/workspace/money-readings.ts) rounds each term separately to pence and uses `≈` when the displayed sum differs from the displayed ending value ([rounding test](../../apps/web/workspace/money-readings.test.ts)).
- The [chart readout](../../apps/web/workspace/timeline-reading.test.ts) leads with period net P&L, omits zero drawdown and shows no separate opening row. In GBP it shows cumulative deposits with period movement as detail only when nonzero at penny precision. Percentage mode divides changes by a positive opening value and keeps the P&L amount as detail.
- [EstimateTag](../../apps/web/workspace/history-coverage.tsx) appears for any reconstructed point supplied to the summary, including a single [interior estimate on Overview](../../apps/web/e2e/overview-phone.spec.ts) when P&L is available. The label prioritizes opening, then latest, then estimated share. The 25% materiality calculation does not gate the tag. In Money & P&L the tag carries the metric help.
- [TimelineChart](../../apps/web/workspace/timeline-chart.tsx) flags individual estimates only below 50% reconstructed points. “After gap” takes priority. [Overview](../../apps/web/workspace/overview.tsx) hides the source legend and exact records with `showHistoryEvidence={false}`, while keeping point flags, [dashed strokes](0056-chart-readout-and-value-axes.md) and the separate pending cash-flow notice.
- Draw [cumulative net deposits](../../apps/web/workspace/portfolio-value-lines.ts) as a neutral dashed step line and estimated segments in their series colour. Give each [benchmark](../../apps/web/workspace/performance-return-lines.ts) a stable colour and dash pattern.
- [Performance](../../apps/web/workspace/performance.tsx) commits the summary and history together. Opening [exact observations](../../apps/web/workspace/history-records.tsx) loads a page keyed by run, range, scope, page and citation mode.
- Retain a previous range only within the same view, account scope and citation. [Leaving a citation](../../apps/web/workspace/performance-history.test.ts) shows current data, a loading state or a retry action.

## Consequences

- Estimate disclosure stays proportional without redundant help triggers or noisy per-point flags.
