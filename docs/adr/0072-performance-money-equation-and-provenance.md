# ADR-0072: Performance Money Equation and Reconstructed-History Provenance

## Status

Accepted

## Context

Multi-year performance series mix observed and reconstructed intervals, and rounding equation terms can create 1p drift. Flagging every point on mostly reconstructed series swamps tooltips, while hiding estimates misleads readers.

## Decision

- Compare rounded `moneyEquation` parts against unrounded figures, switching `=` to `≈` on rounding drift, and omit opening values and zero flows ([money-readings.ts](../../apps/web/workspace/money-readings.ts), [money-timeline-layout.ts](../../apps/web/workspace/money-timeline-layout.ts)).
- Show top-level estimate disclosure from `MATERIAL_ESTIMATE_SHARE` (plus endpoint presence), omitting `Metric`'s own `help` prop beside `EstimateTag` to prevent double triggers; reserve `HistoryCoverage` prose for pending cash flows ([history-coverage.tsx](../../apps/web/workspace/history-coverage.tsx), [performance-money.tsx](../../apps/web/workspace/performance-money.tsx)).
- Hide prose banners under `showHistoryEvidence={false}` while keeping dashed strokes and point flags; suppress per-point `"Estimate"` flags when mostly estimated (`>= 50%`) ([timeline-chart.tsx](../../apps/web/workspace/timeline-chart.tsx), [portfolio-value-lines.test.ts](../../apps/web/workspace/portfolio-value-lines.test.ts)).
- Style cumulative net deposits neutral dashed, `history-estimate:*` dashed in series colour (distinct from amber `EstimateTag` badges), and assign stable colour-and-dash pairs per benchmark ([performance-return-lines.ts](../../apps/web/workspace/performance-return-lines.ts)).
- Commit summary and `historyQuery` atomically, guard portalled menu clicks with `contains`, and lazy-load [history-records.tsx](../../apps/web/workspace/history-records.tsx) under a snapshot-pinned key ([performance.tsx](../../apps/web/workspace/performance.tsx)).
- Retain a previous range only within the same view, account scope and citation. Leaving a citation shows current data, a loading state or a retry action.

## Consequences

- Estimate disclosure stays proportional without redundant help triggers or noisy per-point flags.
