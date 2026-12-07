# ADR-0084: Review Counterfactual Evaluation and Pending Outcome States

## Status

Accepted

## Context

Scoring a same-day trade before a subsequent close fakes a £0 outcome, omitting dividends understates total return, and mismatched labels between rows and timeline points confuse readers.

## Decision

- Attach fills in `journalEntries` to the nearest same-ticker, same-side decision within ±2 days of UTC noon, suppressing shifts across simultaneous boundary fills ([review-board.tsx](../../apps/web/workspace/review-board.tsx)).
- Distinguish trades lacking a subsequent close (`observedDays < 1`) from genuine £0 flat outcomes in `observing`, and query `ModelAtDecision` at end of broker UTC trade day ([review-decisions.tsx](../../apps/web/workspace/review-decisions.tsx#L68-L70), [review-decisions.test.ts](../../apps/web/workspace/review-decisions.test.ts#L158-L179)).
- Express `verdictWord`, `decisionExtremes`, and `favourableCount` as dividend-inclusive GBP return relative to counterfactual non-trading, with whole-pound neutral `effectTone` ([review-decisions.tsx](../../apps/web/workspace/review-decisions.tsx#L64-L66), [review-decisions.tsx](../../apps/web/workspace/review-decisions.tsx#L170-L180), [review-evidence.tsx](../../apps/web/workspace/review-evidence.tsx)).
- Share the five-step `pendingOutcome` state machine (including `row.unpriced`) across rows and timeline readings ([review-decisions.tsx](../../apps/web/workspace/review-decisions.tsx#L142-L150)).

## Consequences

- Pre-`decisions-v3` fallbacks in `observing` (`returnToDate == null`) and `windowObserved` (`horizonComplete ?? effectHorizonGbp != null`) remain active for historical artifacts and are tracked in `cmt1-e-excuses.md`.
- Microsecond parsing for Safari 16.4 lives in [e-webkit-16-4-compatibility-floor.md](0098-webkit-16-4-compatibility-floor.md).
