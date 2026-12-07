# ADR-0006: Fund Holdings Look-Through, Issuer Quirks, Peer Cohorts, and HMRC Reporting

## Status

Accepted

## Context

Trading Max decomposes held ETFs into economic constituent exposures, tracks benchmark changes across publication cycles, builds peer cohorts, imports official issuer tracking files, maps UCITS ETFs to US options proxies, and checks UK HMRC reporting-fund status. External issuer feeds and regulatory registers contain structural edge cases that cannot be inferred from schema names alone:

- Multi-issuer look-through must stay resilient when one issuer fails, avoid emitting arbitrary share-class ISINs on merged company rows, and avoid cross-exchange or cross-domicile ticker collisions.
- Coarse benchmark families collapse price, net, gross, capped, and ESG variants that would distort peer comparisons and tracking differences if grouped together.
- iShares, Invesco, HSBC, VanEck, and State Street SPDR feeds each exhibit vendor-specific reporting quirks (subsidiary country ETF wrappers, silent HTTP 200 empty objects, unescaped XML ampersands, separate cash rows, footer disclaimer lines, and header-based hedging labels).
- HMRC's `.ods` reporting-funds register compresses blank trailing columns via `table:number-columns-repeated`, includes valid ISINs with unusable date cells, and is served as a multi-megabyte `gov.uk` download that can be interrupted mid-transfer.

## Decision

### 1. Portfolio Look-Through and Multi-Listing Identity

- **Built-in adapters are not classifiers:** In [`backend/src/trading_max/infrastructure/fund_specs.py`](../../backend/src/trading_max/infrastructure/fund_specs.py) (`BUILTIN_FUND_ADAPTERS`), restrict built-in entries solely to configuring issuer-specific download adapters. They are neither a security universe nor a fund classifier; security type is always resolved dynamically by the reference-data service.
- **Single-issuer degradation:** In [`backend/src/trading_max/analytics/lookthrough.py`](../../backend/src/trading_max/analytics/lookthrough.py) (`LookthroughService.run`), catch exceptions per fund during `fetch_fund_snapshot`, append a structured warning, record the fund in `fund_failures` and `failed_isins`, set `snapshot = None`, and continue computing look-through for all other funds and direct positions.
- **Clear ISIN on resolved company rows:** In `LookthroughService.run`, `add_exposure` aggregates by `resolved.entity_id` across multiple listings, ADRs, and share classes. Retain `isin` on an exposure row only when `resolved.method == 'unresolved'`; clear it to `''` (serialized as `None`) on every resolved canonical entity row.
- **`fundPositions` broker-identifier contract:** In `LookthroughService.run`, populate `fund_position_keys` from raw broker ticker and ISIN immediately upon `is_fund_instrument(...)` classification, before download or reconciliation, and emit `'fundPositions'` as the sorted list of all raw broker `(ticker, isin)` pairs treated as funds—whether issuer holdings verified, were unavailable, or failed reconciliation.
- **Exact listing qualification by ISIN:** In [`backend/src/trading_max/research/held_funds.py`](../../backend/src/trading_max/research/held_funds.py) (`fund_listing`), a single ISIN can trade on multiple exchanges even in the same currency with distinct tickers, MICs, fees, and liquidity. When qualifying a fund ticker from the security master catalog by ISIN, require no venue conflict, exact base-ticker match (`symbol.removesuffix(suffix) == ticker`), and a unique result (`len(matches) == 1`); never pick a sibling listing solely by `(isin, currency)`.
- **SSAC subsidiary country-fund remapping:** In [`backend/src/trading_max/infrastructure/acwi_weights.py`](../../backend/src/trading_max/infrastructure/acwi_weights.py) (`COUNTRY_FUNDS`, `SSAC_PRODUCT = '251850'`, `METHOD = 2`), iShares MSCI ACWI UCITS ETF reaches segmented markets through subsidiary iShares country UCITS ETFs reported under each fund's own domicile (such as Ireland or Germany). Remap these ISINs to the underlying market before falling back to `countryOfRisk`:

