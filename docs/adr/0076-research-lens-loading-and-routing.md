# ADR-0076: Research Lens Loading, Upstream Search Gating, and Route Identity

## Status

Accepted

## Context

Live keystroke searches exhaust rate-limited upstream market-data providers, loose `placeholderData` leaks snapshots across access tiers, and dot-qualified symbols (`SEMI.AS`) collide if aliased to bare tickers.

## Decision

- Split initial `summary` loading from section-owned `full` detail; for public ETF `fundamentals` without quotes, compare quotes by `quoteObservedAt` and lazy-load `detail=profile` for peer links ([research.tsx](../../apps/web/workspace/research.tsx), [research-funds.tsx](../../apps/web/workspace/research-funds.tsx)).
- Retain `placeholderData` across `revision` refreshes only when `ticker`, `view`, `detail`, and `preview` access tier all match ([research-queries.ts](../../apps/web/workspace/research-queries.ts)).
- In the [finder](../../apps/web/workspace/research-finder.tsx), filter the index catalogue as the user types. Submit to search securities with at least two trimmed characters. A `?find=` link opens the finder with its initial query already submitted, then removes the parameter. An open [index](../../apps/web/workspace/research-index.tsx) stays underneath.
- [Ticker previews](../../apps/web/workspace/research.tsx) independently query `/securities/search` once the directory loads. Require at least two characters and no ambiguous candidates. The ticker must be absent from the directory or marked as neither held nor watchlisted. Use only an exact ticker match from the response.
- Resolve directory entries observe-only, returning `candidates` on exchange ambiguity; never alias dot-qualified symbols to bare tickers ([research-identity.ts](../../apps/web/workspace/research-identity.ts)).
- Retain legacy `"data"` Technical sub-tab ID and `initial` default section mapping for bookmarks, share universe `displayed` order with scoped `j`/`k` navigation, and support detached published-event citations via `eventId` ([research-reading.tsx](../../apps/web/workspace/research-reading.tsx), [research-universe.tsx](../../apps/web/workspace/research-universe.tsx), [research-cited-event.tsx](../../apps/web/workspace/research-cited-event.tsx)).

## Consequences

- Editing the finder text alone triggers no new security search. The [Hub](../../hub/api/trading_max_api/watchlist.py) can serve cached results or exact watchlist hits without contacting a search provider. Lens placeholders stay within the same access tier.
- The holding badge uses the direct value in the directory, excluding indirect fund exposure.
