# ADR-0044: Market-Data Provider Quirks, Venue Precedence, and Session Rules

## Status

Proposed

## Context

Yahoo-compatible market-data responses and watchlist metadata exhibit edge cases across session rollovers, fallback endpoints, intraday bars, default Bloomberg codes, midday breaks, local currencies, and pan-European national holidays.

## Decision

1. **Yahoo chart date-rollover guard:** Across a session/date rollover, Yahoo chart responses can contain stale prior-session bars alongside a rolled `session_start` and newer `previousClose`. Never pair the rolled `previousClose` against older-session marks; return `move = None` (`test_china_map_reads_csi_300_in_the_main_batch_and_keeps_its_move_over_lunch`).
2. **Close-only fallback symbol and venue verification:** When the preferred OHLC request fails for a requested symbol, the close-only fallback request may still return a different symbol or a contradictory exchange/MIC. Validate both symbol and venue identity on fallback rows to prevent cross-listing contamination (`test_us_fund_reference_lenses_are_exact_and_do_not_leak_option_rows`).
3. **Bounded history trailing live bar:** Bounded historical queries (`dated_history`) can include a provider-appended trailing current live price bar outside the requested date range; index history readers discard out-of-range trailing live bars (`test_indices.py`).
4. **In-session daily bars are not official closes:** During an active session, the provider's daily bar carries only the live intraday price. The sector monitor never treats an in-session daily bar as a settled official close until after market close (`test_official_closes_complete_a_board_after_the_close`).
5. **Market defaults and specific venues.** A specific venue overrides a market default such as `"<ticker> US Equity"` only for the same listing. A venue-level Bloomberg code still has to agree with the named exchange, MIC and other specific evidence. Intersect the candidate venues and reject an empty intersection, even when both exchanges share a calendar (`test_market_defaults_are_local_to_the_claimed_symbol_and_namespaces_are_disjoint`).
6. **Midday lunch-break slot boundary:** For exchanges with midday breaks (such as HK and JP), the slot exactly at `break_start` stays due so the monitor captures the morning close; subsequent slots inside the break wait (`test_refresh_timing_rules`).
7. **US theme fallback market-cap currency isolation:** `PortfolioExposure.market_caps` stores unnormalized local-currency figures rather than FX-converted USD values. Exclude non-US listings (whose KRW or JPY figures numerically dwarf USD caps) when computing the fallback median market cap for unsized US themes (`test_theme_caps_fall_back_on_us_listings_only`).
8. **Pan-European local holiday close basis:** Because the pan-European board combines national exchanges with separate local holidays, a constituent missing yesterday's close due to a local holiday and lacking usable intraday bars computes its official-close move from its own last available daily close (`test_europe_prices_top_weight_and_uses_official_close_when_available`).
9. **Session evidence for prices.** Technical research and security charts read the venue and quote unit from the same Yahoo response as their bars. The yfinance metadata accessor can replace that evidence with a separate hourly history. Reject bars without a quote unit. Use a separately declared dividend unit only when the event matches the bar and amount. Withhold unmatched or foreign-currency dividends and keep the prices. An echoed Yahoo symbol can establish a mismatch but cannot confirm a session. Without a verified venue, [daily research](0005-exchange-venues-and-closing-auctions.md) withholds today's bar. The [decision history cache](../../hub/backend/src/trading_max/analytics/decision_prices.py) checks each new response on its own before accepting today's close. A cached exchange can still identify conflicts and schedule a retry. The [alert monitor](../../hub/api/trading_max_api/alert_monitor.py) checks Yahoo venue evidence and compares the observed currency against the pinned unit or available broker currency before advancing freshness. It accepts equivalent units such as [GBX](https://docs.londonstockexchange.com/sites/default/files/documents/HDP_PTD_Technical_Specification.pdf#page=8) and GBP at their proper scale. A rejected quote preserves the prior success time and cannot trigger a live price alert.

## Consequences

- Global-market moves, sector boards, and US research themes reject cross-session, cross-listing, and cross-currency distortions rather than showing plausible-looking wrong numbers.
- If `PortfolioExposure.market_caps` is later FX-normalized to a single reporting currency, rule 7 can be revisited.
- The [synthetic replay](../../hub/api/tests/test_market_quote_evidence.py) checks 100 listings over 20 sessions per exchange. It injects one late and one missing observation per 200 expected closes. For live verification, identify each pilot holding or mark it uncovered. Check for zero MIC or currency errors and at least 99% of covered listing-days received within four hours of the scheduled close over 20 consecutive sessions. Count missing rows in the denominator and verify normal usage stays below 60% of quota.
- References: [test_global_markets.py](../../hub/api/tests/test_global_markets.py), [test_api_boundaries.py](../../hub/api/tests/test_api_boundaries.py), [test_indices.py](../../hub/api/tests/test_indices.py), [test_sector_monitor.py](../../hub/api/tests/test_sector_monitor.py).
