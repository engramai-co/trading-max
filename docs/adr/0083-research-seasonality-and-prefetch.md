# ADR-0083: Research Seasonality Carry-Forward and Idle Cache Pinning

## Status

Accepted

## Context

Multi-year seasonality overlays compare calendar days whose trading status shifts across weekends and holidays each year, while eagerly fetching and mounting heavy seasonality datasets slows initial research page load.

## Decision

- Carry `changeOnDay` values forward for up to four calendar days across weekends and holidays with union readout stops. List records by ascending year, own years first and benchmarks second. Gate reliability badges on `THIN_SAMPLE` ([research-seasonality.tsx](../../apps/web/workspace/research-seasonality.tsx), [research-seasonality.test.ts](../../apps/web/workspace/research-seasonality.test.ts)).
- Rank selected years newest first for the plot and readout, independently of picker order. Reserve cobalt for the latest selected own year. Each benchmark uses its year's rank for a distinct combination of colour and dash pattern ([picker regression](../../apps/web/workspace/seasonality-picker.test.ts)).
- Use roving `tabIndex` on the semantic `SeasonalityMatrix` table and nest accordion triggers inside headings per WAI-ARIA guidance ([research-seasonality.tsx](../../apps/web/workspace/research-seasonality.tsx), [research-technical.tsx](../../apps/web/workspace/research-technical.tsx)).
- Prefetch seasonality at low priority during idle time after `summaryReady`, defer mounting until entering the viewport, and keep benchmark data pinned in cache via a silent disabled `useQuery` (`enabled: false, notifyOnChangeProps: []`); synchronous print mounting is governed separately by [e-synchronous-print-sizing.md](0092-synchronous-print-sizing.md).

## Consequences

- Initial security views avoid paying seasonality render cost up front while still having cached benchmark series ready on scroll or print.
- Carry-forward stops cleanly after four calendar days so multi-week halts are not smoothed over.
