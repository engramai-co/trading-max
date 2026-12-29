# ADR-0016: Data Source Freshness and Coverage Clocks

## Status

Accepted

## Context

Trading Max monitors multi-line external data sources (market feeds, official macroeconomic calendars, and research news) where individual lines fail independently, upcoming annual or monthly release pages legitimately return HTTP 404 prior to publication, and failed refresh attempts still write fresh diagnostic timestamps (`checked_at`, `error`). Without explicit aggregation and future-period rules, a single healthy peer or fresh failure diagnostic would hide a stale or never-succeeded line, while unpublished next-period official schedules would trigger false outage alerts.

## Decision

- **Not-yet-published future periods vs 404 regressions** — [`hub/backend/src/trading_max/domain/freshness.py`](../../hub/backend/src/trading_max/domain/freshness.py#L726-L758) (`evaluate_line_freshness`): Report `status='not_yet_published'` (`not_yet_due=True`, not failed) strictly when `availability == 'not_yet_published'`, `not ever_succeeded`, and either `publish_period_start is None` or publisher `local_today < publish_period_start`. When `not ever_succeeded` and `local_today >= publish_period_start`, reclassify `availability` to `'missing'` and return `status='never_succeeded'` (`failed=True`, adding `http_404_never_available` on HTTP 404). Lines with `ever_succeeded=True` bypass the `not_yet_published` branch and fall through to standard closed-session, schedule, and failure evaluation.
- **Whole-source `last_success_at` requires every active line** — [`hub/backend/src/trading_max/domain/freshness.py`](../../hub/backend/src/trading_max/domain/freshness.py#L1061-L1091) (`evaluate_source_freshness`): Set whole-source `last_success_at` to `min(last_success_at)` across active lines (excluding `closed`, `not_yet_published`, and `disabled`) only when *every* active line has a non-`None` `last_success_at`; otherwise return `None`. When no active lines exist, apply the same all-succeeded `min` rule across `closed` lines.
- **Event coverage** — [`EventSourceStage.run`](../../hub/backend/src/trading_max/application/event_stages.py) stamps each new content or status reference with the earliest non-empty row `as_of`, or `None` if all are absent. Unchanged content and status each retain their previous reference and timestamp independently.
- **Broker reconciliation** — [Runtime freshness](../../hub/api/trading_max_api/freshness.py) uses each account's observation time from its verified full-sync artifact (`raw/trading212/{profile}.json`). Intraday observations and account summaries rebuilt without a sync can advance `broker_live`. Neither establishes ledger coverage.

## Consequences

- Upcoming official calendar pages avoid false-positive 404 outage alerts prior to `publish_period_start`, while vanished previously working pages and overdue release pages fail loudly.
- Event `as_of` can be present even when a row has never succeeded. Use whole-source `last_success_at` to check whether every active line has succeeded.
- A partial broker sync leaves a failed account at its previous verified observation. Without a verified observation for every active account, `broker_reconciliation.last_success_at` is absent.
- Verified by the [source freshness](../../hub/backend/tests/unit/test_data_freshness.py), [event coverage](../../hub/backend/tests/unit/test_event_sources.py) and [broker reconciliation](../../hub/api/tests/test_broker_reconciliation_freshness.py) tests.
