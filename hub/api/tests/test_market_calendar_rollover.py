from datetime import date, datetime, timedelta

import pytest
from trading_max.reference.indices import INDEX_REGISTRY
from trading_max_api.alert_monitor import ApiSessionCalendarProvider, classify_session_clock
from trading_max_api.global_markets import market_windows
from trading_max_api.indices import _index_clock
from trading_max_api.sector_sessions import exchange_sessions, latest_session, next_session


@pytest.mark.parametrize("day", ["2026-12-31", "2027-01-04"])
@pytest.mark.parametrize(
    "market, mic, index, opened, closed",
    [
        ("cn", "XSHG", "sse-composite", "01:30", "07:00"),
        ("in", "XNSE", "nifty-50", "03:45", "10:00"),
        ("in", "XBOM", "sensex", "03:45", "10:00"),
    ],
)
def test_market_clocks_agree_across_new_year(day, market, mic, index, opened, closed):
    now = datetime.fromisoformat(f"{day}T05:00Z")
    windows = market_windows(market, now - timedelta(days=7), now)
    assert windows
    current = windows[-1]
    assert current.open == datetime.fromisoformat(f"{day}T{opened}Z")
    assert current.close == datetime.fromisoformat(f"{day}T{closed}Z")
    assert _index_clock(INDEX_REGISTRY[index], now)[1:] == (current, windows[-2].date)
    provider = ApiSessionCalendarProvider()
    assert not classify_session_clock(mic, current.open - timedelta(seconds=1), provider).is_open
    assert classify_session_clock(mic, current.open, provider).is_open
    assert classify_session_clock(mic, now, provider).is_open
    assert not classify_session_clock(mic, current.close, provider).is_open
    if market == "cn":
        assert classify_session_clock(
            mic, datetime.fromisoformat(f"{day}T03:30Z"), provider
        ).in_break
    else:
        assert latest_session("in", now) == current
        assert next_session("in", now).date == (
            "2027-01-01" if day == "2026-12-31" else "2027-01-05"
        )


@pytest.mark.parametrize(
    "mic, holiday, count",
    [("XSHG", "2027-01-01", 243), ("XNSE", "2027-01-26", 251), ("XBOM", "2027-01-26", 251)],
)
def test_known_holidays_and_verified_regular_sessions(mic, holiday, count):
    windows = exchange_sessions(mic, date(2027, 1, 1), date(2028, 1, 4))
    assert len(windows) == count
    assert windows[-1].date == "2027-12-31"
    now = datetime.fromisoformat(f"{holiday}T05:00Z")
    assert classify_session_clock(mic, now, ApiSessionCalendarProvider()).is_holiday


@pytest.mark.parametrize(
    "market, mic, boundary",
    [
        ("cn", "XSHG", "2027-12-31T16:00Z"),
        ("in", "XNSE", "2027-12-31T18:30Z"),
        ("in", "XBOM", "2027-12-31T18:30Z"),
        ("in", "XNSE", "2027-10-28T18:30Z"),
        ("in", "XBOM", "2027-10-28T18:30Z"),
    ],
)
def test_unknown_sessions_start_at_local_midnight(market, mic, boundary):
    now = datetime.fromisoformat(boundary)
    before = now - timedelta(seconds=1)
    provider = ApiSessionCalendarProvider()
    assert classify_session_clock(mic, before, provider) is not None
    assert classify_session_clock(mic, now, provider) is None
    assert market_windows(market, before, now) is None
    if market == "in":
        assert latest_session("in", now) is None
        assert next_session("in", now) is None
