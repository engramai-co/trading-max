# ADR-0063: Holdings Reconciliation and Unnormalized Look-Through Denominator

## Status

Accepted

## Context

Re-scaling disclosed ETF constituents to 100% hides unmapped cash and partial disclosures; summing positions instead of reading broker summaries causes Holdings headers to disagree with Overview.

## Decision

- Preserve backend `investedValueGbp` as the allocation denominator with an explicit `remainder` slice rather than normalizing to 100%; derive unresolved exposure from `1 - lookthroughCoveragePct`, suppress rounding noise above `COVERAGE_FLOOR`, normalize countries to ISO codes, and decouple raw `category` keys from localized labels ([company-allocation.ts](../../apps/web/workspace/company-allocation.ts), [look-through-data.ts](../../apps/web/workspace/look-through-data.ts)).
- Use plain lazy `<img>` for cached logos (retaining `@next/next/no-img-element` at [look-through.tsx](../../apps/web/workspace/look-through.tsx#L105)).
- Prefer broker account summaries over summing positions, prefer exchange closure dates (`dayChangeClosedOn ?? dayChangeDate`) while flagging cross-account date lag, sort `null` `dayChangeGbp` rows last in both orders, require uniform listing identity in `holdingValuation`, pin `positionAsOf` inside the open detail drawer, and freeze compact layout at print breakpoints ([holdings.tsx](../../apps/web/workspace/holdings.tsx), [holdings-data.ts](../../apps/web/workspace/holdings-data.ts), [holding-detail.tsx](../../apps/web/workspace/holding-detail.tsx), [holding-groups.ts](../../apps/web/workspace/holding-groups.ts), [holdings-layout.ts](../../apps/web/workspace/holdings-layout.ts)).

## Consequences

- Look-through shares reflect true coverage without inflating disclosed holdings.
- Only show a technical reading when every position resolves to the same research listing. Display symbols can identify different listings.
