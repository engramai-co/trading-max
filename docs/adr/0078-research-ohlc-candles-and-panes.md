# ADR-0078: Research OHLC Candle Gaps, Defaults, and 404 Clearing

## Status

Accepted

## Context

Price feeds contain partial OHLC bars and cross closures. Breaking strokes on overnight closures fabricates gap warnings without a calendar, while keeping a prior security's plot after a 404 mislabels the rejected symbol.

## Decision

- Emit candles in ECharts `[open, close, low, high]` order with per-bar `null` degradation ([research-price-candles.ts](../../apps/web/workspace/research-price-candles.ts), [research-price-candles.test.ts](../../apps/web/workspace/research-price-candles.test.ts)).
- Anchor intraday readouts to the last finite close from an earlier exchange date within the selected range. Omit the change when that reference is missing or zero. Compare daily and weekly candles with the previous bar. Insert a missing time slot only for gaps longer than the intraday interval within the same exchange date.
- Choose the [interval](../../apps/web/workspace/research-price-settings.ts) independently of portfolio NAV cadence. Honour a supported request. Otherwise use `15m` for `1D` and `5D`, `1d` for `1M`, `3M` (initial range), `6M`, `YTD`, `1Y` and `2Y`, and `1wk` for `ALL`.
- For nonempty series, [check coverage](../../apps/web/workspace/research-price-settings.test.ts) by session count for `1D` and `5D`. Allow seven days of start-date tolerance for other bounded ranges. Skip this check for `ALL`.
- In [the price chart](../../apps/web/workspace/research-price.tsx), only reuse data for the same ticker. When the [Hub](../../hub/api/trading_max_api/routes/research.py) returns HTTP 404 with [`security-price-history-unavailable`](../../hub/api/trading_max_api/research_prices.py), hide retained bars and key-moment controls and stop requesting moments for the rejected listing.
- Keep `chartNumber` display-only, print years on every leading partial-year month against start-tick culling, prioritize hovered-pane indicators in readouts, and start volume bars at zero ([research-chart-format.ts](../../apps/web/workspace/research-chart-format.ts), [research-technical.tsx](../../apps/web/workspace/research-technical.tsx)).

## Consequences

- Overnight closures stay unbroken. Other request errors can leave the same ticker's previous plot visible.
