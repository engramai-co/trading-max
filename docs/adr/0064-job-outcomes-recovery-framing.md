# ADR-0064: Job History Collapsing and Recovery Framing

## Status

Accepted (7-day outcome summary retired by [ADR-0146](0146-decouple-operational-status-from-product-ui.md))

## Context

Background refreshes run every few minutes over a seven-day window. Listing every routine success buries genuine failures, while styling past failures that subsequent successful runs already cleared as active warnings causes alert fatigue.

## Decision

- Require newest-first input in `job-history.ts` so consecutive routine successes collapse cleanly around failures ([job-history.ts](../../apps/web/workspace/job-history.ts)).
- *(Retired by [ADR-0146](0146-decouple-operational-status-from-product-ui.md))* The seven-day job outcome summary and recovery framing previously lived in `apps/web/workspace/job-outcomes.tsx`; operational issue history now lives in `admin/`.

## Consequences

- Callers passing unsorted job lists to `job-history.ts` break routine-success grouping.
