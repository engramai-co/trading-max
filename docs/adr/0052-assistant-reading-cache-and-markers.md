# ADR-0052: MaxAI Reading Caches and Post-Layout Chart Markers

## Status

Accepted

## Context

Assistant-generated readings sit beside live Overview, Research, and Review surfaces whose underlying `snapshotId` can advance while a tab is unmounted. Key-moment markers depend on ECharts' painted coordinate system, which does not exist until after canvas layout completes.

## Decision

- Keep Overview briefs scoped to the household even when the user filters Overview to a single account ([overview-brief.ts](../../apps/web/workspace/assistant/overview-brief.ts)).
- Force `refetchOnMount: "always"` on reading queries for `snapshotId` consistency, mask TanStack Query v5's disabled `isPending` state, reserve placeholder height on research entry to prevent layout shift, and keep Review digests cache-first behind an explicit trigger ([reading.ts](../../apps/web/workspace/assistant/reading.ts), [research-entry.tsx](../../apps/web/workspace/assistant/research-entry.tsx), [review.tsx](../../apps/web/workspace/assistant/review.tsx)).
- Position key-moment chart markers post-layout via ECharts `convertToPixel`, observing chart readiness with a `MutationObserver` rather than estimating pixel coordinates up front ([key-moments.tsx](../../apps/web/workspace/assistant/key-moments.tsx), [marker-layout.ts](../../apps/web/workspace/assistant/marker-layout.ts)).

## Consequences

- Remounting a reading view checks freshness against the current snapshot instead of displaying stale prose from a prior run.
- Replacing ECharts or its readiness attribute requires updating the marker observer contract in `key-moments.tsx`.
