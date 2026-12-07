# ADR-0064: Job History Collapsing and Recovery Framing

## Status

Accepted

## Context

Background refreshes run every few minutes over a seven-day window. Listing every routine success buries genuine failures, while styling past failures that subsequent successful runs already cleared as active warnings causes alert fatigue.

## Decision

- Require newest-first input in `job-history.ts` so consecutive routine successes collapse cleanly around failures ([job-history.ts](../../apps/web/workspace/job-history.ts)).
- Treat a failure cause followed by successful runs of the same scope (`recovery` returning non-null) as resolved history (neutral ink) rather than an active warning alarm ([job-outcomes.tsx](../../apps/web/workspace/job-outcomes.tsx#L36-L42), [job-outcomes.tsx](../../apps/web/workspace/job-outcomes.tsx#L82), [job-outcomes.test.ts](../../apps/web/workspace/job-outcomes.test.ts)).

## Consequences

- Callers passing unsorted job lists to `job-history.ts` break routine-success grouping.
- `recovery`'s `cause.succeededAfter ?? 0` guard for older Hub services omitting `succeededAfter` ([job-outcomes.tsx](../../apps/web/workspace/job-outcomes.tsx#L37)) remains active for backward compatibility and is tracked for retirement in the CMT-1E Excuse checklist (`cmt1-e-excuses.md`).
