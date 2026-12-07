# ADR-0056: Minimal Chart Reading Contract and Numeric Value Axes

## Status

Accepted

## Context

Putting provenance prose inside tooltips duplicates screen-reader output. Category axes snap to half-slots and distort downsampled spacing, while single connected series blur observed versus reconstructed intervals.

## Decision

- Keep source, basis, unit, and ETF source URLs on surrounding panels rather than plain-text readouts or hover tooltips; localize `time` (never raw ISO), omit redundant single-series labels, and share unsummarised `spoken` text across live regions, clipboard copy, and PNG export ([chart-readout.ts](../../apps/web/workspace/chart-readout.ts), [charts.tsx](../../apps/web/workspace/charts.tsx), [reading-card.tsx](../../apps/web/workspace/reading-card.tsx), [etf-data.ts](../../apps/web/workspace/etf-data.ts)).
- Require strictly ascending, gap-free `ChartReadout.positions` in `xAxisIndex: 0`, using `gap()` to suppress snapping across missing spans.
- Use numeric `type: "value"` timeline axes with intraday peak/trough/recovery markers spliced before daily closes and a trailing query-less `media` rule to restore label density when widening ([timeline-axis.ts](../../apps/web/workspace/timeline-axis.ts), [timeline-option.ts](../../apps/web/workspace/timeline-option.ts), [timeline-option.test.ts](../../apps/web/workspace/timeline-option.test.ts)).
- Pair each primary series with silent `observed`/`estimate` strokes and a gap-breaking `history-area:*` fill (omitting `history-estimate:*` on lone points); add a silent extent series in `percentile-band.tsx` so ECharts auto-scales around `markArea`/`markLine` ([percentile-band.tsx](../../apps/web/workspace/percentile-band.tsx)).

## Consequences

- `timeline-option.ts` still paints the return-comparison lower drawdown heading via canvas `graphic` (`cmt1-e-excuses.md`).
