# ADR-0056: Minimal Chart Reading Contract and Numeric Value Axes

## Status

Accepted

## Context

Putting provenance prose inside tooltips duplicates screen-reader output. Category axes snap to half-slots and distort downsampled spacing, while single connected series blur observed versus reconstructed intervals.

## Decision

- Keep source, basis, unit and ETF links on surrounding panels. Localize readout times and omit redundant single-series labels. [Plot](../../apps/web/workspace/plot.tsx) uses [readingText](../../apps/web/workspace/chart-readout.ts) for announcements and copying, preferring `spoken` rows when supplied. [PNG export](../../apps/web/workspace/chart-export.ts) takes the first three lines.
- [Timeline readings](../../apps/web/workspace/timeline-reading.ts) list only positions with data, in ascending order on axis 0. Positions can skip slots. Inside a known gap, `Plot` reports the missing interval without snapping to a neighbour.
- [Timeline options](../../apps/web/workspace/timeline-option.ts) use a numeric value axis for calendar slots and a time axis for timestamps without a calendar. The daily Money & P&L chart inserts missing intraday peak, trough and recovery marker rows before their day's close. A final unconditional `media` rule restores label density on wider screens.
- With only observations, the primary line draws its own stroke. If any observation is reconstructed, hide the primary strokes and add silent `history-observed:*` series. Draw dashed `history-estimate:*` only for [connected segments](../../apps/web/lib/portfolio/series.ts) with at least one estimated endpoint. A lone point cannot form a segment.
- Add a silent `history-area:*` fill only for lines with `area` enabled and at least three non-null values. Break the fill at gaps ([timeline tests](../../apps/web/workspace/timeline-option.test.ts)). The [percentile band](../../apps/web/workspace/percentile-band.tsx) uses a separate invisible extent series to include band bounds in autoscaling.

## Consequences

- Timeline pane headings are HTML overlays aligned to the chart grids so readers can navigate them outside the canvas.
