# ADR-0023: Exchange calendar provenance and sector session scheduling

## Status

Accepted (draft)

## Context

`exchange_calendars` omits or lags certain regulatory schedule amendments, special trading sessions, and secondary exchanges (notably India's 2026 special Sunday sessions, Taiwan's 2027 closures, Taipei Exchange `ROCO`, and Shanghai's published holiday horizon). Separately, Yahoo Finance's intraday metadata reflects venue quirks such as Hong Kong's post-cash closing auction and rolled session schedules that can briefly carry the prior day's quotes.

## Decision

- **India 2026 regulatory schedule (`XNSE` / `XBOM`):** Hardcoded 2026 cash-equity holidays and special sessions track official circulars: `NSE/CMTR/71775` and `BSE 20251212-8`, as amended by `NSE/CMTR/72260` and `BSE 20260112-8` (15 January municipal election closure); Union Budget special session `NSE/CMTR/72349` and `BSE 20260116-33` (1 February); and Diwali Muhurat session `NSE/CMTR/76941` and `BSE 20261019-9` (8 November). Although both exchanges announced the same 2026 schedule, `XNSE` and `XBOM` keep distinct schedule entries so a venue-specific circular can override one without touching the other.
  - [india_sessions.py](../../hub/api/trading_max_api/india_sessions.py) (`_HOLIDAYS`, `_SCHEDULES`)
- **India 2027**. [NSE/CMTR/78111](https://nsearchives.nseindia.com/content/circulars/CMTR78111.pdf) and [BSE 20261222-8](https://www.bseindia.com/downloads/UploadDocs/Notices/20261222-8/20261222-8.pdf) extend cash-equity coverage through 31 December 2027. Both exchanges list 29 October as a regular holiday with Muhurat trading hours pending. Keep that local date unknown for the map, indices, scheduling and alerts until each venue confirms its hours.
- **Taiwan 2027 closures & TPEx identity:** `_TWSE_CLOSURES` appends TWSE's published 2027 closures missing from `exchange_calendars`. Because `exchange_calendars` has no standalone Taipei Exchange calendar, `ROCO` reuses `XTAI`'s cash-equity schedule including these closures while keeping a separate venue identity for future or extraordinary notices.
  - [sector_sessions.py](../../hub/api/trading_max_api/sector_sessions.py) (`_TWSE_CLOSURES`)
- **Shanghai strict holiday bounds**. The API extends the pinned `XSHG` calendar through 31 December 2027 using [SSE notice 4229](https://www.sse.com.cn/disclosure/announcement/general/c/c_20261223_10841920.shtml). Inherit the exchange's hours and lunch break, omit the one-year look-ahead buffer and leave the independent research calendar unchanged.
  - [sector_sessions.py](../../hub/api/trading_max_api/sector_sessions.py) (`exchange_sessions`)
- **Session settlement, midday-break tail, and Yahoo close/auction guards:**
  - `COMPLETE_AFTER` (30 minutes) delays marking a board complete (`board_complete`: `fetched_at >= session.close + COMPLETE_AFTER`) because closing auctions finish within minutes after the regular close; waiting 30 minutes lets official closing prices settle.
  - `BREAK_TAIL` (10 minutes) delays pausing at midday (`in_break`: `session.break_start + BREAK_TAIL <= now < session.break_end`) because the first capture slot after a lunch break begins still receives the morning session's final prints.
  - `CLOSING_AUCTION` (15 minutes) allows `provider_session_close` to accept Yahoo's `session_end` up to 15 minutes past the cash close because Yahoo's Hong Kong schedule includes the post-cash closing auction. `provider_session_close` also rejects a rolled Yahoo schedule that still carries only the previous trading day's quotes before accepting `full_day_price`.
  - [sector_sessions.py](../../hub/api/trading_max_api/sector_sessions.py) (`COMPLETE_AFTER`, `CLOSING_AUCTION`, `BREAK_TAIL`, `in_break`, `board_complete`, `provider_session_close`)
  - [test_sector_monitor.py](../../hub/api/tests/test_sector_monitor.py) (`test_refresh_timing_rules`, `test_tokyo_clock_has_a_lunch_break_and_japanese_listing_identity`)
- **Sector refresh cadence.** Count multi-slot refresh intervals from the scheduled slot. A few milliseconds of variation in wake time could otherwise defer a refresh by a full ten-minute slot.
- **Monitor open grace, startup warm-up, and active sleep/wake capping:** `OPEN_GRACE` (30 minutes) treats thin post-open coverage as normal opening behaviour plus up to 20 minutes of feed delay rather than a failure. `SectorMonitor._run` pre-builds exchange calendars at startup before page requests arrive. While monitoring is **active** (`_active()` is true), `_tick` clamps the wait before the next slot to `[1.0, 60.0]` seconds so scheduled slots recover promptly after laptop sleep/wake. When monitoring is disabled or otherwise inactive, `_tick` returns `3600.0` seconds instead, and `configure` / `close` wake the sleeping thread immediately via `self._wake.set()` on setting changes or shutdown.
  - [sector_monitor.py](../../hub/api/trading_max_api/sector_monitor.py) (`OPEN_GRACE`, `SectorMonitor._tick`, `SectorMonitor._run`, `SectorMonitor.configure`, `SectorMonitor.close`)
  - [test_sector_monitor.py](../../hub/api/tests/test_sector_monitor.py) (`test_configure_switches_the_monitor_and_reruns_the_current_slot`)

## Consequences

- Special regulatory sessions and annual closure updates require updating `india_sessions.py` and `sector_sessions.py` when exchanges publish subsequent-year circulars or amendments.
- Separate venue keys (`XNSE` vs `XBOM`, `XTAI` vs `ROCO`) prevent a single-venue halt or circular from misclassifying its sibling exchange.
- Pre-warming calendars shifts a one-time startup cost out of the first interactive page load.
