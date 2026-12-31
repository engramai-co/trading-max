# ADR-0071: Overview Atomic Snapshot Publication and Bounded Layout Cache

## Status

Accepted

## Context

Mid-scrub refreshes mix timestamps across panels, eager default-market fetches waste calls before stored preferences resolve, and storing monetary figures in `localStorage` leaks private data.

## Decision

- Commit Overview snapshot changes atomically, holding updates while `reading.active` during live scrubbing ([overview.tsx](../../apps/web/workspace/overview.tsx)).
- On onboarding balance confirmation, reset only the exact live summary query so historical snapshot caches stay warm ([local-onboarding-query.ts](../../apps/web/workspace/local-onboarding-query.ts)).
- Defer `useOverviewMarket` until stored preference resolves, share `["workspace-sectors", market]` with Markets, and restore focus across `GlobalPanel`/`SectorPanel` swaps ([overview-sectors.tsx](../../apps/web/workspace/overview-sectors.tsx)).
- On phones, give the loading placeholder and published balances the same font-relative minimum height. This reserves space for two balance rows before a layout is cached and lets longer amounts wrap.
- Persist only non-sensitive layout geometry in `localStorage` under a bounded per-workspace key budget, written only after genuine non-manual network successes guarded by generation tokens, bridged pre-hydration via `--mx-boot-*` ([overview-layout.ts](../../apps/web/workspace/overview-layout.ts)).
- Clear both layout copies when a fresh summary confirms an empty account. Rotate the generation with `crypto.getRandomValues` so HTTP sessions can invalidate older tabs.

## Consequences

- The layout cache prevents jumps on initial paint and stores no balances or holdings. The separate query cache persists account snapshots in `localStorage` under [ADR-0106](0106-web-caching-prewarm-publications-and-health.md).
