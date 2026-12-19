# ADR-0013: Market Research Routing, ETF Option Capture, and Benchmark Alignment

## Status

Accepted

## Context

`MarketSnapshotStage` and `MarketResearchService` ingest daily prices, GBP benchmark series, technical statistics, and option chains across mixed US and non-US equity/ETF watchlists and held broker funds. Bare symbols collide across venues (for example `SMH` on a US exchange versus `SMH.L` in London), newly watchlisted funds can appear before security-master enrichment completes, automated research slots run multiple times per day whereas option-chain capture is budgeted once daily, and options, benchmarks, and cross-timezone relative statistics require distinct session-alignment rules from venue closing-auction classification (see [`a-exchange-venues-and-closing-auctions.md`](0005-exchange-venues-and-closing-auctions.md)).

## Decision

### Fund discovery, watchlist routing, and ETF option capture cadence

In [`hub/backend/src/trading_max/application/research_stages.py`](../../hub/backend/src/trading_max/application/research_stages.py):

- **Broker-qualified held funds vs separately requested funds** ([`_fund_listings`](../../hub/backend/src/trading_max/application/research_stages.py#L229-L249)): Include unheld requested tickers with an empty holding-identity list only when `us_fund(ticker)` holds or when the ticker matches no held `item.symbol` and is an exact catalog fund (`known_fund`). The research directory matches saved London funds by their exact `.L` ticker. Held non-US funds keep their broker-qualified listing instead of duplicating under an unqualified bare symbol.
- **US reference coexistence with held non-US listings** ([`MarketSnapshotStage.run`](../../hub/backend/src/trading_max/application/research_stages.py#L370)): Exclude bare symbols matching `us_fund(item.symbol)` from `held_symbols` so holding a non-US listing never masks a separately requested US reference ETF sharing the same letters (for example `SMH.L` and `SMH`).
- **First-refresh fund discovery** ([`MarketSnapshotStage.run`](../../hub/backend/src/trading_max/application/research_stages.py#L422-L427)): On a first refresh prior to security-master enrichment, inspect fetched `technical.rows` for provider-reported mutual fund or fund `asset_type` values, move those tickers out of `equity_tickers`, and merge them into `fund_listings`. Partial publications replace classifications for refreshed tickers and retain both equity and fund identities for untouched tickers.
- **Watchlisted US ETF option eligibility and daily cadence** ([`MarketSnapshotStage.run`](../../hub/backend/src/trading_max/application/research_stages.py#L378-L399), [`:429-430`](../../hub/backend/src/trading_max/application/research_stages.py#L429-L430)): Collect `etf_options` from requested `us_fund` tickers, held funds' US peer references, US-listed held funds, and unheld suffix-free (no `.`) catalog ETFs satisfying `us_fund_listing` (excluding dotted non-US listings). Invoke `self.service.extend_fund_options` only when `context.trigger != 'research'`, running once daily on non-`research` scheduled triggers plus deliberate manual refreshes while `research`-triggered slots retain prior successful ETF option rows via partial research merging.

### Benchmarks, option contract terms, and cross-timezone alignment

- **Preventing benchmark carry across missing closes** — [`hub/backend/src/trading_max/research/market.py`](../../hub/backend/src/trading_max/research/market.py#L71) (`_gbp_benchmark_series`): Reindex observed closes onto `observed.index.union(due)` before forward-filling onto the combined calendar so unpublished closes on due equity sessions or FX days become explicit `NaN`s that halt pandas `ffill` instead of carrying stale quotes across missing sessions.
- **USD ETF option currency isolation and live spot basis** — [`hub/backend/src/trading_max/research/market.py`](../../hub/backend/src/trading_max/research/market.py#L152) (`MarketResearchService.extend_fund_options`, [`run`](../../hub/backend/src/trading_max/research/market.py#L194)): Reject any `OptionsResearchArtifact` whose `ticker` or `yf_ticker` differs from the requested ticker or whose `currency != 'USD'` (`MarketDataError`). Keep `analyze_ticker()` on completed daily bars (`completed_daily_bars()`) while passing the latest raw close to `options_loader` so live Greeks and GEX match the current underlying quote.
- **Extended `16:15 ET` ETF option cutoff** — [`hub/backend/src/trading_max/research/option_terms.py`](../../hub/backend/src/trading_max/research/option_terms.py#L33) (`contract_terms`): Standard OCC equity options expire at `16:00 ET` (`XNYS` close). Restrict the extended `16:15 ET` `expiry_instant()` cutoff strictly to `{'SPY', 'QQQ', 'IWM'}`; return `expiry_instant=None` for all other ETFs and non-equity or cash-settled index contracts.
- **Unverified same-day expiry exclusion** — [`hub/backend/src/trading_max/research/option_terms.py`](../../hub/backend/src/trading_max/research/option_terms.py#L91) (`chain_availability`): When `allow_unverified_future=True` and a contract lacks a verified `expiryInstant`, treat it as active open interest only when its expiry date is strictly after `today` in `America/New_York`, excluding same-day expiries from classification and Greeks modeling.
- **Local trading-date alignment for relative stats** — [`hub/backend/src/trading_max/research/technical.py`](../../hub/backend/src/trading_max/research/technical.py#L415) (`_relative_stats`): Strip exchange timezones without shifting wall-clock dates (`tz_localize(None).normalize()`) before aligning asset and benchmark closes, avoiding tz-aware join drops and UTC date shifts for east-of-UTC exchanges.

## Consequences

- `SMH` and `SMH.L` coexist without masking or duplicate bare-symbol fund entries, unenriched funds are reclassified on their first refresh, and option-chain traffic stays capped at daily scheduled or manual refreshes.
- GBP benchmark series carry across genuine exchange and FX holidays only and leave unpublished due sessions absent until confirmed.
- Live option analytics track intraday underlying prices without contaminating completed-day technical studies; supporting non-USD ETF option chains or additional `16:15 ET` ETF classes requires explicit currency or allowlist updates.
- Cross-timezone relative returns, beta, and correlation compare matching local calendar session dates and therefore reflect non-synchronous close timing across global markets.
- Verified by [`hub/backend/tests/unit/test_research_stages.py`](../../hub/backend/tests/unit/test_research_stages.py), [`hub/backend/tests/unit/test_market_research.py`](../../hub/backend/tests/unit/test_market_research.py), [`hub/backend/tests/unit/test_option_terms.py`](../../hub/backend/tests/unit/test_option_terms.py), and [`hub/backend/tests/unit/test_technical_research.py`](../../hub/backend/tests/unit/test_technical_research.py).
