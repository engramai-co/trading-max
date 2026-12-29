"""Exchange sessions and refresh timing for the sector boards.

Each market's regular sessions come from its exchange calendar. A board is
refreshed while its session trades and once more after the close, when the
official closing prices have settled; a midday break pauses the refreshes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import pandas as pd
from exchange_calendars.exchange_calendar_xshg import XSHGExchangeCalendar
from trading_max.infrastructure.sector_prices import SparkSeries
from trading_max.research.calendar import market_calendar

from .india_sessions import INDIAN_EXCHANGES, india_calendar_known, india_sessions
from .sector_models import SectorMarketCode, SectorSessionWindow


@dataclass(frozen=True, slots=True)
class MarketCalendar:
    calendar: str
    timezone: str
    refresh_minutes: int = 10
    quote_weight: float = 1.0
    listing_calendars: tuple[tuple[str, str], ...] = ()


MARKETS: dict[SectorMarketCode, MarketCalendar] = {
    "us": MarketCalendar("XNYS", "America/New_York", refresh_minutes=20),
    "uk": MarketCalendar("XLON", "Europe/London"),
    "hk": MarketCalendar("XHKG", "Asia/Hong_Kong"),
    "kr": MarketCalendar("XKRX", "Asia/Seoul"),
    "jp": MarketCalendar("XTKS", "Asia/Tokyo"),
    "eu": MarketCalendar("XETR", "Europe/London", refresh_minutes=30, quote_weight=0.95),
    "tw": MarketCalendar("XTAI", "Asia/Taipei", listing_calendars=((".TWO", "ROCO"),)),
    "in": MarketCalendar(
        "XNSE",
        "Asia/Kolkata",
        refresh_minutes=20,
        quote_weight=0.95,
        listing_calendars=((".BO", "XBOM"),),
    ),
    "ca": MarketCalendar("XTSE", "America/Toronto"),
    "au": MarketCalendar("XASX", "Australia/Sydney"),
}

COMPLETE_AFTER = timedelta(minutes=30)
CLOSING_AUCTION = timedelta(minutes=15)
BREAK_TAIL = timedelta(minutes=10)
GIVE_UP_AFTER = timedelta(hours=3)
BACKFILL_ATTEMPTS = 3


def _utc(value: object) -> datetime | None:
    if value is None or pd.isna(value):
        return None
    stamp = pd.Timestamp(value)
    stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
    return stamp.to_pydatetime()


@lru_cache(maxsize=256)
def sessions_between(
    market: SectorMarketCode, start: date, end: date
) -> tuple[SectorSessionWindow, ...]:
    """Regular sessions whose dates fall from `start` to `end`, in UTC."""

    return exchange_sessions(MARKETS[market].calendar, start, end)


class _ShanghaiCalendar(XSHGExchangeCalendar):
    @classmethod
    def precomputed_holidays(cls) -> pd.DatetimeIndex:
        closures = pd.to_datetime(
            [
                "2027-01-01",
                "2027-02-05",
                "2027-02-08",
                "2027-02-09",
                "2027-02-10",
                "2027-02-11",
                "2027-02-12",
                "2027-04-05",
                "2027-05-03",
                "2027-05-04",
                "2027-05-05",
                "2027-06-09",
                "2027-09-15",
                "2027-10-01",
                "2027-10-04",
                "2027-10-05",
                "2027-10-06",
                "2027-10-07",
            ]
        )
        return super().precomputed_holidays().union(closures)


XSHG_START = _ShanghaiCalendar.bound_min().date()
XSHG_END = _ShanghaiCalendar.bound_max().date()


@lru_cache(maxsize=1)
def _shanghai_calendar() -> _ShanghaiCalendar:
    return _ShanghaiCalendar(start=XSHG_START, end=XSHG_END)


def calendar_known(name: str, timezone: str, now: datetime) -> bool:
    if name == "XSHG":
        return XSHG_START <= now.astimezone(ZoneInfo(timezone)).date() <= XSHG_END
    if name in INDIAN_EXCHANGES:
        return india_calendar_known(name, now)
    return True


_TWSE_CLOSURES = {date(2027, 2, 2), date(2027, 2, 3), date(2027, 4, 6), date(2027, 12, 24)}


@lru_cache(maxsize=256)
def exchange_sessions(
    name: str, start: date, end: date, *, buffer_years: int = 1
) -> tuple[SectorSessionWindow, ...]:
    if name in INDIAN_EXCHANGES:
        return india_sessions(name, start, end)
    name = "XTAI" if name == "ROCO" else name
    if name == "XSHG":
        calendar = _shanghai_calendar()
    else:
        calendar = market_calendar(name, start.year, end.year, buffer_years=buffer_years)
    schedule = calendar.schedule.loc[pd.Timestamp(start) : pd.Timestamp(end)]
    windows = []
    for label, row in schedule.iterrows():
        day = pd.Timestamp(label).date()
        if name == "XTAI" and day in _TWSE_CLOSURES:
            continue
        opened, closed = _utc(row["open"]), _utc(row["close"])
        if opened is None or closed is None:
            continue
        windows.append(
            SectorSessionWindow(
                date=day.isoformat(),
                open=opened,
                close=closed,
                break_start=_utc(row.get("break_start")),
                break_end=_utc(row.get("break_end")),
            )
        )
    return tuple(windows)


def latest_session(market: SectorMarketCode, now: datetime) -> SectorSessionWindow | None:
    """The latest session that has opened by `now`."""

    calendar = MARKETS[market]
    if not calendar_known(calendar.calendar, calendar.timezone, now):
        return None
    started = [
        session
        for session in sessions_between(
            market, (now - timedelta(days=14)).date(), (now + timedelta(days=1)).date()
        )
        if session.open <= now
    ]
    return started[-1] if started else None


def next_session(market: SectorMarketCode, now: datetime) -> SectorSessionWindow | None:
    """The first session that opens after `now`."""

    calendar = MARKETS[market]
    if not calendar_known(calendar.calendar, calendar.timezone, now):
        return None
    return next(
        (
            session
            for session in sessions_between(
                market, (now - timedelta(days=1)).date(), (now + timedelta(days=14)).date()
            )
            if session.open > now
        ),
        None,
    )


def prior_session_dates(market: SectorMarketCode, session_date: str, count: int) -> list[str]:
    """The `count` session dates before `session_date`, oldest first."""

    if count <= 0:
        return []
    day = date.fromisoformat(session_date)
    sessions = sessions_between(
        market, day - timedelta(days=count * 3 + 14), day - timedelta(days=1)
    )
    return [session.date for session in sessions][-count:]


def in_break(session: SectorSessionWindow, now: datetime) -> bool:
    """Inside a midday break, after the slot that captures the morning's close."""

    return (
        session.break_start is not None
        and session.break_end is not None
        and session.break_start + BREAK_TAIL <= now < session.break_end
    )


