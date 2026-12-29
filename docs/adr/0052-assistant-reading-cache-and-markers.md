# ADR-0052: MaxAI Reading Caches and Post-Layout Chart Markers

## Status

Accepted

## Context

Assistant-generated readings sit beside live Overview, Research, and Review surfaces whose underlying `snapshotId` can advance while a tab is unmounted. Key-moment markers depend on ECharts' painted coordinate system, which does not exist until after canvas layout completes.

## Decision

- [Overview](../../apps/web/workspace/assistant/overview.tsx) requests the latest saved daily or weekly brief across all investment accounts, even under an account filter. Follow-ups use the brief's original snapshot. Explicit generation uses the page snapshot.
- [Shared reading queries](../../apps/web/workspace/assistant/reading.ts) with a fixed `snapshotId` always refetch on mount. Disabled queries hide pending state. [Review digests](../../apps/web/workspace/assistant/review.tsx) check the cache first and require an explicit trigger to generate.
- [Research](../../apps/web/workspace/assistant/research-entry.tsx) reserves space for an earnings brief and keys its cache by ticker and snapshot. This query and the latest Overview brief have a one-minute stale time and poll every 30 seconds while enabled in the foreground.
- Position key-moment chart markers post-layout via ECharts `convertToPixel`, observing chart readiness with a `MutationObserver` rather than estimating pixel coordinates up front ([key-moments.tsx](../../apps/web/workspace/assistant/key-moments.tsx), [marker-layout.ts](../../apps/web/workspace/assistant/marker-layout.ts)).

## Consequences

- A saved Overview brief can predate the page snapshot. Changing the ticker or snapshot selects a separate earnings cache entry.
- Replacing ECharts or its readiness attribute requires updating the marker observer contract in `key-moments.tsx`.
