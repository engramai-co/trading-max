# ADR-0083: Research Seasonality Carry-Forward and Idle Cache Pinning

## Status

Accepted

## Context

Multi-year seasonality overlays compare calendar days whose trading status shifts across weekends and holidays each year, while eagerly fetching and mounting heavy seasonality datasets slows initial research page load.

## Decision

- Carry `changeOnDay` values forward within a bounded window across weekends and holidays with union readout stops, sort own years then benchmarks ascending, reserve cobalt strictly for the latest own year alongside distinct stroke/dash patterns, and gate reliability badges on `THIN_SAMPLE` ([research-seasonality.tsx](../../apps/web/workspace/research-seasonality.tsx), [research-seasonality.test.ts](../../apps/web/workspace/research-seasonality.test.ts)).
- Use roving `tabIndex` on the semantic `SeasonalityMatrix` table and nest accordion triggers inside headings per WAI-ARIA guidance ([research-seasonality.tsx](../../apps/web/workspace/research-seasonality.tsx), [research-technical.tsx](../../apps/web/workspace/research-technical.tsx)).
- Prefetch seasonality at low priority during idle time after `summaryReady`, defer mounting until entering the viewport, and keep benchmark data pinned in cache via a silent disabled `useQuery` (`enabled: false, notifyOnChangeProps: []`); synchronous print mounting is governed separately by [e-synchronous-print-sizing.md](0092-synchronous-print-sizing.md).

## Consequences

- Initial security views avoid paying seasonality render cost up front while still having cached benchmark series ready on scroll or print.
- Carry-forward stops cleanly after four calendar days so multi-week halts are not smoothed over.
