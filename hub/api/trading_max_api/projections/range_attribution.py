"""Attribute a period longer than five days from the full ledger replay."""

from bisect import bisect_left, bisect_right
from collections.abc import Callable
from datetime import date
from decimal import Decimal, InvalidOperation

from trading_max.analytics.day_attribution import (
    CENT,
    AccountDayAttribution,
    PositionContribution,
    WindowAttribution,
)
from trading_max.analytics.security_pnl import AccountSecurityPnl, security_pnl_key
from trading_max.portfolio_math import Range, history_window

from ..dashboard_models import NavPoint
from ..history_projection import portfolio_day
from .day_change import within_trading_days

PROFILES = {"A": "invest", "B": "isa"}
INTRADAY_PERIODS = frozenset({"1M", "3M"})


def chart_opening(
    scope: str, period: Range, end: date, daily: list[NavPoint], intraday: list[NavPoint]
) -> tuple[str, date, bool] | None:
    """The chart's first value, its day, and whether it was observed within that day."""

    first = history_window(period, end.isoformat()).get("startDay")
    start = date.fromisoformat(first) if first else date.min
    observed = (
        (portfolio_day(point.date), point.date)
        for point in intraday
        if getattr(point, scope) is not None
    )
    earliest = next(observed, None)
    if period not in INTRADAY_PERIODS:
        for point in daily:
            day = portfolio_day(point.date)
            if earliest is not None and day >= earliest[0]:
                break
            if day >= start and getattr(point, scope) is not None:
                return f"{day}T00:00:00Z", day, False
    while earliest is not None and earliest[0] < start:
        earliest = next(observed, None)
    return (earliest[1], earliest[0], True) if earliest is not None else None


def _number(value: object) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def account_attribution(
    ledger: AccountSecurityPnl, account: dict, since: str, day: date, within_day: bool
) -> AccountDayAttribution:
    if not ledger.days or ledger.days[-1] < day:
        raise FileNotFoundError(f"the ledger replay does not reach {day}")
    index = (bisect_left if within_day else bisect_right)(ledger.days, day) - 1
    held = {}
    for position in account.get("positions") or []:
        instrument = str(position.get("broker_ticker") or position.get("ticker") or "")
        held[str(position.get("isin") or instrument)] = (
            instrument,
            _number(position.get("quantity")),
            _number(position.get("current_value_gbp")),
        )
    unreconciled = set()
    rows = []
    for security in ledger.securities:
        change = Decimal(str(security.pnl_gbp[-1])) - Decimal(str(security.at(index)))
        instrument, quantity, value = held.pop(
            security.key, (security.instrument or security.ticker, Decimal(0), None)
        )
        if quantity != security.quantity:
            unreconciled.add(instrument)
        elif security.quantity and value is not None:
            change += value - security.value_gbp
        change = change.quantize(CENT)
        if change:
            rows.append(
                PositionContribution(
                    isin=security.isin or None,
                    ticker=security.ticker,
                    name=security.name,
                    instrument=security.instrument,
                    contribution_gbp=change,
                )
            )
    income = Decimal(str(ledger.cash_income_gbp[-1]))
    if index >= 0:
        income -= Decimal(str(ledger.cash_income_gbp[index]))
    return AccountDayAttribution(
        since=since,
        as_of=account["fetched_at"],
        contributions=sorted(rows, key=lambda row: (-abs(row.contribution_gbp), row.ticker)),
        cash_income_gbp=income.quantize(CENT),
        unreconciled_instruments=sorted(unreconciled | {row[0] for row in held.values()}),
    )


def range_attribution(
    window: dict,
    period: Range,
    scope: str,
    codes: set[str],
    read_json: Callable[[str], dict],
    history: tuple[list[NavPoint], list[NavPoint]],
) -> dict | None:
    """Profit of every security since the chart's first value, up to the live window's end.

    The ledger replay covers trades and dividends to its own observation. From
    there to the live one, holdings with the same share count follow the
    broker's price. A holding traded since waits for its ledger rows.
    """

    live = WindowAttribution.model_validate(within_trading_days(window))
    opening = chart_opening(scope, period, live.day, *history)
    if opening is None:
        return None
    since, day, within_day = opening
    accounts = {}
    for code in codes.intersection(live.accounts):
        ledger = AccountSecurityPnl.model_validate(read_json(security_pnl_key(code)))
        account = _observed_account(read_json, PROFILES[code], live.accounts[code])
        accounts[code] = account_attribution(ledger, account, since, day, within_day)
    return WindowAttribution(start_day=day, day=live.day, accounts=accounts).model_dump(
        mode="json", by_alias=False
    )


def _observed_account(
    read_json: Callable[[str], dict], profile: str, live: AccountDayAttribution
) -> dict:
    """The broker observation the live window ends on."""

    for key in (f"account/intraday/{profile}.json", f"account/{profile}.json"):
        try:
            account = read_json(key)
        except FileNotFoundError:
            continue
        observed = AccountDayAttribution(since=live.since, as_of=account["fetched_at"])
        if observed.as_of == live.as_of:
            return account
    raise FileNotFoundError(f"no {profile} observation at {live.as_of.isoformat()}")
