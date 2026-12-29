# ADR-0069: Overview Holdings Ledger Grouping, Tinting, and Donut Geometry

## Status

Accepted

## Context

Late signals jump row order, sub-penny noise tints displayed zeros, neutral rows lack individual palette colours, and a 100% single-segment SVG `0..2π` arc collapses to zero length.

## Decision

- Group accounts by resolved research ticker, listing market and fund ISIN. Only positions in the same group share a name, quote, signals, research link and coloured segment. Show qualified tickers when display symbols collide. Keep unresolved positions separate and link to Holdings ([holding-groups.ts](../../apps/web/workspace/holding-groups.ts)).
- Calculate weights excluding cash only when the snapshot provides every position's portfolio allocation. Order asset-class groups by total value so late signals never reorder rows ([overview-holdings-data.ts](../../apps/web/workspace/overview-holdings-data.ts)).
- Weight merged multi-account `dayMove` by implied opening value (`dayChangeGbp / dayChangePct`), falling back to the largest position. Mark a listing closed only when every position in its group is closed.
- Suppress `changeClass` tint within half a ULP of displayed zero; map neutral (`colour === null`) rows onto one shared `REST` slice while showing the hovered row's own ticker and weight in the donut centre ([overview-holdings.tsx](../../apps/web/workspace/overview-holdings.tsx)).
- Keep one native `<a>` per row with click delegation guarded by `contains(target)` against portalled `SecurityPeek` events.
- Draw a 100% single-segment SVG donut as two semicircles; disable ECharts' floating tooltip in `AllocationComposition` in favour of its static centre readout ([allocation-composition.tsx](../../apps/web/workspace/allocation-composition.tsx)).

## Consequences

- Hovering a neutral row intentionally highlights sibling neutral rows sharing `REST`.
- The chart hook attaches hover and exit listeners when the allocation chart is ready.
