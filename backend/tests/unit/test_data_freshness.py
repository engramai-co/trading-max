"""Synthetic and exchange-calendar unit tests for MON-4 per-source freshness."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
from trading_max.domain import (
    DATA_FRESHNESS_SCHEMA_VERSION,
    ExchangeSessionWindow,
    SourceFreshnessSpec,
    SourceLineObservation,
    StaticSessionCalendarProvider,
    build_freshness_report,
    classify_market_clock,
    evaluate_line_freshness,
    evaluate_source_freshness,
)
from trading_max.research.calendar import DefaultSessionCalendarProvider
from trading_max.research.calendars.catalog import CalendarSource, sources
from trading_max.research.calendars.refresh import refresh_calendar

FIXTURES = Path(__file__).parents[1] / "fixtures" / "calendars"
DECEMBER_PAGE = "fedmonth-2026-december"
JULY_PAGE = "fedmonth-2026-july"
JANUARY_PAGE = "fedmonth-2027-january"


def _http_error(status_code: int, url: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", url)
    response = httpx.Response(status_code, request=request)
    return httpx.HTTPStatusError(f"HTTP {status_code}", request=request, response=response)


def test_interval_source_records_not_due_due_stale_and_never_succeeded_separately() -> None:
    base = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    spec = SourceFreshnessSpec(
        source_id="synthetic_feed",
        channel="live",
        tier="core",
        expected_interval_seconds=300,
        grace_seconds=60,
    )

    awaiting = evaluate_source_freshness(
        spec,
        [SourceLineObservation(key="line_a", first_due_at=base + timedelta(minutes=5))],
        base,
    )
    assert awaiting.status == "not_due"
    assert awaiting.not_yet_due is True
    assert awaiting.due is False
    assert awaiting.never_succeeded is True
    assert awaiting.stale is False
    assert awaiting.failed is False

    never = evaluate_source_freshness(
        spec,
        [SourceLineObservation(key="line_a")],
        base,
    )
    assert never.status == "never_succeeded"
    assert never.never_succeeded is True
    assert never.due is True
    assert never.failed is True
    assert never.counts.never_succeeded == 1
    assert "never_succeeded" in never.reason_codes

    fresh = evaluate_source_freshness(
        spec,
        [SourceLineObservation(key="line_a", last_success_at=base)],
        base + timedelta(seconds=299),
    )
    assert fresh.status == "fresh"
    assert fresh.not_yet_due is True
    assert fresh.due is False
    assert fresh.stale is False
    assert fresh.failed is False
    assert fresh.coverage_ratio == 1.0

    due = evaluate_source_freshness(
        spec,
        [SourceLineObservation(key="line_a", last_success_at=base)],
        base + timedelta(seconds=330),
    )
    assert due.status == "due"
    assert due.due is True
    assert due.not_yet_due is False
    assert due.stale is False
    assert due.failed is False

    stale = evaluate_source_freshness(
        spec,
        [SourceLineObservation(key="line_a", last_success_at=base)],
        base + timedelta(seconds=361),
    )
    assert stale.status == "stale"
    assert stale.stale is True
    assert stale.due is True
    assert stale.failed is True
    assert stale.reason_codes == ["interval_missed"]

    # With default grace_seconds=0, missing the expected interval immediately fails.
    strict_spec = SourceFreshnessSpec(
        source_id="strict_feed",
        channel="live",
        tier="core",
        expected_interval_seconds=300,
    )
    strict_missed = evaluate_source_freshness(
        strict_spec,
        [SourceLineObservation(key="line_a", last_success_at=base)],
        base + timedelta(seconds=301),
    )
    assert strict_missed.status == "stale"
    assert strict_missed.failed is True


def test_one_line_succeeding_never_masks_never_succeeded_empty_or_stale_peer() -> None:
    now = datetime(2026, 12, 3, 12, 10, tzinfo=UTC)
    spec = SourceFreshnessSpec(
        source_id="multi_line",
        channel="main",
        tier="optional",
        expected_interval_seconds=300,
    )

    with_never = evaluate_source_freshness(
        spec,
        [
            SourceLineObservation(key="ok", last_success_at=now - timedelta(seconds=60)),
            SourceLineObservation(key="missing", empty_response=True, last_attempt_at=now),
        ],
        now,
    )
    assert with_never.status == "partial"
    assert with_never.partially_succeeded is True
    assert with_never.never_succeeded is True
    assert with_never.not_yet_due is True
    assert with_never.due is True
    assert with_never.failed is True
    assert with_never.last_success_at is None
    assert with_never.oldest_success_at == now - timedelta(seconds=60)
    assert with_never.newest_success_at == now - timedelta(seconds=60)
    assert with_never.coverage_ratio == 0.5
    assert with_never.counts.empty == 1
    assert with_never.counts.never_succeeded == 1
    assert with_never.counts.fresh == 1
    assert "partial_coverage" in with_never.reason_codes
    assert "empty_response" in with_never.reason_codes

    with_stale = evaluate_source_freshness(
        spec,
        [
            SourceLineObservation(key="ok", last_success_at=now - timedelta(seconds=30)),
            SourceLineObservation(key="old", last_success_at=now - timedelta(seconds=600)),
        ],
        now,
    )
    assert with_stale.status == "partial"
    assert with_stale.partially_succeeded is True
    assert with_stale.stale is True
    assert with_stale.failed is True
    assert with_stale.last_success_at == now - timedelta(seconds=600)
    assert with_stale.newest_success_at == now - timedelta(seconds=30)
    assert with_stale.coverage_ratio == 0.5


def test_synthetic_calendar_holiday_half_day_midday_break_and_reopen_grace() -> None:
    provider = StaticSessionCalendarProvider(
        {
            "XSYN": [
                # Wednesday regular day with a midday break 12:00-13:00 UTC.
                ExchangeSessionWindow(
                    calendar="XSYN",
                    session_date="2026-11-25",
                    open_at=datetime(2026, 11, 25, 9, 0, tzinfo=UTC),
                    close_at=datetime(2026, 11, 25, 17, 0, tzinfo=UTC),
                    break_start=datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
                    break_end=datetime(2026, 11, 25, 13, 0, tzinfo=UTC),
                ),
                # Thursday 2026-11-26 is omitted -> synthetic weekday holiday.
                # Friday 2026-11-27 is a half day closing at 13:00 UTC.
                ExchangeSessionWindow(
                    calendar="XSYN",
                    session_date="2026-11-27",
                    open_at=datetime(2026, 11, 27, 9, 0, tzinfo=UTC),
                    close_at=datetime(2026, 11, 27, 13, 0, tzinfo=UTC),
                    early_close=True,
                ),
            ]
        },
        timezones={"XSYN": "UTC"},
    )
    spec = SourceFreshnessSpec(
        source_id="syn_quotes",
        channel="alerts",
        tier="core",
        schedule_kind="exchange_session",
        expected_interval_seconds=300,
        calendar="XSYN",
        market_hours_only=True,
    )
    wed_quote = datetime(2026, 11, 25, 11, 58, tzinfo=UTC)

    # Midday break on Wednesday is closed, not stale.
    midday = datetime(2026, 11, 25, 12, 30, tzinfo=UTC)
    res_break = evaluate_source_freshness(
        spec,
        [
            SourceLineObservation(
                key="SYN",
                last_success_at=wed_quote,
                data_as_of=wed_quote,
                market_clock=classify_market_clock("XSYN", midday, provider),
                require_current_session=True,
            )
        ],
        midday,
    )
    assert res_break.status == "closed"
    assert res_break.stale is False
    assert res_break.failed is False
    assert res_break.reason_codes == ["market_break"]
    assert res_break.due_at == datetime(2026, 11, 25, 13, 0, tzinfo=UTC)

    # Weekday holiday (Thursday) is closed, not stale.
    holiday = datetime(2026, 11, 26, 11, 0, tzinfo=UTC)
    res_holiday = evaluate_source_freshness(
        spec,
        [
            SourceLineObservation(
                key="SYN",
                last_success_at=datetime(2026, 11, 25, 16, 59, tzinfo=UTC),
                market_clock=classify_market_clock("XSYN", holiday, provider),
                require_current_session=True,
            )
        ],
        holiday,
    )
    assert res_holiday.status == "closed"
    assert res_holiday.stale is False
    assert res_holiday.failed is False
    assert "holiday" in res_holiday.reason_codes

    # Friday right after open (09:02) with Wednesday quote is due, not yet stale.
    just_opened = datetime(2026, 11, 27, 9, 2, tzinfo=UTC)
    res_open_due = evaluate_source_freshness(
        spec,
        [
            SourceLineObservation(
                key="SYN",
                last_success_at=datetime(2026, 11, 25, 16, 59, tzinfo=UTC),
                data_as_of=datetime(2026, 11, 25, 16, 59, tzinfo=UTC),
                market_clock=classify_market_clock("XSYN", just_opened, provider),
                require_current_session=True,
            )
        ],
        just_opened,
    )
    assert res_open_due.status == "due"
    assert res_open_due.failed is False

    # Friday 09:06 (past the first 300s interval) without a Friday quote IS stale.
    missed_open = datetime(2026, 11, 27, 9, 6, tzinfo=UTC)
    res_open_stale = evaluate_source_freshness(
        spec,
        [
            SourceLineObservation(
                key="SYN",
                last_success_at=datetime(2026, 11, 25, 16, 59, tzinfo=UTC),
                data_as_of=datetime(2026, 11, 25, 16, 59, tzinfo=UTC),
                market_clock=classify_market_clock("XSYN", missed_open, provider),
                require_current_session=True,
            )
        ],
        missed_open,
    )
    assert res_open_stale.status == "stale"
    assert res_open_stale.failed is True
    assert "interval_missed" in res_open_stale.reason_codes

    # Friday 14:00 (after 13:00 early close) is closed, not stale.
    after_half_day = datetime(2026, 11, 27, 14, 0, tzinfo=UTC)
    res_half_closed = evaluate_source_freshness(
        spec,
        [
            SourceLineObservation(
                key="SYN",
                last_success_at=datetime(2026, 11, 27, 12, 55, tzinfo=UTC),
                market_clock=classify_market_clock("XSYN", after_half_day, provider),
                require_current_session=True,
            )
        ],
        after_half_day,
    )
    assert res_half_closed.status == "closed"
    assert res_half_closed.failed is False
    assert "early_close" in res_half_closed.reason_codes


def test_real_exchange_calendars_cover_holidays_half_days_and_dst() -> None:
    provider = DefaultSessionCalendarProvider()

    # US Thanksgiving holiday (2026-11-26) -> closed holiday.
    thanksgiving = classify_market_clock(
        "XNYS", datetime(2026, 11, 26, 16, 0, tzinfo=UTC), provider
    )
    assert thanksgiving.is_open is False
    assert thanksgiving.is_holiday is True

    # US Black Friday half day (2026-11-27): open at 17:30Z, closed at 18:30Z (early close 18:00Z).
    bf_open = classify_market_clock("XNYS", datetime(2026, 11, 27, 17, 30, tzinfo=UTC), provider)
    bf_closed = classify_market_clock("XNYS", datetime(2026, 11, 27, 18, 30, tzinfo=UTC), provider)
    assert bf_open.is_open is True and bf_open.is_early_close is True
    assert bf_closed.is_open is False and bf_closed.is_early_close is True

    # US spring-forward DST (2026-03-08): 14:00Z is closed on Fri Mar 6 (EST), open Mon Mar 9 (EDT).
    assert (
        classify_market_clock("XNYS", datetime(2026, 3, 6, 14, 0, tzinfo=UTC), provider).is_open
        is False
    )
    assert (
        classify_market_clock("XNYS", datetime(2026, 3, 9, 14, 0, tzinfo=UTC), provider).is_open
        is True
    )
    # 20:30Z is open on Fri Mar 6 (closes 21:00Z), closed Mon Mar 9 (closes 20:00Z).
    assert (
        classify_market_clock("XNYS", datetime(2026, 3, 6, 20, 30, tzinfo=UTC), provider).is_open
        is True
    )
    assert (
        classify_market_clock("XNYS", datetime(2026, 3, 9, 20, 30, tzinfo=UTC), provider).is_open
        is False
    )

    # US fall-back DST (2026-11-01): 14:00Z is open Fri Oct 30 (EDT), closed Mon Nov 2 (EST).
    assert (
        classify_market_clock("XNYS", datetime(2026, 10, 30, 14, 0, tzinfo=UTC), provider).is_open
        is True
    )
    assert (
        classify_market_clock("XNYS", datetime(2026, 11, 2, 14, 0, tzinfo=UTC), provider).is_open
        is False
    )

    # London Christmas Eve early close (12:30Z) and Christmas holiday.
    lon_eve_closed = classify_market_clock(
        "XLON", datetime(2026, 12, 24, 13, 0, tzinfo=UTC), provider
    )
    lon_xmas = classify_market_clock("XLON", datetime(2026, 12, 25, 10, 0, tzinfo=UTC), provider)
    assert lon_eve_closed.is_open is False and lon_eve_closed.is_early_close is True
    assert lon_xmas.is_open is False and lon_xmas.is_holiday is True


def test_local_times_schedule_handles_uk_dst_spring_forward_and_fall_back() -> None:
    spec = SourceFreshnessSpec(
        source_id="research_market",
        channel="main",
        tier="core",
        schedule_kind="local_times",
        expected_interval_seconds=28800,
        timezone="Europe/London",
        local_times=["06:30", "12:00", "17:30", "22:30"],
    )

    # Spring-forward 2026-03-29: 22:30 GMT -> 06:30 BST is 7h (22:30Z -> 05:30Z).
    sat_night_spring = datetime(2026, 3, 28, 22, 30, tzinfo=UTC)
    before_bst = evaluate_source_freshness(
        spec,
        [SourceLineObservation(key="SYNT", last_success_at=sat_night_spring)],
        datetime(2026, 3, 29, 5, 29, tzinfo=UTC),
    )
    after_bst = evaluate_source_freshness(
        spec,
        [SourceLineObservation(key="SYNT", last_success_at=sat_night_spring)],
        datetime(2026, 3, 29, 5, 31, tzinfo=UTC),
    )
    assert before_bst.status == "fresh" and before_bst.due_at == datetime(
        2026, 3, 29, 5, 30, tzinfo=UTC
    )
    assert after_bst.status == "stale" and after_bst.failed is True

    # Fall-back 2026-10-25: 22:30 BST -> 06:30 GMT is 9h (21:30Z -> 06:30Z).
    sat_night_fall = datetime(2026, 10, 24, 21, 30, tzinfo=UTC)
    still_fresh = evaluate_source_freshness(
        spec,
        [SourceLineObservation(key="SYNT", last_success_at=sat_night_fall)],
        datetime(2026, 10, 25, 5, 45, tzinfo=UTC),  # 8h15m elapsed, still before 06:30 GMT
    )
    missed_gmt = evaluate_source_freshness(
        spec,
        [SourceLineObservation(key="SYNT", last_success_at=sat_night_fall)],
        datetime(2026, 10, 25, 6, 31, tzinfo=UTC),
    )
    assert still_fresh.status == "fresh" and still_fresh.failed is False
    assert still_fresh.due_at == datetime(2026, 10, 25, 6, 30, tzinfo=UTC)
    assert missed_gmt.status == "stale" and missed_gmt.failed is True


def test_macro_calendar_distinguishes_unpublished_next_month_from_404_regression() -> None:
    dec_now = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
    catalog_dec = {item.key: item for item in sources(dec_now.date())}
    next_month = catalog_dec["fedmonth-2027-january"]
    current_month = catalog_dec["fedmonth-2026-december"]
    assert next_month.publish_period_start == date(2027, 1, 1)
    assert current_month.publish_period_start is None

    fedmonth_body = (FIXTURES / "fedmonth.html").read_bytes()

    # 1. Next-month page returning 404 before January with no prior success -> not_yet_published.
    first = refresh_calendar(
        {},
        dec_now,
        lambda url: (
            fedmonth_body
            if "2026-december" in url
            else (_ for _ in ()).throw(_http_error(404, url))
        ),
        catalog=lambda _: [current_month, next_month],
    )
    jan_row = first["sources"]["fedmonth-2027-january"]
    assert jan_row["availability"] == "not_yet_published"
    assert jan_row["error"] is None
    assert jan_row["http_status"] == 404
    assert jan_row["ever_succeeded"] is False
    assert first["sources"]["fedmonth-2026-december"]["availability"] == "available"

    # 2. A non-404 error (HTTP 500) on a next-month page IS a real failure.
    err_500 = refresh_calendar(
        {},
        dec_now,
        lambda url: (_ for _ in ()).throw(_http_error(500, url)),
        catalog=lambda _: [next_month],
    )
    assert err_500["sources"]["fedmonth-2027-january"]["availability"] == "error"
    assert err_500["sources"]["fedmonth-2027-january"]["error"] == "HTTPStatusError"
    assert err_500["sources"]["fedmonth-2027-january"]["http_status"] == 500

    # 3. Once the next-month page publishes successfully and later returns 404 -> missing_after_available.
    published_at = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    published = refresh_calendar(
        first,
        published_at,
        lambda _url: fedmonth_body,
        catalog=lambda _: [current_month, next_month],
    )
    assert published["sources"]["fedmonth-2027-january"]["availability"] == "available"
    assert published["sources"]["fedmonth-2027-january"]["ever_succeeded"] is True

    regressed_at = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
    regressed = refresh_calendar(
        published,
        regressed_at,
        lambda url: (
            fedmonth_body
            if "2026-december" in url
            else (_ for _ in ()).throw(_http_error(404, url))
        ),
        catalog=lambda _: [current_month, next_month],
    )
    regressed_jan = regressed["sources"]["fedmonth-2027-january"]
    assert regressed_jan["availability"] == "missing_after_available"
    assert regressed_jan["http_status"] == 404
    assert regressed_jan["ever_succeeded"] is True
    assert regressed_jan["error"] == "HTTPStatusError"
    assert regressed_jan["as_of"] == published_at.isoformat()

    # 4. If next-month page was STILL never published when January begins in New York (EST = UTC-5),
    # cache is bypassed and 404 fails; before NY midnight it stays not_yet_published.
    jan_1_est = datetime(2027, 1, 1, 5, 0, tzinfo=UTC)
    still_missing_dec31 = refresh_calendar(
        {},
        datetime(2026, 12, 31, 20, 0, tzinfo=UTC),
        lambda url: (_ for _ in ()).throw(_http_error(404, url)),
        catalog=lambda _: [next_month],
    )
    assert (
        still_missing_dec31["sources"]["fedmonth-2027-january"]["availability"]
        == "not_yet_published"
    )
    jan_source = CalendarSource(
        **{**next_month.__dict__, "publish_period_start": None},
    )
    after_rollover = refresh_calendar(
        still_missing_dec31,
        jan_1_est,
        lambda url: (_ for _ in ()).throw(_http_error(404, url)),
        catalog=lambda _: [jan_source],
    )
    rolled = after_rollover["sources"]["fedmonth-2027-january"]
    assert rolled["availability"] == "missing"
    assert rolled["error"] == "HTTPStatusError"
    assert rolled["http_status"] == 404


def test_session_window_rejects_midday_break_observations() -> None:
    session = ExchangeSessionWindow(
        calendar="XSYN",
        session_date="2026-08-03",
        open_at=datetime(2026, 8, 3, 1, 30, tzinfo=UTC),
        close_at=datetime(2026, 8, 3, 7, 0, tzinfo=UTC),
        break_start=datetime(2026, 8, 3, 3, 0, tzinfo=UTC),
        break_end=datetime(2026, 8, 3, 4, 0, tzinfo=UTC),
    )
    assert session.contains_observation(datetime(2026, 8, 3, 2, 59, tzinfo=UTC)) is True
    assert session.contains_observation(datetime(2026, 8, 3, 3, 0, tzinfo=UTC)) is False
    assert session.contains_observation(datetime(2026, 8, 3, 3, 59, tzinfo=UTC)) is False
    assert session.contains_observation(datetime(2026, 8, 3, 4, 0, tzinfo=UTC)) is True
    assert session.contains_observation(datetime(2026, 8, 3, 7, 0, tzinfo=UTC)) is True


def test_fedmonth_month_rollover_uses_new_york_local_date_in_winter_and_summer() -> None:
    from trading_max.research.calendars.catalog import sources_for_instant

    spec = SourceFreshnessSpec(
        source_id="macro_calendar",
        channel="main",
        expected_interval_seconds=86400,
    )
    fedmonth_body = (FIXTURES / "fedmonth.html").read_bytes()

    # Winter EST (UTC-5): 2026-12-01 00:05Z is 2026-11-30 19:05 in New York.
    winter_before = datetime(2026, 12, 1, 0, 5, tzinfo=UTC)
    winter_edge = datetime(2026, 12, 1, 4, 59, tzinfo=UTC)
    winter_after = datetime(2026, 12, 1, 5, 0, tzinfo=UTC)

    winter_cat_before = {item.key: item for item in sources_for_instant(winter_before)}
    assert "fedmonth-2026-november" in winter_cat_before
    assert winter_cat_before["fedmonth-2026-december"].publish_period_start == date(2026, 12, 1)

    winter_cat_after = {item.key: item for item in sources_for_instant(winter_after)}
    assert "fedmonth-2026-november" not in winter_cat_after
    assert winter_cat_after["fedmonth-2026-december"].publish_period_start is None
    assert winter_cat_after["fedmonth-2027-january"].publish_period_start == date(2027, 1, 1)

    winter_calls: list[str] = []

    def winter_fetch(url: str) -> bytes:
        winter_calls.append(url)
        if "2026-december" in url:
            raise _http_error(404, url)
        return fedmonth_body

    w1 = refresh_calendar({}, winter_before, winter_fetch)
    dec_row = w1["sources"]["fedmonth-2026-december"]
    assert dec_row["availability"] == "not_yet_published"
    assert dec_row["error"] is None
    assert dec_row["zone"] == "America/New_York"

    # Still before NY midnight -> 20h cache applies (no refetch of 2026-december) & evaluator agrees.
    winter_calls.clear()
    w2 = refresh_calendar(w1, winter_edge, winter_fetch)
    assert not any("2026-december" in url for url in winter_calls)
    assert w2["sources"]["fedmonth-2026-december"]["availability"] == "not_yet_published"
    eval_w_before = evaluate_source_freshness(
        spec,
        [
            SourceLineObservation(
                key=DECEMBER_PAGE,
                public=True,
                availability="not_yet_published",
                http_status=404,
                publish_period_start=date(2026, 12, 1),
                publish_timezone="America/New_York",
            )
        ],
        winter_edge,
    )
    assert eval_w_before.status == "not_yet_published"
    assert eval_w_before.failed is False
    assert eval_w_before.due_at == winter_after

    # At NY midnight (05:00Z): cache invalidated -> refetches & fails; evaluator also flips.
    winter_calls.clear()
    w3 = refresh_calendar(w2, winter_after, winter_fetch)
    assert any("2026-december" in url for url in winter_calls)
    assert w3["sources"]["fedmonth-2026-december"]["availability"] == "missing"
    assert w3["sources"]["fedmonth-2026-december"]["error"] == "HTTPStatusError"
    eval_w_after = evaluate_source_freshness(
        spec,
        [
            SourceLineObservation(
                key=DECEMBER_PAGE,
                public=True,
                availability="not_yet_published",
                http_status=404,
                publish_period_start=date(2026, 12, 1),
                publish_timezone="America/New_York",
            )
        ],
        winter_after,
    )
    assert eval_w_after.status == "never_succeeded"
    assert eval_w_after.failed is True
    assert "http_404_never_available" in eval_w_after.reason_codes

    # Summer EDT (UTC-4): 2026-07-01 03:59Z is 2026-06-30 23:59 EDT; rolls at 04:00Z.
    summer_before = datetime(2026, 7, 1, 0, 5, tzinfo=UTC)
    summer_edge = datetime(2026, 7, 1, 3, 59, tzinfo=UTC)
    summer_after = datetime(2026, 7, 1, 4, 0, tzinfo=UTC)
    summer_cat_before = {item.key: item for item in sources_for_instant(summer_before)}
    assert summer_cat_before["fedmonth-2026-july"].publish_period_start == date(2026, 7, 1)
    summer_cat_after = {item.key: item for item in sources_for_instant(summer_after)}
    assert summer_cat_after["fedmonth-2026-july"].publish_period_start is None

    s_obs = SourceLineObservation(
        key=JULY_PAGE,
        public=True,
        availability="not_yet_published",
        http_status=404,
        publish_period_start=date(2026, 7, 1),
        publish_timezone="America/New_York",
    )
    eval_s_before = evaluate_source_freshness(spec, [s_obs], summer_edge)
    assert eval_s_before.status == "not_yet_published"
    assert eval_s_before.failed is False
    assert eval_s_before.due_at == summer_after
    eval_s_after = evaluate_source_freshness(spec, [s_obs], summer_after)
    assert eval_s_after.status == "never_succeeded"
    assert eval_s_after.failed is True


def test_report_redaction_and_future_clock_skew() -> None:
    now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    private_source = evaluate_source_freshness(
        SourceFreshnessSpec(
            source_id="research_news", channel="main", expected_interval_seconds=21600
        ),
        [
            SourceLineObservation(
                key="SECRET_HOLDING",
                public=False,
                last_success_at=now + timedelta(minutes=10),
            )
        ],
        now,
    )
    public_source = evaluate_source_freshness(
        SourceFreshnessSpec(
            source_id="macro_calendar", channel="main", expected_interval_seconds=86400
        ),
        [
            SourceLineObservation(
                key=JANUARY_PAGE,
                public=True,
                availability="not_yet_published",
                http_status=404,
                publish_period_start=date(2027, 1, 1),
            )
        ],
        now,
    )
    report = build_freshness_report(
        [private_source, public_source], now=now, snapshot_run_id="run-1"
    )
    assert report.schema_version == DATA_FRESHNESS_SCHEMA_VERSION
    assert private_source.lines[0].clock_skew_seconds == 600.0
    assert "clock_skew_future" in private_source.reason_codes

    redacted = report.redacted()
    dumped = redacted.model_dump_json()
    assert "SECRET_HOLDING" not in dumped
    assert "fedmonth-2027-january" in dumped
    assert redacted.sources[0].lines == []
    assert redacted.sources[0].lines_redacted is True
    assert redacted.sources[0].counts.expected == 1
    assert redacted.sources[1].lines_redacted is False


def test_xses_out_of_coverage_calendar_is_unknown_not_holiday() -> None:
    provider = DefaultSessionCalendarProvider()
    bounds = provider.coverage_bounds("XSES")
    assert bounds == (date(1986, 1, 1), date(2026, 12, 31))

    # Within published coverage: Christmas Day 2026 in Singapore is a true weekday holiday.
    christmas = classify_market_clock("XSES", datetime(2026, 12, 25, 4, 0, tzinfo=UTC), provider)
    assert christmas.coverage_known is True
    assert christmas.is_open is False
    assert christmas.is_holiday is True

    # Beyond 2026-12-31 (both within 14 days of year-end and on 2027-01-18):
    # coverage is unknown and MUST NOT be misclassified as a holiday.
    for probe in (
        datetime(2027, 1, 4, 4, 0, tzinfo=UTC),
        datetime(2027, 1, 18, 4, 0, tzinfo=UTC),
    ):
        clock = classify_market_clock("XSES", probe, provider)
        assert clock.coverage_known is False
        assert clock.is_open is False
        assert clock.is_holiday is False
        assert clock.latest_session is None
        assert clock.next_session is None

        line = evaluate_line_freshness(
            SourceFreshnessSpec(
                source_id="alert_quotes_held",
                channel="alerts",
                tier="core",
                schedule_kind="exchange_session",
                expected_interval_seconds=300,
                market_hours_only=True,
            ),
            SourceLineObservation(
                key="SYN.SI",
                calendar="XSES",
                market_clock=clock,
                require_current_session=True,
            ),
            probe,
        )
        assert line.status == "never_succeeded"
        assert line.failed is True
        assert line.closed is False
        assert line.market_open is None
        assert "unknown_exchange" in line.reason_codes
        assert "holiday" not in line.reason_codes

    # Bounded synthetic provider behaves identically outside its declared coverage window.
    bounded = StaticSessionCalendarProvider(
        {"XSYN": []},
        timezones={"XSYN": "UTC"},
        bounds={"XSYN": (date(2026, 1, 1), date(2026, 12, 31))},
    )
    in_range = classify_market_clock("XSYN", datetime(2026, 12, 28, 10, 0, tzinfo=UTC), bounded)
    out_range = classify_market_clock("XSYN", datetime(2027, 1, 18, 10, 0, tzinfo=UTC), bounded)
    assert in_range.coverage_known is True and in_range.is_holiday is True
    assert out_range.coverage_known is False and out_range.is_holiday is False
