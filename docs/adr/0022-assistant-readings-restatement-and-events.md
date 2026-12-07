# ADR-0022: Assistant readings, Chinese restatement, events, and Returns parity

## Status

Accepted (draft)

## Context

Page readings, background briefs, and assistant tool queries summarize published portfolio returns, corporate events, exposures, and trade decisions in English and Chinese. Free-form rewriting risks hallucinating figures, leaking provider error strings, crossing timezone look-ahead boundaries, duplicating syndicated press items across held stocks, or disagreeing with the Returns page chart math.

## Decision

- **Selection-only readings & verbatim-English restatements:** `Selection` lets the model choose observation indices only so figures, wording, and sources stay bound together without rewriting claims. `Restatements` lets a restating role rewrite chosen numbered source sentences in Chinese; validation accepts a restatement only when it adheres to the source sentence, keeping the English line verbatim from the source. `PageRole.refresh_cached_facts` reuses the model's chosen section order while repricing a running outcome from pinned data. `map_facts` supplies observations behind both editorial angles in a single model run. `decision_facts` keeps price, return, and hindsight bound to the exact decision result while preserving individual event sources/links within the four-line reading cap.
  - [agent/readings.py](../../services/api/trading_max_api/agent/readings.py) (`Selection`, `Restatements`)
  - [agent/roles.py](../../services/api/trading_max_api/agent/roles.py) (`PageRole`)
  - [agent/market_roles.py](../../services/api/trading_max_api/agent/market_roles.py) (`map_facts`)
  - [agent/review_roles.py](../../services/api/trading_max_api/agent/review_roles.py) (`decision_facts`)
- **Reading versioning, anchors & cache namespaces:** Event-driven digests (`publication_targets`, `ReadingService.events`) key affected objects by a material-data digest (statements, estimates, or outcomes) so a digest from an earlier revision cannot describe a new result. `profile_version` hashes the description's wording rather than each snapshot that repeats it. `record_anchor` allows a terminal operational record to anchor diagnosis before a workspace's first snapshot publication. `STAGES` allow-lists only stable stage names so raw job labels and provider error strings never enter assistant prose. Cache-ID prefixes invalidate older editions that lacked strict guards: `OverviewRole.cache_id` prevents showing withdrawn events as upcoming, `SummaryRole.cache_id` drops summaries accepted under looser earlier checks, and `PageRole.cache_id` excludes pre-argument-binding readings lacking proof of selection.
  - [agent/readings.py](../../services/api/trading_max_api/agent/readings.py) (`ReadingService.events`)
  - [agent/roles.py](../../services/api/trading_max_api/agent/roles.py) (`PageRole`)
  - [agent/overview_roles.py](../../services/api/trading_max_api/agent/overview_roles.py) (`OverviewRole.cache_id`)
  - [agent/research_roles.py](../../services/api/trading_max_api/agent/research_roles.py) (`profile_version`, `SummaryRole.cache_id`)
  - [agent/diagnosis_role.py](../../services/api/trading_max_api/agent/diagnosis_role.py) (`STAGES`)
- **Restatement normalization & no-advice guardrail:** `_CHINESE_PUNCTUATION` translates full-width punctuation *before* NFKC normalization so Chinese separators do not collapse into ASCII. `_ZH_ADVICE` / `_EN_ADVICE` reject advice or rating words in descriptive restatements unless the source sentence itself speaks of recommendations, ratings, or targets.
  - [agent/restatement.py](../../services/api/trading_max_api/agent/restatement.py) (`_CHINESE_PUNCTUATION`, `_ZH_ADVICE`)