| Subsidiary ISIN | Fund Name | Remapped Market |
|---|---|---|
| `IE00BZCQB185` | iShares MSCI India UCITS ETF | `India` |
| `IE00BQT3WG13` | iShares MSCI China A UCITS ETF | `China` |
| `IE00BYYR0489` | iShares MSCI Saudi Arabia Capped UCITS ETF | `Saudi Arabia` |
| `DE000A0Q4R85` | iShares MSCI Brazil UCITS ETF (DE) | `Brazil` |

### 2. ETF Journal, Peer Cohorts, and UCITS Options Proxy Ordering

- **Persistent benchmark baseline:** In [`backend/src/trading_max/analytics/etf_journal.py`](../../backend/src/trading_max/analytics/etf_journal.py) (`update_etf_journal`), maintain an ISIN-keyed `benchmarks` baseline map (`ETF_BENCHMARKS_KEY`) independent of current holdings so benchmark observations survive missing issuer evidence, sales, and later repurchases. Seed unseen ISINs from `previous.funds` to bootstrap the first snapshot under the store.
- **Journal retention:** In `update_etf_journal`, retain all non-`holdings` events (such as `index-change`) indefinitely; cap routine `kind == 'holdings'` notices per ISIN to the `100` most recent entries (`[-100:]`).
- **Cache-only peer cohort enrichment:** In [`backend/src/trading_max/application/etf_depth_stage.py`](../../backend/src/trading_max/application/etf_depth_stage.py) (`ETFDepthStage.run`), use `FundCatalog.cached_isins()` strictly for candidate ISIN identity, never investment attributes, and populate unheld peer profiles exclusively from already cached `raw/fund-holdings/v4/*.json` snapshots (`FundSnapshot.profile`) without issuing network fetches.
- **Exact benchmark-variant cohorts:** In [`backend/src/trading_max/analytics/etf_peers.py`](../../backend/src/trading_max/analytics/etf_peers.py) (`_cohort`), use `family = issuer_benchmark_id(profile.index_name)` (for example `msci-world`, `sp-500`) strictly as an eligibility gate (`allowed`), and return the exact normalized `(index_name, domicile, hedging, income_use)` tuple as the peer cohort key so price, net, gross, capped, ESG, and other distinct variants never merge.
- **Total-return gate for tracking:** In [`backend/src/trading_max/analytics/etf_peers.py`](../../backend/src/trading_max/analytics/etf_peers.py) (`project_peers`), emit `ETFPeer.tracking` only when the cohort's normalized benchmark name explicitly contains the word `'net'` or `'gross'` (`is_total_return`). Generic names such as `S&P 500` or `MSCI World` omit return basis and would distort tracking difference by dividend yield.
- **Neutral ascending percentile ranks:** In [`backend/src/trading_max/analytics/etf_peers.py`](../../backend/src/trading_max/analytics/etf_peers.py) (`_ranks`), compute `ETFPeerRank.percentile` strictly in ascending order of the raw numeric value (`other < value`, mid-rank `0.5` on ties) without flipping signs for mixed-polarity metrics (`shareClassSize`, `tracking`, `fee`, `overlap`).
- **Load-bearing US peer tuple order:** In [`backend/src/trading_max/research/fund_references.py`](../../backend/src/trading_max/research/fund_references.py) (`_PEERS`), order every `_PEERS[isin]` tuple so `peers[0]` is the designated liquid US options-chain reference consumed as `fund_options_ticker` by [`services/api/trading_max_api/research.py`](../../services/api/trading_max_api/research.py)—for example `IE00BYVTMW98` -> `('QQQ', 'QQQM')` (source factsheet: `https://www.invesco.com/content/dam/invesco/emea/en/product-documents/etf/share-class/factsheet/IE00BYVTMW98_factsheet_en.pdf`).

### 3. Holdings Cache Validity and Issuer Parser Quirks

