# ADR-0078: Research OHLC Candle Gaps, Defaults, and 404 Clearing

## Status

Accepted

## Context

Price feeds contain partial OHLC bars and cross closures. Breaking strokes on overnight closures fabricates gap warnings without a calendar, while keeping a prior security's plot after a 404 mislabels the rejected symbol.

## Decision

- Emit candles in ECharts `[open, close, low, high]` order with per-bar `null` degradation ([research-price-candles.ts](../../apps/web/workspace/research-price-candles.ts), [research-price-candles.test.ts](../../apps/web/workspace/research-price-candles.test.ts)).
- Anchor intraday changes to the prior session's close and daily candles bar-over-bar; break missing-bar strokes only within the same intraday `localDay`.
- Keep security chart default interval (`15m`) independent of portfolio NAV cadence, applying `incompletePriceRange`'s grace window before flagging truncation ([research-price-settings.ts](../../apps/web/workspace/research-price-settings.ts)).
- Keep `chartNumber` display-only, print years on every leading partial-year month against start-tick culling, clear retained chart/key-moment state on 404, prioritize hovered-pane indicators in readouts, and start volume bars at zero ([research-chart-format.ts](../../apps/web/workspace/research-chart-format.ts), [research-price.tsx](../../apps/web/workspace/research-price.tsx), [research-technical.tsx](../../apps/web/workspace/research-technical.tsx)).

## Consequences

- Overnight closures stay unbroken, and invalid tickers clear stale plots immediately.
