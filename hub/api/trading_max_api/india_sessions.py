"""Official Indian cash-equity schedules."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .sector_models import SectorSessionWindow

INDIAN_EXCHANGES = {"XNSE", "XBOM"}
INDIA_START = date(2026, 1, 1)
INDIA_END = date(2027, 12, 31)
INDIA_ZONE = ZoneInfo("Asia/Kolkata")

_HOLIDAYS = {
    date.fromisoformat(f"2026-{day}")
    for day in (
        "01-15",
        "01-26",
        "03-03",
        "03-26",
        "03-31",
        "04-03",
        "04-14",
        "05-01",
        "05-28",
        "06-26",
        "09-14",
        "10-02",
        "10-20",
        "11-10",
        "11-24",
        "12-25",
    )
} | {
    date.fromisoformat(f"2027-{day}")
    for day in ("01-26", "03-10", "03-22", "03-26", "04-14", "04-15", "04-19", "05-17", "06-16")
}
_REGULAR = (time(9, 15), time(15, 30))
_SPECIAL = {
    date(2026, 2, 1): _REGULAR,
    date(2026, 11, 8): (time(14, 20), time(15, 30)),
    date(2027, 10, 29): None,
}
_SCHEDULES = dict.fromkeys(INDIAN_EXCHANGES, (_HOLIDAYS, _SPECIAL))


def india_calendar_known(name: str, now: datetime) -> bool:
    day = now.astimezone(INDIA_ZONE).date()
    _, special = _SCHEDULES[name]
    return INDIA_START <= day <= INDIA_END and special.get(day, _REGULAR) is not None


def india_sessions(name: str, start: date, end: date) -> tuple[SectorSessionWindow, ...]:
    """Only emit verified days; never extend a calendar by guessing weekdays."""
    holidays, special = _SCHEDULES[name]
    day = max(start, INDIA_START)
    end = min(end, INDIA_END)
    windows = []
    while day <= end:
        regular = _REGULAR if day.weekday() < 5 and day not in holidays else None
        hours = special.get(day, regular)
        if hours is not None:
            opened, closed = (
                datetime.combine(day, hour, INDIA_ZONE).astimezone(UTC) for hour in hours
            )
            windows.append(SectorSessionWindow(date=day.isoformat(), open=opened, close=closed))
        day += timedelta(days=1)
    return tuple(windows)
