# ADR-0088: Security Peek Intraday Baseline and Quote Attribution

## Status

Accepted

## Context

`SecurityPeek` renders compact popovers beside holding and review rows. Plotting a multi-day daily-fallback series as if it were an intraday sparkline, tinting the sparkline opposite to the displayed daily move, or blurring broker snapshot changes with public market paths misleads readers scanning quick previews.

## Decision

- For [`DayPeek`](../../apps/web/workspace/security-peek.tsx), discard missing and non-finite closes. Use the exchange date of the last remaining bar. Prepend the last close from an earlier date when available, excluding it from the session count. A market move needs a nonzero earlier close.
- Separate broker snapshot attribution from market-path attribution, keep `MarketQuoteBasis` and `DayPeek` in parity, and match the sparkline stroke colour to the displayed `move`.
- Pass the ISIN when available in [`companyLogoSrc`](../../apps/web/workspace/foundation.tsx). The proxy can still fall back to the ticker ([ADR-0101](0101-company-logo-proxy-resolution-and-safety.md)).

## Consequences

- Draw the sparkline with at least two finite closes on that date. A [missing 09:45 close between 09:30 and 10:00](../../apps/web/workspace/security-peek.test.ts) still leaves two points.
- One close, including a daily fallback, can supply a price and a move against an earlier close without a sparkline. With no valid closes, omit the path and show `—` for the market price after loading. A supplied broker snapshot still provides its own price and move.
- [Overview holdings](../../apps/web/workspace/overview-holdings.tsx) pass a separate `session` to `SessionPeek` and bypass these market-path rules.
- Keyboard focus and pointer hover share a stable timer callback. Unmounting cancels pending changes.
