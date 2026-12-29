# ADR-0094: Normalised Treemap Partitioning and WCAG AA Heat Contrast

## Status

Accepted

## Context

Squarifying directly on live pixel widths and quote strings jitters tile layout on price ticks, leaves sub-pixel seams, inflates narrow tiles via `border-box` padding, and erodes foreground contrast on saturated heat fills.

## Decision

- Partition weights in a normalised `100 × 100` square first for stable split order; keep a typography floor and zero-padding tier against `border-box` inflation, wrap on spaces only so single tokens and CJK titles stay unbroken, and mirror Tailwind's mixed `rem`/`px` budgets for SSR/Node parity ([tile-layout.ts](../../apps/web/workspace/tile-layout.ts), [tile-layout.test.ts](../../apps/web/workspace/tile-layout.test.ts)).
- Expand frames by `GAP` before squarifying and snap far edges to whole pixels for uniform internal seams; search aspect ratios with fixed sample moves so live ticks never relayout ([overview-sectors.tsx](../../apps/web/workspace/overview-sectors.tsx), [sectors-map.tsx](../../apps/web/workspace/sectors-map.tsx)).
- Keep an inclusive `FLAT_BAND` matching server breadth counts, bound `HEAT_MIN`/`HEAT_MIX` for WCAG AA contrast (`>= 4.5:1`), return `null` on edge arrow navigation to preserve page scroll, and keep disabled `<Tip describes={false}>` mounted ([sectors-data.ts](../../apps/web/workspace/sectors-data.ts), [sectors-data.test.ts](../../apps/web/workspace/sectors-data.test.ts)).

## Consequences

- The Overview world and sector treemaps memoize geometry by tile keys, weights rounded to five decimal places and localized labels. Live moves update the displayed figures independently.
- [tile-layout.test.ts](../../apps/web/workspace/tile-layout.test.ts#L218) passes `width: 185`, already below `"Consumer Discretionary"`'s base width; widening isolates shared-row clipping.
