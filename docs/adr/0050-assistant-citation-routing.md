# ADR-0050: MaxAI Citation Identity, Origin Validation, and Routing

## Status

Accepted

## Context

Unchecked citation URLs risk off-origin navigation, mutable views (`/sectors`) cannot guarantee cited rows still exist, and drifting parameter order or unverified preview objects breaks reopening.

## Decision

- Build internal paths from known [evidence destinations](../../apps/web/workspace/assistant/evidence.ts). [Publisher links](../../apps/web/workspace/assistant/citation.tsx) can open externally in a new tab with `noreferrer`. Accept only HTTP(S) URLs without credentials. A saved `research_headline` with a snapshot opens its internal record.
- Require immutable citation identity in `canReopen` (excluding `/sectors`), and pass previews on a private `[verifiedCitation]` symbol ([cards.tsx](../../apps/web/workspace/assistant/cards.tsx)).
- The [Hub](../../hub/api/trading_max_api/agent/tools.py) serializes bound argument values as strings. For completed tools, the browser overlays `bound_arguments` on the input and keeps string values. It drops unbound numbers except for numeric `cursor` and `limit` inputs on `upcoming_events` and `news_and_events`, which it converts to strings.
- Serialize `ticker` before `analystView` and route row and decision event links to `/research`.
- Merge consecutive assistant messages only within turn boundaries; keep chart date segments in canonical order ([figures.ts](../../apps/web/workspace/assistant/figures.ts)).
- Separate exact timestamps from all-day/window precision, preserve published day on historical `/date` links, and group `/review` trade IDs by UTC ledger weekday.

## Consequences

- Mutable rankings cannot reopen stale cards as verified snapshots.
- Analyst event citations address the published `events` or `actions` section directly.
