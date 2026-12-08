# Research workspace

Organises real public provider data into independent per-ticker lenses separate from broker snapshots. User workflow: [Research guide](../guides/research.md).

## Projection tiers, caching and latency

- **`GET /v1/research/{ticker}/lens/{view}`** accepts `detail=full|summary|seasonality|documents` (default `full`):
  - Web uses `summary` for Overview (4 facts: `revenue`, `operatingMargin`, `netIncome`, `freeCashflow`; 3 filings), Technical chart/data, Financial analysis (lazy `full` via `useApproached`) and Ledger notes; `seasonality` (returns `technical` without seasonality keys plus `fundamentals` seasonality fields and `earningsCalendar`) lazily; `documents` for filings/news. `analyst`, `valuation` and `options` read `full`.
- **3M Overview price preview:** `GET /v1/research/{ticker}/prices?interval=1d&window=3M` trims to the last 90 calendar days after indicator calculation (`price_window()`). Unresearched equities fetch `6mo` OHLCV under `:preview` cache identity with nulled indicators, **except** curated US ETF references (`us_fund()`) and Alpaca-served market/held US ETFs (`SPY`/`VOO`/`QQQ`/`VT`), which fetch full `1d` history and slice to 3M.
- **Caches & concurrency:** `SingleFlightCache` (`infrastructure/singleflight.py`) releases its lock during network I/O (`SecurityPriceHistory` TTL `300` s daily / `3600` s `1wk`, capacity `96` Yahoo / `48` Alpaca, semaphore `3`, returns `model_copy(deep=True)`). Artifact stat cache keys on `(st_ino, st_size, st_mtime_ns, st_ctime_ns)`. Benchmarks and SEC filings cap at `max_workers=3`; parsed filings cache under `inline-parser-v3`; evidence bundles cache 6 h (`evidence-v11`).
- **Cancellation & timing:** GET BFF proxy routes pass `request.signal` through to the backend (note: `POST`/`PUT`/`PATCH`/`DELETE` helpers including `POST /api/backend/research/[ticker]/valuation-preview` currently do not forward `request.signal`). Published lens reads emit `Server-Timing` (`research_lens`, `research_cache` hit/miss/coalesced + BFF `backend_roundtrip`); `preview=true` reads return early and emit only `backend_roundtrip`.
- **Client editor:** 250 ms valuation debounce reusing initial GET via `initialData`; `ChartRecordsPanel` mounts tables on first open.

## Charts and presentation rules

- **Intervals (`research-price-settings.ts`):** compact auto-intervals are `15m` (`1D`/`5D`), `1d` (`1M`–`2Y`/`YTD`), `1wk` (`ALL`). Full chart adds `6M`/`2Y`; `15m` restricts to `1D`/`5D`/`1M`, `60m` excludes `2Y`/`ALL`, `1wk` excludes `1D`/`5D`. Compact chart defaults to 20/50-bar SMAs and adds 200 when `highlightMa=sma200`; an explicit `maPeriods` replaces the defaults. Leaving the full chart or opening an earnings event from it clears the full-chart-only `benchmark`, `priceScale`, `maPeriods`, `rsi` and `macd` params and keeps the SMA switch and highlight. Jumping to a moving average from Technical data clears the same params, turns SMAs on and highlights that average.
- **Price & technicals sections:** URL-addressable IDs `price`, `data` (UI title **Technical diagnosis**) and `seasonality`. Dividend history slices the last `120` rows in `disclosures.py` (`hasEarlierRecords` marks truncation). Full-chart benchmark overlay supports `SPY`, `QQQ` and `VT`.
- Saved valuation model `reason` defaults to `""`. Research-list pin renders in `UniverseHeading` on wide viewports only.

## Technical, options and ADR modules

- **`research/technical.py`:** emits `TechnicalResearchArtifact` and `OptionsResearchArtifact` (`schema_version=1`). Adjusted daily OHLCV (`auto_adjust=True`): SMA `20/50/100/200`, EMA `20/50`, MACD `12/26/9`, RSI `14`, stochastic `K14/D3`, Bollinger, ATR `14`, ADX/DMI `14`, volume/OBV, support/resistance `20/63/52w`, relative strength vs `SPY`/`QQQ`/`SOXX`/`*-USD-STRD`, seasonality matrix. Options: OI/volume walls, put/call ratios, OI-weighted IV skew, max-pain proxy, signed GEX proxy (`bs-gex-v2`: calls `+`, puts `−`). `ADR_CONFIG` covers `TSM` (`5:1` vs `2330.TW`, Citibank) and `SKHY` (`0.1:1` vs `000660.KS`, Citibank) without splicing ADR bars into home-market series. Raises `MarketDataError` on insufficient history, missing option chain, zero completed daily bars or listing/venue conflict.
- **`research/technical_scoring.py`:** pure 0–100 state score (base 50; 12 weighted factors across `trend`, `momentum`, `relative` and `volume`; thresholds `≥70` / `≥56` / `≥45` / `≥31` / `<31`).
- **`research/option_terms.py`:** per-contract multiplier/terms and Treasury risk-free rate lookup.

