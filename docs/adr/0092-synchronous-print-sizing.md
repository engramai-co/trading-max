# ADR-0092: Synchronous Pre-Print Chart Mounting and Sizing

## Status

Accepted

## Context

Below-the-fold charts and earlier review phase batches mount lazily or collapse during normal browsing to protect initial load performance. Browsers paginate immediately after `beforeprint` returns, so asynchronous React renders or animated ECharts resizes produce blank boxes or clipped canvases in printed output and PDFs.

## Decision

- On `beforeprint`, mount cached `DeferredPlot` instances and deferred seasonality charts synchronously via React `flushSync`, apply the fixed print-width attribute (`data-print-sizing`), and run a zero-duration ECharts `resize()` before pagination begins ([research-reading.tsx](../../apps/web/workspace/research-reading.tsx), [research-technical.tsx](../../apps/web/workspace/research-technical.tsx), [research-seasonality.tsx](../../apps/web/workspace/research-seasonality.tsx)).
- Print a cold seasonality section only from data matching the displayed summary. If that data is missing at print time, replace the placeholder with a short notice. The section exposes its matching-data state for PDF checks, independent of scroll position and pending background requests.
- Expand collapsed earlier `Phases` batches via `flushSync` on `beforeprint` and restore the pre-print state on `afterprint` ([review-perspectives.tsx](../../apps/web/workspace/review-perspectives.tsx)).

## Consequences

- Printing blocks the main thread briefly to commit and measure charts, in exchange for complete, unclipped vector/canvas output.
- Because this record is separate from chart sanitization and axis contracts, moving to native CSS/server print rendering supersedes only this ADR.