def board_complete(session: SectorSessionWindow, fetched_at: datetime) -> bool:
    return fetched_at >= session.close + COMPLETE_AFTER


def provider_previous_close(
    series: SparkSeries | None, session: SectorSessionWindow
) -> float | None:
    """Use the previous close only when Yahoo identifies this exact session."""
    if series is not None and series.session_start == int(session.open.timestamp()):
        return series.previous_close
    return None


def provider_session_close(
    series: SparkSeries | None, session: SectorSessionWindow, as_of: datetime
) -> float | None:
    """Use Yahoo's finished-session mark only for the matching exchange window."""
    if series is None or series.session_end is None or as_of < session.close:
        return None
    end = series.session_end
    opened = session.open.timestamp()
    if not opened <= end <= min(as_of, session.close + CLOSING_AUCTION).timestamp():
        return None
    if series.fetched_at is not None and series.fetched_at.timestamp() < end:
        return None
    last = max(
        (
            (stamp, value)
            for stamp, value in zip(series.timestamps, series.closes, strict=False)
            if opened <= stamp <= end and value is not None
        ),
        default=None,
    )
    if last is None:
        return None
    if series.full_day_price is not None:
        return series.full_day_price
    return last[1] if last[0] == end else None


def is_due(
    session: SectorSessionWindow,
    board_session: str | None,
    board_complete: bool,
    now: datetime,
    *,
    backfill_attempts: int = 0,
) -> bool:
    """Whether a market's board needs a refresh at `now`.

    A board is refreshed until it holds the current session's closing prices,
    never during a midday break, and at most until a few hours after the
    close: a session whose prices never arrive keeps the last board rather
    than polling all night. Later still, a market without the latest session's
    closing board (none at all, an older session's, or this session's unsettled
    one, as after a restart) is filled from that session, but only
    ``BACKFILL_ATTEMPTS`` times.
    """

    if in_break(session, now):
        return False
    if board_session is not None and (
        board_session > session.date or (board_session == session.date and board_complete)
    ):
        return False
    if now <= session.close + COMPLETE_AFTER + GIVE_UP_AFTER:
        return True
    return backfill_attempts < BACKFILL_ATTEMPTS


__all__ = [
    "BACKFILL_ATTEMPTS",
    "BREAK_TAIL",
    "COMPLETE_AFTER",
    "GIVE_UP_AFTER",
    "MARKETS",
    "MarketCalendar",
    "board_complete",
    "in_break",
    "is_due",
    "latest_session",
    "next_session",
    "prior_session_dates",
    "sessions_between",
]
