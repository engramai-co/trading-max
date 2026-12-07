# ADR-0065: Browser-Local Storage for Research Index Lists

## Status

Accepted

## Context

Stocks and funds in a user's research list are persisted by the Hub service, whereas saved market indices have historically lived only in browser `localStorage` under the spelling `trading_max-research-indexes`.

## Decision

- Keep saved research indices in browser `localStorage` under the existing `savedIndexKey` (`trading_max-research-indexes`), preserving the historical `indexes` spelling so existing browsers do not lose their saved list ([listed-indices.ts](../../apps/web/workspace/listed-indices.ts), [market-indices-data.ts](../../apps/web/workspace/market-indices-data.ts)).

## Consequences

- Saved indices remain per-browser rather than syncing across devices through the Hub.
- Migrating indices to Hub storage later will require either a one-time client import from `trading_max-research-indexes` or an explicit retirement step.