- **Per-issuer parser invalidation:** In [`backend/src/trading_max/infrastructure/fund_holdings.py`](../../backend/src/trading_max/infrastructure/fund_holdings.py) (`PROFILE_PARSERS`), map issuer names to their required `parser_version` so `_is_fresh()` immediately invalidates cached snapshots parsed by an earlier share-class parser on the next refresh instead of waiting out `max_age` (default 18 hours).
- **Reject legacy ticker-only cache files on ISIN requests:** In [`backend/src/trading_max/infrastructure/fund_holdings.py`](../../backend/src/trading_max/infrastructure/fund_holdings.py) (`OfficialFundHoldingsProvider.fetch_security`), `_read()` may fall back to legacy ticker-keyed cache files (`v3/` or root) lacking `fund_isin`. When `expected_isin` is supplied, discard any cached snapshot whose observed or builtin ISIN is missing or differs from `expected_isin`.
- **Invesco required query parameters:** In [`backend/src/trading_max/infrastructure/fund_holdings.py`](../../backend/src/trading_max/infrastructure/fund_holdings.py) (`fetch_invesco`), always send `productCode='ETF'` and the profile's `assetType` (defaulting to `'Equity'`) to `weightedHoldings/fund` for country and sector breakdowns; omitting them returns HTTP 200 with an empty JSON object.
- **VanEck UCITS ISIN-only dynamic matching:** In [`backend/src/trading_max/infrastructure/fund_catalogs.py`](../../backend/src/trading_max/infrastructure/fund_catalogs.py) (`catalog_vaneck`), leave `FundSpec.ticker` empty (`''`) for dynamically discovered UK UCITS entries because unqualified display tickers can collide with US-listed funds.
- **VanEck cash-row count exclusion:** In [`backend/src/trading_max/infrastructure/fund_vaneck_spdr.py`](../../backend/src/trading_max/infrastructure/fund_vaneck_spdr.py) (`fetch_vaneck`), exclude rows with `normalized_asset_class == 'CASH'` before comparing the parsed holding count against `int(data['TotalAmount'])`, which counts only securities.
- **SPDR disclaimers vs unweighted rows:** In [`backend/src/trading_max/infrastructure/fund_vaneck_spdr.py`](../../backend/src/trading_max/infrastructure/fund_vaneck_spdr.py) (`parse_spdr_workbook`), treat rows below the table header lacking both weight and share quantity (`not weight and quantity is None`, reading `Number of Shares` for UCITS or `Shares Held` otherwise) as footer disclaimers and skip them. When weight is empty (`'-'` normalized to `''`) but share quantity is present, increment `unweighted`.
- **iShares hedging convention:** In [`backend/src/trading_max/infrastructure/fund_profiles.py`](../../backend/src/trading_max/infrastructure/fund_profiles.py) (`parse_ishares_profile`), identify the selected share class from the facts-table ISIN (since `keyFundFacts` omits a structured hedging flag) and match `\bhedged\b` (case-insensitive) in the `<h1>` product name, mapping matches to `seriesBaseCurrencyCode` and non-matches to `'unhedged'`.
- **HSBC HEMC unhedged rule and `NDUEEGF`:** In [`backend/src/trading_max/infrastructure/fund_profiles.py`](../../backend/src/trading_max/infrastructure/fund_profiles.py) (`parse_hsbc_profile`), per the HSBC fund supplement, classify a share class without `'Hedged'` in the factsheet header as `'unhedged'` only when both fund base currency and share-class base currency equal `USD`. Treat Bloomberg ticker `NDUEEGF` as the unhedged MSCI Emerging Markets Net Total Return index.

### 4. Official Issuer Tracking Imports

- **Hardened iShares Excel XML recovery:** In [`backend/src/trading_max/infrastructure/fund_tracking_import.py`](../../backend/src/trading_max/infrastructure/fund_tracking_import.py) (`_ishares`), parse official iShares SpreadsheetML (`.xls` XML) files with `lxml` `XMLParser(recover=True, resolve_entities=False, no_network=True)` to recover bare unescaped ampersands in text cells without enabling XXE or network access. Independently verify worksheet names, exact ISIN, share-class currency, accumulating income use, and benchmark index label on both `Key Facts` and `Growth` sheets.
- **Fixed rolling tracking-error window:** In [`backend/src/trading_max/infrastructure/fund_tracking_import.py`](../../backend/src/trading_max/infrastructure/fund_tracking_import.py) (`_summarize`), reset `previous = None` on any comparison date where either the fund return level or benchmark level is missing so both adjacent daily return deltas become `None`. Compute annualized rolling tracking error (`stdev(valid) * sqrt(252)`) strictly over the fixed trailing `252` date slots (`rolling[-252:]`) only when `delta is not None` and at least `225` valid daily deltas exist, without stretching the lookback horizon. Disclose `common_observations` and `daily_return_observations` in `DailyTrackingSummary`.

