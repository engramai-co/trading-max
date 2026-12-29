# ADR-0074: Research Analyst Target Split Rebasing and Earnings Cutoffs

## Status

Accepted

## Context

Analyst targets span stock splits, rating breakdowns can be incomplete, and tabs left open past exchange midnight retain passed earnings dates. Rebasing targets published *on* the split day double-adjusts new-share quotes.

## Decision

- Keep targets in native listing quote units and withhold consensus scores on incomplete rating distributions ([analyst-data.ts](../../apps/web/workspace/analyst-data.ts)).
- Rebase targets only with complete split history and only for `day < splitDay <= through`. The [Hub](../../hub/api/trading_max_api/research_prices.py) derives split events from the same Yahoo `Stock Splits` rows as the [price points](../../hub/backend/src/trading_max/research/technical.py). [`targetSplitScale`](../../apps/web/workspace/analyst-data.ts) checks date coverage and positive ratios for known splits. These checks cannot detect an event omitted by the provider.
- Bound the Hub's authoritative [`nextEarningsDate`](../../apps/web/workspace/analyst-data.ts#L180-L189) (including explicit `null`) against [`exchangeDate`](../../apps/web/workspace/research-clock.ts#L20-L38) in the quote exchange's time zone, falling back to UTC when missing or invalid ([research-analyst.tsx](../../apps/web/workspace/research-analyst.tsx#L559-L560), [ADR-0081](0081-research-price-basis-and-clock.md)).
- Enforce a minimum revision axis span, mark price history late only after `> 1` missed session, derive `Surprise` tone from rounded `gap`, separate broker wall-clock timestamps from session dates, and print per-cell `en-GB` currency on multi-currency `AnalystEstimates` ([research-expectations.tsx](../../apps/web/workspace/research-expectations.tsx), [research-forecasts.tsx](../../apps/web/workspace/research-forecasts.tsx)).

## Consequences

- The client never infers a replacement report date from events or the fundamentals calendar.
