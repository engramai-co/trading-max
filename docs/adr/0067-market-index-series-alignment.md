# ADR-0067: Cross-Market Benchmark Index Alignment and Holiday Gaps

## Status

Accepted

## Context

Weekly Yahoo Finance bars on different regional exchanges can end on different weekdays, and single-market holidays create dates where one index traded and its peer did not. Carrying prices forward or treating peer-only dates as missing gaps either fabricates closes or breaks healthy series lines.

## Decision

- Snap `MAX`-range weekly bars to Sunday UTC so observed closes align within the same calendar week without inventing prices ([market-indices-data.ts](../../apps/web/workspace/market-indices-data.ts)).
- Distinguish `null` (explicit missing gap that breaks strokes) from `undefined` (peer-only trading slot such as a single-market holiday that leaves the other market's stroke unbroken).
- Outside `1D`, `1W`, `1M` and `MAX`, validate equal lengths, positive starting values, no gaps and identical strictly increasing timestamps. When these checks pass, rebase both series to 100 in a second linear pass. Otherwise align by slot and start at the first shared positive observation.
- Label finished global index sessions with MSCI `referenceDate` rather than shifted local dates, retain cached `(range, currency)` pairs across loads and errors, and drive the x-axis with numeric slots rather than materializing tens of thousands of category strings ([market-indices.tsx](../../apps/web/workspace/market-indices.tsx)).

## Consequences

- Comparing indexes across regions never fabricates holiday prices or falsely fractures continuous feeds.
- Weekly `MAX` slots represent calendar-week groupings rather than identical exchange close timestamps.