- **Portfolio math & Returns parity:**
  - `attribution_role.py` distinguishes daily NAV dates (no valuation instant) from offset-aware instants, sources verified flows and the household CFD proxy from the history projection, and keeps `daily_returns` summary metrics over the full window even when `limit` paginates returned rows.
  - `daily_data` matches the Returns page: `1D` opens a `3M` daily chart; NAV construction is scoped *before* carrying other accounts forward (so a CFD-only or ISA-only date never synthesizes an Invest close); the full multi-account published calendar cuts dates *before* selecting investment scope (other accounts supply dates, never returns). Official daily returns publish to 12 fractional decimal places, breaking chronological ties in favour of the earliest interval.
  - `compare_benchmarks` keeps the latest two portfolio closes fixed on `1D` so a missing benchmark close never silently shifts the comparison backward. `_intraday_window` returns full intraday data for client-only `2Y` (unsupported on the wire API). `_cfd_event` preserves ledger decimal strings verbatim. Under byte-limit shedding, `moments_data` keeps references (including long publisher URLs) intact and drops supporting rows before dropping a ranked session holding its sole remaining reference.
  - [agent/attribution_role.py](../../services/api/trading_max_api/agent/attribution_role.py) (`matches`, `_selected_rows`, `selected_daily`)
  - [agent/insights.py](../../services/api/trading_max_api/agent/insights.py) (`daily_data`, `moments_data`)
  - [agent/tools.py](../../services/api/trading_max_api/agent/tools.py) (`_intraday_window`, `compare_benchmarks`, `_cfd_event`)
- **Event timing, syndication & dividend boundaries:**
  - A company's filing currency can differ from a listing's EPS series (`_public`). `yfinance`'s `GradeDate` index is UTC epoch seconds.
  - Date-only pre-trade events with no publisher timezone must have even the end of that day in UTC−12 precede the fill (`prior_decision_events`). Timed-release queries pad windows by ±1 day for timezone boundaries.
  - Canonical URLs and syndicated news IDs are unified across held feeds so one syndicated article is cited once while retaining every holding association. Explicit macro withdrawals (`status == "cancelled"`) win when merging indexes. Research navigation and earnings coverage metadata are excluded from event `evidence_id`. Historical earnings, rating changes, and filings stay citable after publication (`upcoming=False`). `event_data` reads the pinned `research_symbols` universe of the last scheduled research run rather than the mutable watchlist. `earnings_universe` relies on the market job having resolved held/watchlisted equities prior to analyst fetches.
  - `listing_moment_events` deduplicates identical ex-dates across calendar and per-share history, retains pinned chart bars as the sole record of some fund distributions, and treats payment dates as distinct from ex-dates even on the same calendar day.
  - [agent/events.py](../../services/api/trading_max_api/agent/events.py)
  - [agent/moment_events.py](../../services/api/trading_max_api/agent/moment_events.py) (`listing_moment_events`)
  - [agent/research_tools.py](../../services/api/trading_max_api/agent/research_tools.py) (`earnings_universe`)
- **Exposure history, review sentinels & weekly fold:** Retained exposure history days may be sparse and change classification across dates. Benchmark weight IDs hash the `value` itself because issuers can revise figures without advancing the holdings date; reopened benchmark citations always include the supporting weight or its expiry. In `review_patterns._summarise`, an empty `unpriced_basket_buys` list acts as a sentinel proving the account was checked, and only a complete habit-era journal can establish a zero (earlier journals still contribute individual qualifying falls). `BriefWriter.tick` triggers the Saturday 02:00 London weekly fold against the latest completed scheduled publication prior to the fold (including Friday's) because Saturday 02:00 may have no coincident refresh.
  - [agent/exposure_role.py](../../services/api/trading_max_api/agent/exposure_role.py) (`_history`, `exposure_benchmark`, `exposure_facts`)
  - [agent/review_patterns.py](../../services/api/trading_max_api/agent/review_patterns.py) (`_summarise`)
  - [agent/background.py](../../services/api/trading_max_api/agent/background.py) (`BriefWriter.tick`)

## Consequences

- Assistant metrics match the dashboard/Returns UI strictly, and generated prose cannot silently alter numbers, introduce financial advice, or leak pre-trade future information.
- Strengthening reading validation checks in the future should bump the relevant `cache_id` namespace prefix to prevent serving stale cached editions.
