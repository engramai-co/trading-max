# ADR-0074: Research Analyst Target Split Rebasing and Earnings Cutoffs

## Status

Accepted

## Context

Analyst targets span stock splits, rating breakdowns can be incomplete, and tabs left open past exchange midnight retain passed earnings dates. Rebasing targets published *on* the split day double-adjusts new-share quotes.

## Decision

- Keep targets in native listing quote units and withhold consensus scores on incomplete rating distributions ([analyst-data.ts](../../apps/web/workspace/analyst-data.ts)).
- Rebase targets strictly where `splitDay > day` and complete split history exists between observations.
- Bound the Hub's authoritative `nextEarningsDate` (including explicit `null`) against `exchangeDate` in the quote exchange's time zone, falling back to UTC when missing or invalid ([analyst-data.ts](../../apps/web/workspace/analyst-data.ts#L190-L192), [research-analyst.tsx](../../apps/web/workspace/research-analyst.tsx#L559); [e-research-price-basis-and-clock.md](0081-research-price-basis-and-clock.md)).
- Enforce a minimum revision axis span, mark price history late only after `> 1` missed session, derive `Surprise` tone from rounded `gap`, separate broker wall-clock timestamps from session dates, and print per-cell `en-GB` currency on multi-currency `AnalystEstimates` ([research-expectations.tsx](../../apps/web/workspace/research-expectations.tsx), [research-forecasts.tsx](../../apps/web/workspace/research-forecasts.tsx)).

## Consequences

- The fallback when older Hub services omit `nextEarningsDate` is tracked in `cmt1-e-excuses.md` ([analyst-verdict.test.ts](../../apps/web/workspace/analyst-verdict.test.ts#L62)).
