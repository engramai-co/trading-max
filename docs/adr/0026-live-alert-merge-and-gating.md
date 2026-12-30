# ADR-0026: Concurrent live-alert quote merging and fail-closed session gating

## Status

Accepted (draft)

## Context

`AlertMonitor` refreshes intraday prices and evaluates live-price alerts in cycles that can overlap or finish out of order across snapshot updates, watchlist edits, midday exchange breaks, and session closes. Meanwhile, the API serves cached research overviews and ledger lenses whose embedded live alerts can expire between quote refreshes without rewriting snapshot files.

## Decision

- **Split-winner row merge:** When merging concurrent ticker observations in `_merge_ticker_row`, preserve the newer cycle/attempt ordering without rolling back a newer valid quote observation, keeping `lastValid*` fields and live-alert validity flags consistent.
  - [alert_monitor.py](../../hub/api/trading_max_api/alert_monitor.py) (`_merge_ticker_row`)
- **Authoritative newer-cycle ticker set:** In `LiveAlertStore.merge_save`, the newer cycle's ticker set is authoritative so a late older cycle can neither drop newly added tickers nor resurrect removed tickers (including when the watchlist becomes empty).
  - [alert_monitor.py](../../hub/api/trading_max_api/alert_monitor.py) (`LiveAlertStore.merge_save`)
- **Cross-snapshot alert invalidation:** Live-price alerts evaluated under an older snapshot or stale `held` status are never restored verbatim during a merge; `alertEvalKey` is cleared and alerts are re-evaluated against the authoritative snapshot and retained quote before publishing, or withdrawn.
  - [alert_monitor.py](../../hub/api/trading_max_api/alert_monitor.py) (`LiveAlertStore.merge_save`)
- **Fail-closed calendar coverage:** In `AlertMonitor._run_cycle`, if a ticker resolves to a known exchange calendar whose published schedule does not cover `started_at` (`calendar is not None` and `clock is None`), classify it into `unknown_outside_window` rather than falling through to the generic monitoring window.
  - [alert_monitor.py](../../hub/api/trading_max_api/alert_monitor.py) (`AlertMonitor._run_cycle`)
- **Multi-stage session & age re-verification:** After fetches and retries complete, re-verify every open ticker at `eval_now` so quotes from earlier sessions, midday breaks, unknown venues, or past `maxAgeSeconds` can never trigger live alerts. `_evaluate_alerts` refreshes per-ticker `clocks[ticker]` again at `trigger_now` immediately before triggering, and `_run_cycle` recomputes `open_tickers`/`closed_tickers` afterward so status timestamps reflect exchanges that closed mid-evaluation.
  - [alert_monitor.py](../../hub/api/trading_max_api/alert_monitor.py) (`AlertMonitor._run_cycle`, `AlertMonitor._evaluate_alerts`)
- **Research level age.** A partial refresh can retain an older ticker row. [ResearchLedger.alerts](../../hub/api/trading_max_api/research.py) compares the quote session date with the ticker's technical `as_of` and option `capturedAt` dates independently. The research stale thresholds allow up to four weekdays for support, resistance and SMA, and two for option walls. Missing or future dates suppress the corresponding live triggers. Historical snapshot analysis and [OTC quote grace](0150-monitoring-sessions-and-publication.md) remain available.
- **Cache-hit live alert re-evaluation:** `cached_research` (and the ledger lens path) re-evaluates live alerts on cache hits so quote max-age expiry, midday breaks, and session closes withdraw expired triggers immediately without rewriting cached files.
  - [app.py](../../hub/api/trading_max_api/app.py) (`create_app.cached_research`)

## Consequences

- Out-of-order refresh cycles cannot revive deleted watchlist rows, lose newer valid prices, or emit live alerts evaluated against stale holdings.
- Expiring live alerts disappear promptly on read even if the monitor is paused or mid-cycle, at the cost of a lightweight per-hit alert re-check.
- Any calendar schedule extension beyond its published window fails closed until the exchange calendar is updated.
