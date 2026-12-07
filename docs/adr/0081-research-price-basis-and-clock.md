# ADR-0081: Research Authoritative Price Basis and Exchange Session Clock

## Status

Accepted

## Context

Research combines broker snapshots with public market quotes. Loose ticker matching risks `.L` cross-listing or 100× `GBX`/`GBP` errors; mixing fields across snapshots corrupts staleness; long JS timers stall across OS sleep; and defaulting an unknown exchange zone to `Europe/London` shifts dates by one day during BST (e.g. `23:30Z`).

## Decision

- Require strict listing and currency equality in `basisPrice` (rejecting `.L` aliases, `GBX`/`GBP` mismatches, and diverging multi-line holdings); fall back atomically to one complete lens record in `lensFallback` ([research-price-basis.ts](../../apps/web/workspace/research-price-basis.ts), [research-price-basis.test.ts](../../apps/web/workspace/research-price-basis.test.ts)).
- Use server session schedules: expired schedules (`now >= until`) fail closed for staleness, unknown exchanges fail open, and date-only bars undergo no zone shift. Accept `previousClose` only from the immediately preceding session, reuse the 30-minute broker late margin for pre-close coverage, and fall back to the prior weekday on expired schedules while retaining later closes ([technical-diagnosis.ts](../../apps/web/workspace/technical-diagnosis.ts#L32-L40)).
- Resolve exchange calendar dates (`YYYY-MM-DD`) in `exchangeDate` using the quote exchange's IANA zone, falling back to **UTC** (`now.toISOString().slice(0, 10)`) — **not** `Europe/London` — when missing or invalid ([research-clock.ts](../../apps/web/workspace/research-clock.ts#L20-L38), [research-clock.test.ts](../../apps/web/workspace/research-clock.test.ts#L14-L20); see [e-workspace-calendar-and-timezone-fallbacks.md](0099-workspace-calendar-and-timezone-fallbacks.md)).
- Drive `useLensRefresh` via 60-second polling plus window `focus` checks so OS sleep cannot delay rollover ([research-clock.ts](../../apps/web/workspace/research-clock.ts#L9-L16), [research-clock.ts](../../apps/web/workspace/research-clock.ts#L51-L65)).

## Consequences

- Ambiguous holdings fall back to the market lens instead of guessing across units or listings.
- Unknown exchange zones refresh lenses, earnings cutoffs, and technical dates deterministically at UTC midnight.
