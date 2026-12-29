# ADR-0087: Sectors Board Switch Resilience and Session Clock Caveats

## Status

Accepted

## Context

Regional market switches can fail mid-request, delayed feeds trail live clocks by 15–20 minutes, global `ranks` represent completed five-day sessions rather than today's live board, and native `popstate` scroll restoration runs before React restores drill-downs.

## Decision

- On failed market switches, retain `lastGood` under its *own* market identity, ignore the failed market's `grouping`/`sector` params, and use `keepPreviousData` solely for status markers ([sectors.tsx](../../apps/web/workspace/sectors.tsx)).
- Keep `""` as the valid key for `"Other"` subgroups and always pair tile/grouping URL updates with the active `market`.
- Restore tile focus on Back via `shownKey -> openedKey`, restore scroll in `requestAnimationFrame` after `popstate`, and store `globalMarketReturn` in `history.state` ([sectors.tsx](../../apps/web/workspace/sectors.tsx), [sectors-detail.tsx](../../apps/web/workspace/sectors-detail.tsx)).
- Under [ADR-0146](0146-decouple-operational-status-from-product-ui.md), omit refresh, unsettled snapshot and lag warnings from the session clock. Keep the session phase or unknown-calendar label, source details and a retry action for the requested market after a failed switch ([sectors-clock.tsx](../../apps/web/workspace/sectors-clock.tsx)).
- Pass `ranks: []` to `strongestGroup` on Global so five-day ranks never mix with today's session; sort ranked groups ahead of thin ones, label numeric tickers by company name, and drop unclassified GICS to company tiles ([global-sectors.tsx](../../apps/web/workspace/global-sectors.tsx), [sectors-data.ts](../../apps/web/workspace/sectors-data.ts), [sectors-map.tsx](../../apps/web/workspace/sectors-map.tsx)).

## Consequences

- Failed regional fetches leave the prior healthy market clearly labelled under its real name.
- `sectors.tsx` mounts map vs phone lists via `useBreakpoint("phone")` alongside responsive CSS visibility.
