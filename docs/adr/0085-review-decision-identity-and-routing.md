# ADR-0085: Review Decision Identity, Citation URLs, and Horizon Pinning

## Status

Accepted

## Context

Review links MaxAI citations to exact trade rows including dotted tickers (`SEMI.AS`, `BRK.B`) and duplicate listings. Mutable display names, post-filter ordinals, or background refetches break links, row identity, and active reading horizons.

## Decision

- Exclude CFD accounts (`"C"`) from `DecisionAccount` ([review-board.tsx](../../apps/web/workspace/review-board.tsx)).
- Assign `reviewOrdinal` in `scopedDecisions` in backend tool order (`[...decisions, ...unpricedBasketBuys]`) *before* client filtering or ranking ([review-board.tsx](../../apps/web/workspace/review-board.tsx#L118-L133)).
- Keep the ticker last in [`decisionParam`](../../apps/web/workspace/review-decisions.tsx#L94-L106) so dotted tickers survive parsing. Within the selected account, use the zero-based ordinal among matches for the date, side and ticker. Without an ordinal, [`linkedDecision`](../../apps/web/workspace/review-decisions.tsx#L127-L131) requires [exactly one match](../../apps/web/workspace/review-decisions.test.ts#L315-L324).
- Track rows across refetches (`followDecision`) via immutable account code plus `reviewOrdinal`, and key lone rows in `decisionKeys` without mutable names, context, or indices ([review-decisions.tsx](../../apps/web/workspace/review-decisions.tsx#L112-L134)).
- [Push browser history](../../apps/web/workspace/review.tsx#L122-L134) on scope and angle changes. [Pinned citations](../../apps/web/workspace/review.tsx#L136-L161) wait for a successful, finished request with `runId === snapshotId`. Live reviews retain results only for the same scope. An explicit `reviewWindow` takes precedence over the [per-decision choice](../../apps/web/workspace/review-decisions.tsx#L798-L819). Keep the opening window across refetches and [copy the displayed window to the account on release](../../apps/web/workspace/review.tsx#L326-L330).

## Consequences

- Colliding rows keep their published order through `reviewOrdinal`. If `observingCount` is absent, [`latestDecisions` counts observing rows](../../apps/web/workspace/review-decisions.test.ts#L238-L247) even when several share one ticker.
