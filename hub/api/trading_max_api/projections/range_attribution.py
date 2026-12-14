"""Combine published daily holding moves with the pinned five-day chain."""

from collections.abc import Callable
from datetime import date

from trading_max.analytics.day_attribution import (
    AccountDayAttribution,
    WindowAttribution,
    sum_contributions,
)
from trading_max.portfolio_math import Range, history_window

from .day_change import within_trading_days


def range_attribution(
    window: dict,
    period: Range,
    codes: set[str],
    history: Callable[[date | None, date], dict[date, dict | None]],
) -> tuple[dict, list[str]]:
    live = WindowAttribution.model_validate(within_trading_days(window))
    first = history_window(period, live.day.isoformat()).get("startDay")
    start = date.fromisoformat(first) if first else None
    if start and start > live.start_day:
        raise ValueError("The live window starts before the requested range")
    days = history(start, live.start_day)
    missing = []
    segments = []
    for day, payload in days.items():
        accounts = within_trading_days(payload or {}).get("accounts") or {}
        if not payload or payload.get("day") != day.isoformat() or not codes.issubset(accounts):
            missing.append(day.isoformat())
            continue
        segments.append(
            {code: AccountDayAttribution.model_validate(accounts[code]) for code in codes}
        )
    result = {}
    for code in codes.intersection(live.accounts):
        entries = [*(segment[code] for segment in segments), live.accounts[code]]
        excluded = {key for entry in entries for key in entry.unreconciled_instruments}
        result[code] = AccountDayAttribution(
            since=entries[0].since,
            as_of=entries[-1].as_of,
            contributions=sum_contributions(
                (row for entry in entries for row in entry.contributions), excluded
            ),
            unreconciled_instruments=sorted(excluded),
        )
    return WindowAttribution(
        start_day=start or next(iter(days), live.start_day), day=live.day, accounts=result
    ).model_dump(mode="json", by_alias=False), missing
