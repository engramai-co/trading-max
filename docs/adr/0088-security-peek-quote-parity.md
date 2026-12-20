# ADR-0088: Security Peek Intraday Baseline and Quote Attribution

## Status

Accepted

## Context

`SecurityPeek` renders compact popovers beside holding and review rows. Plotting a multi-day daily-fallback series as if it were an intraday sparkline, tinting the sparkline opposite to the displayed daily move, or blurring broker snapshot changes with public market paths misleads readers scanning quick previews.

## Decision

- Align `SecurityPeek` intraday baselines to exchange time and suppress daily-fallback sparklines via `bars === session.length` ([security-peek.tsx](../../apps/web/workspace/security-peek.tsx)).
- Separate broker snapshot attribution from market-path attribution, keep `MarketQuoteBasis` and `DayPeek` in parity, and match the sparkline stroke colour to the displayed `move`.
- Prefer ISIN over ticker in `companyLogoSrc` so ambiguous funds sharing a ticker do not display the wrong logo ([foundation.tsx](../../apps/web/workspace/foundation.tsx)).

## Consequences

- When intraday exchange bars are incomplete or unavailable, the popover omits the sparkline rather than misrepresenting daily closes as today's session.
- Keyboard focus and pointer hover share a stable timer callback. Unmounting cancels pending changes.