## Earnings estimate history

`research/estimate_history.py` records Yahoo valuation fields (`forwardPE`, `forwardEps`, `trailingPE`, `trailingEps`, reference quote normalised from pence to pounds, raw `0q`/`+1q`/`0y`/`+1y` consensus) into `research_estimate_history` in `<state-root>/trading_max.db` on scheduled runs (`research|reconciliation|nightly`). Append-only, deduplicating consecutive identical rows. One-time recovery scans up to `32` recent publications across the newest `2,048` manifests. `GET /v1/research/{ticker}/estimate-history` returns oldest-first rows (default `limit=504`, max `2,000`).

## MaxAI research readings

Shown only while **Show MaxAI in the interface** is on ([ADR-0119](../adr/0119-maxai-interface-switch.md)).

- **Overview (`your-position`):** compares price change since a verified Invest/ISA fill's session close (independent of fill price/P&L).
- **Price chart (`key_moments.py`):** up to 3 rule-ranked event-backed sessions in the visible daily range; generated only on click.
- **Earnings brief (`earnings-brief`):** collapsed banner on `fundamentals` and `analyst` matching reported results and dated estimates.
- **Chinese summary (`✦ 中文摘要`, `company-summary`):** restates 2–4 sentences of the English company description cited as `披露` (`Disclosure`). Deterministic gate in `agent/restatement.py` (`faithful()`) rejects quantity/unit/sign/currency mismatches, **any** Latin-script run not verbatim inside a detected proper-name span (`name_spans`), lines `>200` chars, line breaks, markup, ungrounded Chinese investment-advice phrasing, or fewer than `max(4, ceil(non_name_letters / 10))` Han characters.

## Listing venue resolution

Use `trading_max.research.venues.resolve_venue(requested, *claims, aliases=())` wherever live or published evidence is matched to a listing. Pass the original requested symbol (including suffix) and `VenueClaim(source, value, listing)` records built via `row_claims` / `watchlist_claims`. Returns compatible MICs (`venues`), `conflict` flag and session `calendar`.

- **Namespace isolation:** Yahoo suffixes, Yahoo codes/names, OpenFIGI exchange codes and ISO 10383 MICs map separately (e.g. OpenFIGI `BO` = B3 Soma `XSOM`, Yahoo `.BO` = Bombay `XBOM`). Domicile, currency and time zone never identify a venue.
- **Notable rules:** Nasdaq tiers (`XNGS`, `XNMS`, `XNCM`) share a schedule under operating MIC `XNAS`; OTCQB/OTCQX keep distinct MICs; London IOB spans `XLON`/`XLOM`; OpenFIGI bare Taiwan `TT` composite differs from qualified Taiwan exchanges; Vienna Global Market uses segment-specific closing auctions when supplied (`closing_auctions.py`).
- **Pinning (`ResearchLedger.pin_listing`):** binds requested ticker, routed ticker, price-row ticker, held listing and claims to one snapshot across all 14 entry points: published daily price history, live charts (returning HTTP 404 `security-price-history-unavailable` on conflict), technical/overview lenses, key moments, news/dividends/filings, analyst/earnings rows, daily/month-end completion, live alert monitor, assistant valuation, options, standalone estimate history, decision cache/timed review, published GBP benchmarks, and fundamentals/technical publishers. Assistant runs freeze routing inputs at startup.

References: [OpenFIGI exchange codes](https://www.openfigi.com/about/exchange-codes) · [ISO 10383 MIC](https://www.iso20022.org/market-identifier-codes) · [Yahoo suffixes](https://uk.help.yahoo.com/kb/SLN2310.html) · [Vienna trading hours](https://www.wienerborse.at/en/trading/trading-information/trading-hours/) · [LSE Stock Connect](https://www.londonstockexchange.com/en/our-regions/china/london-stock-connect).
