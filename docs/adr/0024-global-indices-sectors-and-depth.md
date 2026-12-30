# ADR-0024: Global indices, MSCI benchmarks, sector boards, and market depth

## Status

Accepted (draft)

## Context

Global market views, MSCI sector boards, composite index pages, and breadth/VIX depth combine Yahoo Finance Spark/chart streams and optional Alpaca data across ten regional sector boards. The [global map](../../hub/api/trading_max_api/global_markets.py) also covers China and Switzerland, for twelve markets in total. External feeds exhibit lagging `previousClose` fields, dropped carried marks, missing daily histories on specific sectors, downsampled long-range daily requests, and non-monotonic cross-provider price series.

## Decision

- **MSCI classifications & closing-mark corroboration:** `EMERGING` follows MSCI classification (Hong Kong is developed; Korea and Taiwan are emerging). Two consecutive identical 5-minute prices are ordinary trading; `_close_candidate` prefers a dated historical close and otherwise requires the feed's 15-minute closing-carry pattern or a rolled `previous_close`. For China indices lacking daily history, a dated daily baseline takes precedence over Spark's potentially lagging `previous_close`. On MSCI World sectors (`_official_closes`), earlier bars on the reference clock are settled while today's bar may remain indicative; a daily bar corroborates the official close when the same index mark appears near the Global closing boundary, and absent daily series (e.g. Real Estate) corroborate via carried marks. Spark can drop carried marks.
  - `read_global_sectors` requests individual intraday history only for symbols present in the intraday batch with fewer than seven distinct weekday dates in their daily series. Real Estate and Semiconductors are examples. Only sector requests use extended history.
  - Take up to six observed weekday dates from the global reference series through the last completed session. Rank each adjacent pair independently, leaving a sector unranked if either close is missing. Two dates yield one ranking date and six yield at most five. These dates follow the global reference, independent of each exchange’s local trading days.
  - For local sessions, follow [ADR-0023](0023-exchange-calendars-and-sector-sessions.md). The API covers Shanghai and both Indian exchanges through 31 December 2027. It treats 29 October 2027 in India as unknown pending special trading hours. An unknown calendar yields no market window, distinct from a known holiday.
  - [global_markets.py](../../hub/api/trading_max_api/global_markets.py) (`EMERGING`, `_close_candidate`, `_market_move`)
  - [global_sectors.py](../../hub/api/trading_max_api/global_sectors.py) (`_official_closes`, `read_global_sectors`)
- **Composite indices, Yahoo history rules & MSCI World proxy:**
  - Composite calendars do not imply a local session or verified prior close; the feed must supply the reference rather than subtracting an arbitrary older daily bar (`_CLOCKS`).
  - Yahoo labels weekly bars by their first local day (not always Monday) and can append an unfinished current quote; `_weekly_rows` keeps only completed periods dated at their final calendar day so FX conversion never reads an unfinished candle.
  - `_long_daily` stitches only validated non-overlapping daily windows because providers may refuse or downsample long history requests.
  - `_hourly_closes` uses the 17:00 New York hourly bar as the MSCI World close proxy (empirically matched 248 of 251 published MSCI World closes within 0.05% over one year, across both DST shifts).
  - A null live row emitted beside a dated row must never override a valid price for that date (`IndexService._history`).
  - [indices.py](../../hub/api/trading_max_api/indices.py) (`_CLOCKS`, `_weekly_rows`, `_long_daily`, `_hourly_closes`, `IndexService._history`)
- **FX anti-lookahead, risk, restart cache & basket attribution:** `_convert` uses prior-period FX lookups because a same-day daily/weekly FX candle can end after the index candle. `_short_risk` computes drawdown from plotted intraday bars while annualising volatility from one last observation per finished weekday rather than intraday ticks. `IndexService.global_contribution` retains the last usable estimate across process restarts—including partial market coverage—preserving its original reference time. `CNDX` shares the per-listing price cache with overlapping `CSPX` constituents, re-requesting dated baselines only when missing or settling. Basket attribution compares only contemporaneous session reads and leaves missing constituent weights unscaled. In `sector_context.theme_grouping`, un-converted native-currency `marketCap` comparison relies on all grouped listings being US-listed.
  - [indices.py](../../hub/api/trading_max_api/indices.py) (`_convert`, `_short_risk`, `global_contribution`, `_basket`)
  - [sector_context.py](../../hub/api/trading_max_api/sector_context.py) (`theme_grouping`)
- **Index depth (breadth & VIX):** `_batches` keeps a strided round-robin mix of large and small listings. `_breadth` evaluates 50/200-day averages over the last 50/200 observed closes, tolerating small numbers of missed sessions (5%) while rejecting stale or heavily interrupted lookbacks. Switching the preferred provider (Yahoo↔Alpaca) replaces a complete history before appending new closes while leaving published snapshots readable. Bootstrapping bypasses the 1-month cache to load full history. `_refresh_breadth` commits per-batch checkpoints so budget deferrals resume in the next monitor slot without restarting, and verifies overlap basis continuity so splits, corrections, or long offline gaps are never stitched blindly. `_vix` interprets Chicago-labelled bars excluding weekends, holidays, and unfinished daily bars; 5Y VIX percentile excludes the evaluated close itself and respects actual provider coverage.
  - [index_depth.py](../../hub/api/trading_max_api/index_depth.py) (`_batches`, `_breadth`, `_vix`, `IndexDepth._refresh_breadth`, `IndexDepth._refresh_vix`)
- **Sector monitor provider pairing, baselines & fairness:** `_quote_symbols` excludes US-listed European companies from EU board quoting (counting them only toward area/exposure because their prices belong to a different session). `_daily_closes` soft-fails non-rate-limit errors so earlier rank refinements never break the session board. `SectorMonitor.refresh` requires dated daily closes for both Hong Kong (undated Spark `previousClose` can belong to another session) and India (including post-Sunday trading), handles local exchange holidays prior to a Xetra day for EU listings, refuses to append a different provider's close onto a live path, and leaves an earlier settled board intact if a late fill cannot settle its session. On rate limits, `run_once` marks skipped due markets (which may show superseded boards) and rotates round-robin fairness per priority tier starting after the leader or at the first deferred market. Index depth runs after opening/settlement work in the ordinary budget tier.
  - [sector_monitor.py](../../hub/api/trading_max_api/sector_monitor.py)

## Consequences

- Cross-provider price discontinuities, look-ahead FX leakage, and lagging `previousClose` spikes are prevented systematically at the ingestion/projection layer.
- Changing `sector_context.theme_grouping` to accept non-US listings in the future will require FX normalisation of `marketCap`.
- Periodic provider changes (such as Yahoo chart schema shifts or MSCI index vendor changes) should re-validate the 17:00 NY proxy accuracy and short-history fallback.
