# ADR-0076: Research Lens Loading, Upstream Search Gating, and Route Identity

## Status

Accepted

## Context

Live keystroke searches exhaust rate-limited upstream market-data providers, loose `placeholderData` leaks snapshots across access tiers, and dot-qualified symbols (`SEMI.AS`) collide if aliased to bare tickers.

## Decision

- Split initial `summary` loading from section-owned `full` detail; for public ETF `fundamentals` without quotes, compare quotes by `quoteObservedAt` and lazy-load `detail=profile` for peer links ([research.tsx](../../apps/web/workspace/research.tsx), [research-funds.tsx](../../apps/web/workspace/research-funds.tsx)).
- Retain `placeholderData` across `revision` refreshes only when `ticker`, `view`, `detail`, and `preview` access tier all match ([research-queries.ts](../../apps/web/workspace/research-queries.ts)).
- Filter the local index live while gating `/securities/search` on explicit submit, keeping the index open beneath `?find=` ([research-finder.tsx](../../apps/web/workspace/research-finder.tsx), [research-index.tsx](../../apps/web/workspace/research-index.tsx)).
- Resolve directory entries observe-only, returning `candidates` on exchange ambiguity; never alias dot-qualified symbols to bare tickers ([research-identity.ts](../../apps/web/workspace/research-identity.ts)).
- Retain legacy `"data"` Technical sub-tab ID and `initial` default section mapping for bookmarks, share universe `displayed` order with scoped `j`/`k` navigation, and support detached published-event citations via `eventId` ([research-reading.tsx](../../apps/web/workspace/research-reading.tsx), [research-universe.tsx](../../apps/web/workspace/research-universe.tsx), [research-cited-event.tsx](../../apps/web/workspace/research-cited-event.tsx)).

## Consequences

- Upstream search runs only on intentional submission, and tier changes never flash prior cached data.
- `SecurityHeader.heldValue`'s `directValueGbp ?? exposureGbp` fallback ([research-header.tsx](../../apps/web/workspace/research-header.tsx#L142)) is tracked in `cmt1-e-excuses.md`.