### 5. UK HMRC Reporting-Funds Register

In [`backend/src/trading_max/infrastructure/hmrc_reporting.py`](../../backend/src/trading_max/infrastructure/hmrc_reporting.py):

- **Column-repeat cap (`_cells`):** Cap expanded ODS cells per row at `32` columns regardless of `table:number-columns-repeated` (the current register uses fewer than 10 populated columns, whereas ODS files compress trailing blanks into repeated cells that can span tens of thousands of columns).
- **Retain valid ISINs with unusable periods (`parse_reporting_ods`):** Store `periods.setdefault(identity, [])` when effective/ceased dates are blank, unparsable, or inverted so `reporting_fund()` reports `'unavailable'` (present with unusable dates) rather than `'not-listed'`.
- **Write retry clock before download (`HMRCReportingSource._refresh`):** Atomically persist `attempt-v1.json` with `nextAt = now + RETRY` (`1` day) *before* issuing HTTP requests to `gov.uk`, advancing it to `now + REFRESH` (`7` days) only after a valid response completes.

## Consequences

- Single-issuer outages degrade look-through partially with explicit warnings rather than suppressing other funds or direct positions; callers must read coverage metrics and `fundPositions` instead of assuming full decomposition.
- Resolved entity rows never expose a misleading first-seen share-class ISIN, and ambiguous multi-venue listings remain unqualified rather than inheriting quotes or calendars from a sibling exchange.
- Adding new subsidiary country ETF wrappers inside SSAC requires updating `COUNTRY_FUNDS` and bumping `METHOD`.
- Index switches are caught across scrape gaps, sales, and repurchases while journal growth stays bounded by the 100-entry per-ISIN holdings cap.
- Peer cohort breadth during `ETFDepthStage` is limited to previously cached `v4` profiles, ensuring zero unscheduled issuer traffic; generic benchmark labels produce fewer ranked tracking peers rather than misleading comparisons.
- Because `ETFPeerRank.percentile` is strictly ascending on raw values, UI consumers must explain metric directionality (for example, lower fee percentile indicates a lower fee).
- Alphabetizing `_PEERS[isin]` tuples would silently switch the displayed UCITS options chain (`peers[0]`).
- `parse_ishares_profile` depends on iShares keeping `Hedged` in `<h1>` product headings; `parse_hsbc_profile` intentionally restricts unlabelled-unhedged classification to verified `USD`/`USD` HEMC classes.
- Ticker-only queries without an ISIN will not match dynamically discovered VanEck UK UCITS catalogue entries or legacy ticker-only cache files when `expected_isin` is set.
- `parse_spdr_workbook` checks `not weight and quantity is None` (without inspecting ISIN or ticker) when skipping footer rows, so any unweighted row that lacks a share quantity is treated as a non-data row.
- Pre-persisting `attempt-v1.json` protects `gov.uk` from crash loops during mid-download worker failures, at the cost of delaying retry up to 24 hours after an interrupted attempt.
- Invalid HMRC date cells never produce false-negative `'not-listed'` UK tax status disclosures.
- Verified by [`backend/tests/unit/test_lookthrough.py`](../../backend/tests/unit/test_lookthrough.py), [`backend/tests/unit/test_fund_holdings_provider.py`](../../backend/tests/unit/test_fund_holdings_provider.py), [`backend/tests/unit/test_fund_catalogs.py`](../../backend/tests/unit/test_fund_catalogs.py), [`backend/tests/unit/test_fund_issuer_downloads.py`](../../backend/tests/unit/test_fund_issuer_downloads.py), [`backend/tests/unit/test_fund_tracking_coverage.py`](../../backend/tests/unit/test_fund_tracking_coverage.py), [`backend/tests/unit/test_etf_depth.py`](../../backend/tests/unit/test_etf_depth.py), [`backend/tests/unit/test_hmrc_reporting.py`](../../backend/tests/unit/test_hmrc_reporting.py), [`backend/tests/test_acwi_weights.py`](../../backend/tests/test_acwi_weights.py).
