# ADR-0044: Market-Data Provider Quirks, Venue Precedence, and Session Rules

## Status

Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer)

## Context

Yahoo-compatible market-data responses and watchlist metadata exhibit edge cases across session rollovers, fallback endpoints, intraday bars, default Bloomberg codes, midday breaks, local currencies, and pan-European national holidays.

## Decision

1. **Yahoo chart date-rollover guard:** Across a session/date rollover, Yahoo chart responses can contain stale prior-session bars alongside a rolled `session_start` and newer `previousClose`. Never pair the rolled `previousClose` against older-session marks; return `move = None` (`test_china_map_reads_csi_300_in_the_main_batch_and_keeps_its_move_over_lunch`).
2. **Close-only fallback symbol and venue verification:** When the preferred OHLC request fails for a requested symbol, the close-only fallback request may still return a different symbol or a contradictory exchange/MIC. Validate both symbol and venue identity on fallback rows to prevent cross-listing contamination (`test_us_fund_reference_lenses_are_exact_and_do_not_leak_option_rows`).
3. **Bounded history trailing live bar:** Bounded historical queries (`dated_history`) can include a provider-appended trailing current live price bar outside the requested date range; index history readers discard out-of-range trailing live bars (`test_indices.py`).
4. **In-session daily bars are not official closes:** During an active session, the provider's daily bar carries only the live intraday price. The sector monitor never treats an in-session daily bar as a settled official close until after market close (`test_official_closes_complete_a_board_after_the_close`).
5. **Named exchange precedence over Bloomberg code:** Upstream and watchlist defaults commonly stamp a generic `"<ticker> US Equity"` Bloomberg label onto non-US securities. A named exchange decides the market alone (and prevents admitting non-US listings into US research themes); the Bloomberg code stands in only when the exchange field is empty or unnamed (`test_listings_need_venue_evidence`, `test_themes_admit_only_listings_with_a_us_venue`).
6. **Midday lunch-break slot boundary:** For exchanges with midday breaks (such as HK and JP), the slot exactly at `break_start` stays due so the monitor captures the morning close; subsequent slots inside the break wait (`test_refresh_timing_rules`).
7. **US theme fallback market-cap currency isolation:** `PortfolioExposure.market_caps` stores unnormalized local-currency figures rather than FX-converted USD values. Exclude non-US listings (whose KRW or JPY figures numerically dwarf USD caps) when computing the fallback median market cap for unsized US themes (`test_theme_caps_fall_back_on_us_listings_only`).
8. **Pan-European local holiday close basis:** Because the pan-European board combines national exchanges with separate local holidays, a constituent missing yesterday's close due to a local holiday and lacking usable intraday bars computes its official-close move from its own last available daily close (`test_europe_prices_top_weight_and_uses_official_close_when_available`).

## Consequences

- Global-market moves, sector boards, and US research themes reject cross-session, cross-listing, and cross-currency distortions rather than showing plausible-looking wrong numbers.
- If `PortfolioExposure.market_caps` is later FX-normalized to a single reporting currency, rule 7 can be revisited.
- References: [test_global_markets.py](../../services/api/tests/test_global_markets.py), [test_api_boundaries.py](../../services/api/tests/test_api_boundaries.py), [test_indices.py](../../services/api/tests/test_indices.py), [test_sector_monitor.py](../../services/api/tests/test_sector_monitor.py).
