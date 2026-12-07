# ADR-0085: Review Decision Identity, Citation URLs, and Horizon Pinning

## Status

Accepted

## Context

Review links MaxAI citations to exact trade rows including dotted tickers (`SEMI.AS`, `BRK.B`) and duplicate listings. Mutable display names, post-filter ordinals, or background refetches break links, row identity, and active reading horizons.

## Decision

- Exclude CFD accounts (`"C"`) from `DecisionAccount` ([review-board.tsx](../../apps/web/workspace/review-board.tsx)).
- Assign `reviewOrdinal` in `scopedDecisions` in backend tool order (`[...decisions, ...unpricedBasketBuys]`) *before* client filtering or ranking ([review-board.tsx](../../apps/web/workspace/review-board.tsx#L118-L133)).
- Put `ticker` last in `decisionParam` (`date.side.ticker`) so dotted tickers parse cleanly; fail closed in `linkedDecision` on ambiguous un-ordinalled matches ([review-decisions.tsx](../../apps/web/workspace/review-decisions.tsx#L94-L106), [review-decisions.tsx](../../apps/web/workspace/review-decisions.tsx#L136-L140)).
- Track rows across refetches (`followDecision`) via immutable account code plus `reviewOrdinal`, and key lone rows in `decisionKeys` without mutable names, context, or indices ([review-decisions.tsx](../../apps/web/workspace/review-decisions.tsx#L112-L134)).
- Push history on scope/angle changes, await `runId === snapshotId` on pinned citations, suppress cross-account flashes via `previousForIdentity`, and pin `openingHorizon` in `useDecisionHorizon` (copying on release) ([review.tsx](../../apps/web/workspace/review.tsx)).

## Consequences

- Legacy fallbacks in `decisionKeys` (name + occurrence when `reviewOrdinal` is omitted) and `latestDecisions` (row count when `observingCount` is omitted) are tracked in `cmt1-e-excuses.md`.
