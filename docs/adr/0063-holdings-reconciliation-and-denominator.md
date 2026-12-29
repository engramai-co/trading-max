# ADR-0063: Holdings Reconciliation and Unnormalized Look-Through Denominator

## Status

Accepted

## Context

Re-scaling disclosed ETF constituents to 100% hides unmapped cash and partial disclosures; summing positions instead of reading broker summaries causes Holdings headers to disagree with Overview.

## Decision

- Keep `investedValueGbp` as the look-through denominator. For a positive invested value, show a company `remainder` when non-security value exceeds £0.05 and company weights sum to less than 100%. Its weight is the gap to 100%. Report unresolved exposure separately as `max(0, 1 - lookthroughCoveragePct)`. The 98% `COVERAGE_FLOOR` controls only the low GICS coverage notice. Normalize countries to ISO codes and keep raw `category` keys independent of localized labels ([company-allocation.ts](../../apps/web/workspace/company-allocation.ts), [look-through.tsx](../../apps/web/workspace/look-through.tsx)).
- Use plain lazy `<img>` for cached logos (retaining `@next/next/no-img-element` at [look-through.tsx](../../apps/web/workspace/look-through.tsx#L105)).
- Prefer broker account summaries over summing positions, prefer exchange closure dates (`dayChangeClosedOn ?? dayChangeDate`) while flagging cross-account date lag, sort `null` `dayChangeGbp` rows last in both orders, require uniform listing identity in `holdingValuation`, pin `positionAsOf` inside the open detail drawer, and freeze compact layout at print breakpoints ([holdings.tsx](../../apps/web/workspace/holdings.tsx), [holdings-data.ts](../../apps/web/workspace/holdings-data.ts), [holding-detail.tsx](../../apps/web/workspace/holding-detail.tsx), [holding-groups.ts](../../apps/web/workspace/holding-groups.ts), [holdings-layout.ts](../../apps/web/workspace/holdings-layout.ts)).

## Consequences

- Look-through shares reflect true coverage without inflating disclosed holdings.
- Only show a technical reading when every position resolves to the same research listing. Display symbols can identify different listings.
