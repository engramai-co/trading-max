# ADR-0050: MaxAI Citation Identity, Origin Validation, and Routing

## Status

Accepted

## Context

Unchecked citation URLs risk off-origin navigation, mutable views (`/sectors`) cannot guarantee cited rows still exist, and drifting parameter order or unverified preview objects breaks reopening.

## Decision

- Restrict citation URL parsing to the reading origin ([evidence.ts](../../apps/web/workspace/assistant/evidence.ts), [citation.tsx](../../apps/web/workspace/assistant/citation.tsx)).
- Require immutable citation identity in `canReopen` (excluding `/sectors`), and pass previews on a private `[verifiedCitation]` symbol ([cards.tsx](../../apps/web/workspace/assistant/cards.tsx)).
- Normalize numeric citation args via JSON round-trip, serialize `ticker` before `analystView`, route row/decision events to `/research`, and reopen saved `research_headline` citations internally.
- Merge consecutive assistant messages only within turn boundaries; keep chart date segments in canonical order ([figures.ts](../../apps/web/workspace/assistant/figures.ts)).
- Separate exact timestamps from all-day/window precision, preserve published day on historical `/date` links, and group `/review` trade IDs by UTC ledger weekday.

## Consequences

- Mutable rankings cannot reopen stale cards as verified snapshots.
- Legacy `"ratings"` → `"actions"` aliasing in `recordHref` is tracked in `cmt1-e-excuses.md`.
