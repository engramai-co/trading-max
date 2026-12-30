# ADR-0064: Job History Collapsing and Recovery Framing

## Status

Accepted (7-day outcome summary retired by [ADR-0146](0146-decouple-operational-status-from-product-ui.md))

## Context

Settings shows recent updates and the scopes that still need attention. Frequent successes can push failures out of the recent list. A failed update can also remain in history after a successful retry.

## Decision

- [Settings](../../apps/web/lib/health-server.ts#L150-L154) requests up to 12 recent [non-system jobs](../../hub/api/trading_max_api/typed_jobs.py#L1298-L1303), newest first by [creation time](../../hub/backend/src/trading_max/infrastructure/job_queue.py#L294-L301).
- In the default [All statuses view](../../apps/web/workspace/settings-updates.tsx#L533-L609), [`collapseRoutineRuns`](../../apps/web/workspace/job-history.ts) keeps every non-success and the newest success per scope. Its `repeats` counts each additional success for that scope in the returned list, [even across failures](../../apps/web/workspace/job-history.test.ts). Filtering by status or selecting **Show every update** shows individual matching runs.
- [Scopes needing attention](../../apps/web/lib/health.ts#L52-L58) uses `latestTerminalJobs`, which tracks the [last completed job per scope](../../hub/backend/src/trading_max/infrastructure/job_queue.py#L307-L325) independently of recent history, excluding system jobs and cancellations. A failure or interruption stays visible through a queued or running retry. [Success in that scope](../../hub/api/tests/test_api_boundaries.py#L202-L233) clears the warning.
- [ADR-0146](0146-decouple-operational-status-from-product-ui.md) retired the product's seven-day outcome summary and recovery display. The [Hub outcomes API](../../hub/api/trading_max_api/routes/operations.py#L58-L64) remains available. Admin tracks [issue history](../../admin/src/trading_max_admin/probe.py#L77-L100) and reports [recoveries and monitoring gaps](../../admin/tests/test_monitor.py#L51-L77).

## Consequences

- The first success encountered supplies the receipt for its scope. Passing unsorted jobs can show an older receipt even when the count is correct.
