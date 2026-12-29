# ADR-0084: Review Counterfactual Evaluation and Pending Outcome States

## Status

Accepted

## Context

Scoring a same-day trade before a subsequent close fakes a £0 outcome, omitting dividends understates total return, and mismatched labels between rows and timeline points confuse readers.

## Decision

- [`journalEntries`](../../apps/web/workspace/review-board.tsx#L188-L214) matches each fill to the nearest decision day for the same account, ticker and side within 48 hours of UTC noon. [Simultaneous first or last fills](../../apps/web/workspace/review-board.test.ts#L146-L178) suppress allocation shifts.
- [`ModelAtDecision`](../../apps/web/workspace/review-decisions.tsx#L859-L868) requests the latest eligible valuation model saved by the [end of that UTC day](../../hub/api/tests/test_valuation_notices.py#L266).
- [Score the net trade](../../hub/backend/src/trading_max/analytics/decision_review.py#L401-L443) against doing nothing. Multiply its GBP amount by the [dividend-inclusive close-to-close return](../../hub/backend/src/trading_max/analytics/decision_review.py#L78-L103), reversing the sign for sales. Use the GBP effect for [verdicts and favourable counts](../../apps/web/workspace/review-decisions.test.ts#L488-L503) and [ranking](../../apps/web/workspace/review-decisions.tsx#L358-L364). [Effects that round to £0](../../apps/web/workspace/review-decisions.test.ts#L128-L134) use neutral colour.
- [`observing`](../../apps/web/workspace/review-decisions.test.ts#L158-L173) distinguishes `observedDays < 1` from an observed £0 outcome. [Rows and timeline readings](../../apps/web/workspace/review-decisions.test.ts#L339-L383) share [`pendingOutcome`](../../apps/web/workspace/review-decisions.tsx#L133-L141). For a missing effect, show unavailable pricing, observing, progress towards the horizon, or awaiting data in that order.

## Consequences

- For [older artifacts](../../apps/web/workspace/review-decisions.test.ts#L174-L179), a missing `observedDays` makes `observing` check whether `returnToDate` is absent. A missing `horizonComplete` makes `windowObserved` check whether `effectHorizonGbp` is present.
- Microsecond parsing for Safari 16.4 lives in [e-webkit-16-4-compatibility-floor.md](0098-webkit-16-4-compatibility-floor.md).
