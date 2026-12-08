# ADR-0016: Data Source Freshness and Coverage Clocks

## Status

Accepted

## Context

Trading Max monitors multi-line external data sources (market feeds, official macroeconomic calendars, and research news) where individual lines fail independently, upcoming annual or monthly release pages legitimately return HTTP 404 prior to publication, and failed refresh attempts still write fresh diagnostic timestamps (`checked_at`, `error`). Without explicit aggregation and future-period rules, a single healthy peer or fresh failure diagnostic would hide a stale or never-succeeded line, while unpublished next-period official schedules would trigger false outage alerts.

## Decision

- **Not-yet-published future periods vs 404 regressions** — [`hub/backend/src/trading_max/domain/freshness.py`](../../hub/backend/src/trading_max/domain/freshness.py#L726-L758) (`evaluate_line_freshness`): Report `status='not_yet_published'` (`not_yet_due=True`, not failed) strictly when `availability == 'not_yet_published'`, `not ever_succeeded`, and either `publish_period_start is None` or publisher `local_today < publish_period_start`. When `not ever_succeeded` and `local_today >= publish_period_start`, reclassify `availability` to `'missing'` and return `status='never_succeeded'` (`failed=True`, adding `http_404_never_available` on HTTP 404). Lines with `ever_succeeded=True` bypass the `not_yet_published` branch and fall through to standard closed-session, schedule, and failure evaluation.
- **Whole-source `last_success_at` requires every active line** — [`hub/backend/src/trading_max/domain/freshness.py`](../../hub/backend/src/trading_max/domain/freshness.py#L1061-L1091) (`evaluate_source_freshness`): Set whole-source `last_success_at` to `min(last_success_at)` across active lines (excluding `closed`, `not_yet_published`, and `disabled`) only when *every* active line has a non-`None` `last_success_at`; otherwise return `None`. When no active lines exist, apply the same all-succeeded `min` rule across `closed` lines.
- **Oldest-row coverage clock for event sources** — [`hub/backend/src/trading_max/application/event_stages.py`](../../hub/backend/src/trading_max/application/event_stages.py#L74-L95) (`EventSourceStage.run`): When publishing news and calendar artifacts alongside fresh failure diagnostics (`checked_at`, `error`), set both content and status artifact `as_of` fields to `min` of non-empty row `as_of` values (`default=None`) rather than `max` or `checked_at`.

## Consequences

- Upcoming official calendar pages avoid false-positive 404 outage alerts prior to `publish_period_start`, while vanished previously working pages and overdue release pages fail loudly.
- A single succeeding line or fresh error diagnostic never masks a stale or never-succeeded peer in whole-source `last_success_at` or event-stage `as_of` timestamps.
- Verified by [`hub/backend/tests/unit/test_data_freshness.py`](../../hub/backend/tests/unit/test_data_freshness.py) (`test_one_line_succeeding_never_masks_never_succeeded_empty_or_stale_peer`, `test_macro_calendar_distinguishes_unpublished_next_month_from_404_regression`) and [`hub/backend/tests/unit/test_event_sources.py`](../../hub/backend/tests/unit/test_event_sources.py).
