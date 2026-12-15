"""Combine published daily holding moves with the pinned five-day chain."""

from collections.abc import Callable
from datetime import date

from trading_max.analytics.day_attribution import (
    AccountDayAttribution,
    WindowAttribution,
    sum_contributions,
)
from trading_max.portfolio_math import Range, history_window

from ..dashboard_models import NavPoint
from ..history_projection import portfolio_day
from .day_change import within_trading_days


class IncompleteWindowError(ValueError):
    pass


def first_valuation(scope: str, daily: list[NavPoint], intraday: list[NavPoint]) -> date | None:
    return min(
        (
            portfolio_day(point.date)
            for series in (daily, intraday)
            for point in series
            if getattr(point, scope) is not None
        ),
        default=None,
    )


def range_attribution(
    window: dict,
    period: Range,
    codes: set[str],
    history: Callable[[date, date], dict[date, dict | None]],
    nav_start: date | None,
) -> tuple[dict, list[str]]:
    live = WindowAttribution.model_validate(within_trading_days(window))
    first = history_window(period, live.day.isoformat()).get("startDay")
    start = date.fromisoformat(first) if first else nav_start
    if start is None or start > live.start_day:
        raise IncompleteWindowError("The live window starts before the requested range")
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
        rows = [row for entry in entries for row in entry.contributions]
        for ticker in {row.ticker for row in rows if not row.instrument}:
            matches = [row for row in rows if row.ticker == ticker]
            instruments = {row.instrument for row in matches if row.instrument}
            if len(instruments) > 1:
                excluded.update(instruments | {ticker})
            elif instruments:
                for row in matches:
                    row.instrument = next(iter(instruments))
        result[code] = AccountDayAttribution(
            since=entries[0].since,
            as_of=entries[-1].as_of,
            contributions=sum_contributions(rows, excluded),
            unreconciled_instruments=sorted(excluded),
        )
    return WindowAttribution(start_day=start, day=live.day, accounts=result).model_dump(
        mode="json", by_alias=False
    ), missing
