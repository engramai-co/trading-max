# ADR-0079: Research Options Chain Pre-Market Masking and Encoding

## Status

Accepted

## Context

Before market open, upstream options chains emit contracts with zero bids and asks paired with placeholder implied volatility and Greeks. Plotting or printing those synthetic placeholders distorts volatility curves and misleads readers about live market pricing.

## Decision

- Mask implied volatility, delta, and gamma as `"—"` on unquoted contracts (`!(bid > 0 || ask > 0)`), and share `usableIv` across chain tables and volatility charts so near-zero placeholders never skew plotted curves ([research-options.tsx](../../apps/web/workspace/research-options.tsx), [research-options.test.ts](../../apps/web/workspace/research-options.test.ts)).
- Fix call/put side colours, reserve cobalt for the lead expiry alongside neutral dashed/dotted comparison expiries (`MAX_EXPIRIES`), render net gamma in neutral ink, and prefix `£` on GBP payoff readouts while leaving non-GBP currencies to the axis label.
- Keep `centreChain` as a stable module-level callback ref keyed by active chain configuration so re-renders do not re-centre scrolled tables unexpectedly.

## Consequences

- Pre-market options views favour explicit dashes over synthetic Greeks until a positive bid or ask appears.
- Adding comparison expiries requires supplying an additional distinct stroke pattern.
