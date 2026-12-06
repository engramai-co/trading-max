"""Exchange sessions used by research, independent of account NAV sampling."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import lru_cache

import exchange_calendars as xcals
import numpy as np
import pandas as pd
from exchange_calendars.common_holidays import ascension_day, corpus_christi, whit_monday
from exchange_calendars.errors import CalendarError
from exchange_calendars.exchange_calendar import HolidayCalendar
from exchange_calendars.exchange_calendar_xfra import XFRAExchangeCalendar
from pandas.tseries.holiday import EasterMonday, GoodFriday, Holiday
from pydantic import Field

from trading_max.domain import DomainModel, ExchangeSessionWindow

from .venues import VenueResolution, provider_claim, resolve_venue, row_claims, watchlist_claim

# A schedule covers the recent sessions a quote or broker price can belong to
# and the coming ones a page can stay open into.
SCHEDULE_BEFORE = timedelta(days=14)
SCHEDULE_AFTER = timedelta(days=10)


class ScheduledSession(DomainModel):
    """One regular session as the exchange schedules it, in UTC."""

    date: str
    open: str
    close: str


class SessionSchedule(DomainModel):
    """An exchange's sessions around the time a quote was served.

    Holidays are absent and early closes keep their earlier close, so a client
    can tell the latest completed session, the one before it and whether one is
    open at any moment in the window without a calendar of its own. ``until``
    is when the first session after the listed ones opens: up to then the list
    is complete, and from then on it no longer says which session is current.
    """

    calendar: str
    sessions: list[ScheduledSession] = Field(default_factory=list)
    until: str | None = None


def fx_rate_due(days: pd.DatetimeIndex) -> np.ndarray:
    """Whether each day should have a daily exchange rate of its own.

    None is due at weekends, on Christmas Day and New Year's Day, when the
    currency market closes, or on Good Friday and Easter Monday, which the
    provider can skip.
    """

    first, last = days.min(), days.max()
    easter = GoodFriday.dates(first, last).union(EasterMonday.dates(first, last))
    holiday = ((days.month == 12) & (days.day == 25)) | ((days.month == 1) & (days.day == 1))
    return np.asarray((days.weekday < 5) & ~holiday & ~days.isin(easter))


def calendar_name(exchange: str | None) -> str | None:
    return resolve_venue(None, provider_claim(exchange)).calendar


def listing_venues(symbol: str | None, exchange: str | None) -> frozenset[str]:
    return resolve_venue(symbol, watchlist_claim(symbol, exchange)).venues


def listing_calendar(symbol: str | None, exchange: str | None, timezone: str | None) -> str | None:
    return resolve_venue(symbol, provider_claim(exchange)).calendar


class _FrankfurtEquitiesCalendar(XFRAExchangeCalendar):
    """Frankfurt floor-market shares and funds follow their own extended session."""

    open_times = ((None, time(8)),)
    close_times = ((None, time(20)), (pd.Timestamp("2021-11-29"), time(22)))

    @property
    def special_closes(self):
        traded_holidays = HolidayCalendar(
            [
                ascension_day(start_date="2021-11-29"),
                whit_monday(start_date="2021-11-29"),
                corpus_christi(start_date="2021-11-29"),
                Holiday(
                    "German Unity Day",
                    month=10,
                    day=3,
                    start_date="2021-11-29",
                    days_of_week=(0, 1, 2, 3, 4),
                ),
            ]
        )
        return [*super().special_closes, (time(20), traded_holidays)]


@lru_cache(maxsize=64)
def market_calendar(name: str, first_year: int, last_year: int, *, buffer_years: int = 1):
    start = f"{first_year - buffer_years}-01-01"
    end = f"{last_year + buffer_years}-12-31"
    if name == "XFRA":
        return _FrankfurtEquitiesCalendar(start=start, end=end)
    return xcals.get_calendar(name, start=start, end=end)


@lru_cache(maxsize=256)
def listing_closure_date(name: str, since: datetime, observed: datetime) -> date | None:
    """The exchange-local date when the measured window covers no scheduled trading.

    The observation's exchange-local day must itself be sessionless, so a zero
    from the first broker poll before the open stays a zero. Check for any
    earlier session in the measured window as well: a London Friday baseline
    can carry that Friday's trading into a weekend observation.
    """
    # A UTC year boundary can also cross the exchange's local year boundary.
    try:
        cal = market_calendar(name, since.year, observed.year, buffer_years=0)
        first = since.astimezone(cal.tz).date()
        last = observed.astimezone(cal.tz).date()
        if first.year != since.year or last.year != observed.year:
            cal = market_calendar(name, first.year, last.year, buffer_years=0)
    except (CalendarError, ValueError):
        return None

    sessions = cal.schedule.loc[first.isoformat() : last.isoformat()]
    if not sessions.empty and sessions.index[-1].date() == last:
        return None
    overlaps = ((sessions["close"] >= since) & (sessions["open"] <= observed)).any()
    return None if overlaps else last


def _utc(value: pd.Timestamp) -> str:
    return value.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_dt(value: object) -> datetime | None:
    if value is None or pd.isna(value):
        return None
    stamp = pd.Timestamp(value)
    stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
    return stamp.to_pydatetime()


@lru_cache(maxsize=64)
def exchange_calendar_bounds(name: str) -> tuple[date | None, date | None] | None:
    """Return published ``(min_date, max_date)`` coverage for ``name``, or ``None`` if unknown."""

    try:
        cal = market_calendar(name, 2026, 2026, buffer_years=0)
    except (CalendarError, ValueError):
        return None
    bmin = type(cal).bound_min()
    bmax = type(cal).bound_max()
    return (
        pd.Timestamp(bmin).date() if bmin is not None else None,
        pd.Timestamp(bmax).date() if bmax is not None else None,
    )


@lru_cache(maxsize=256)
def exchange_session_windows(
    name: str,
    start: date,
    end: date,
    *,
    buffer_years: int = 1,
) -> tuple[ExchangeSessionWindow, ...]:
    """Return regular exchange sessions in UTC, marking scheduled early closes."""

    bounds = exchange_calendar_bounds(name)
    if bounds is None:
        return ()
    min_day, max_day = bounds
    query_start = max(start, min_day) if min_day is not None else start
    query_end = min(end, max_day) if max_day is not None else end
    if query_start > query_end:
        return ()
    effective_buffer = buffer_years
    if (min_day is not None and query_start.year - effective_buffer < min_day.year) or (
        max_day is not None and query_end.year + effective_buffer > max_day.year
    ):
        effective_buffer = 0
    try:
        cal = market_calendar(name, query_start.year, query_end.year, buffer_years=effective_buffer)
    except (CalendarError, ValueError):
        try:
            cal = (
                _FrankfurtEquitiesCalendar(start=query_start, end=query_end)
                if name == "XFRA"
                else xcals.get_calendar(name, start=query_start, end=query_end)
            )
        except (CalendarError, ValueError):
            return ()
    schedule = cal.schedule.loc[pd.Timestamp(query_start) : pd.Timestamp(query_end)]
    early_dates = {pd.Timestamp(item).date() for item in cal.early_closes}
    windows: list[ExchangeSessionWindow] = []
    for label, row in schedule.iterrows():
        day = pd.Timestamp(label).date()
        opened = _utc_dt(row.get("open"))
        closed = _utc_dt(row.get("close"))
        if opened is None or closed is None:
            continue
        windows.append(
            ExchangeSessionWindow(
                calendar=name,
                session_date=day.isoformat(),
                open_at=opened,
                close_at=closed,
                break_start=_utc_dt(row.get("break_start")),
                break_end=_utc_dt(row.get("break_end")),
                early_close=day in early_dates,
            )
        )
    return tuple(windows)


class DefaultSessionCalendarProvider:
    """``SessionCalendarProvider`` backed by cached ``exchange_calendars`` schedules."""

    def sessions(
        self,
        calendar: str,
        start: date,
        end: date,
    ) -> tuple[ExchangeSessionWindow, ...]:
        return exchange_session_windows(calendar, start, end)

    def coverage_bounds(self, calendar: str) -> tuple[date | None, date | None] | None:
        return exchange_calendar_bounds(calendar)

    def timezone(self, calendar: str) -> str | None:
        try:
            cal = market_calendar(calendar, 2026, 2026, buffer_years=0)
        except (CalendarError, ValueError):
            return None
        return getattr(cal.tz, "key", None) or str(cal.tz)


def session_schedule(name: str | None, now: datetime) -> SessionSchedule | None:
    """Scheduled sessions from two weeks before `now` to ten days after it."""

    if not name:
        return None
    current = pd.Timestamp(now)
    current = current.tz_localize("UTC") if current.tzinfo is None else current.tz_convert("UTC")
    start = (current - SCHEDULE_BEFORE).tz_localize(None).normalize()
    end = (current + SCHEDULE_AFTER).tz_localize(None).normalize()
    try:
        schedule = market_calendar(name, start.year, end.year).schedule
    except CalendarError:
        return None
    following = schedule.loc[end + pd.Timedelta(days=1) :]
    return SessionSchedule(
        calendar=name,
        sessions=[
            ScheduledSession(
                date=label.date().isoformat(), open=_utc(row["open"]), close=_utc(row["close"])
            )
            for label, row in schedule.loc[start:end].iterrows()
        ],
        until=_utc(following["open"].iloc[0]) if not following.empty else None,
    )


def frame_venue(attrs, ticker=None, exchange=None):
    """Validate observed history identity and retain verified session evidence."""
    requested = ticker or attrs.get("ticker") or (attrs.get("provider_venue") or {}).get("symbol")
    venue = resolve_venue(
        requested,
        *row_claims(requested, attrs),
        *attrs.get("venue_claims", ()),
        provider_claim(exchange),
        aliases=attrs.get("venue_aliases", ()),
    )
    if not (
        exchange
        or attrs.get("exchange")
        or attrs.get("provider_venue")
        or any(
            claim.source not in {"symbol", "identity"} for claim in attrs.get("venue_claims", ())
        )
        or attrs.get("mic")
    ):
        # A requested symbol alone does not attest that the fetched frame is its session.
        return VenueResolution(venue.venues, venue.conflict)
    return venue


def completed_daily_bars(
    frame: pd.DataFrame, *, now: pd.Timestamp, ticker: str | None = None
) -> pd.DataFrame:
    """Keep daily indicators off a still-forming bar, including early-close sessions."""
    if frame.empty:
        return frame
    now = now.tz_localize("UTC") if now.tzinfo is None else now.tz_convert("UTC")
    local = now.tz_convert(frame.index.tz) if frame.index.tz else now
    today = pd.Timestamp(local.date())
    days = frame.index.tz_localize(None).normalize()
    complete = days < today
    name = frame_venue(frame.attrs, ticker).calendar
    if name:
        cal = market_calendar(name, today.year, today.year)
        if cal.is_session(today) and cal.session_close(today) <= now:
            complete |= days == today
    return frame.loc[complete].copy()


def completed_months(close: pd.Series, *, exchange: str | None, now: pd.Timestamp) -> pd.Series:
    """A completed return requires both true month-end closes, never just a resample label."""
    close = close.dropna()
    if close.empty:
        return pd.Series(dtype=float)
    timestamps = close.index.tz_localize(None).normalize()
    daily = pd.Series(close.to_numpy(), index=timestamps)
    monthly = daily.resample("ME").last()
    name = frame_venue(close.attrs, exchange=exchange).calendar
    if not name:
        # Legacy data with unknown exchange: final observed month stays pending.
        cutoff = min(
            pd.Timestamp(now).tz_localize(None).to_period("M"), timestamps[-1].to_period("M")
        )
        return monthly[monthly.index.to_period("M") < cutoff].pct_change(fill_method=None).dropna()
    cal = market_calendar(name, timestamps[0].year, max(timestamps[-1].year, now.year))
    now = now.tz_localize("UTC") if now.tzinfo is None else now.tz_convert("UTC")
    for end in monthly.index:
        sessions = cal.sessions_in_range(end.replace(day=1), end)
        if (
            sessions.empty
            or sessions[-1] not in daily.index
            or cal.session_close(sessions[-1]) > now
        ):
            monthly.loc[end] = float("nan")
    return monthly.pct_change(fill_method=None).dropna()
