"""Cumulative GBP profit of every security in the daily ledger replay.

Profit to a day is the holding's value on that day plus all cash its trades and
dividends moved until then. The change over any period is the difference between
two days, so overnight moves, trades within a day and closed positions all count.
"""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd
from pydantic import Field

from trading_max.domain import DomainModel
from trading_max.domain.broker_balance import parse_broker_decimal

if TYPE_CHECKING:
    from trading_max.analytics.historical_nav import LedgerEvent


class SecurityPnl(DomainModel):
    """One security from its first day; the last figure holds for later days."""

    isin: str = ""
    ticker: str
    name: str
    instrument: str | None = None
    first: int
    pnl_gbp: list[float]
    quantity: Decimal = Decimal(0)
    value_gbp: Decimal = Decimal(0)

    @property
    def key(self) -> str:
        return self.isin or self.instrument or self.ticker

    def at(self, index: int) -> float:
        if index < self.first:
            return 0.0
        return self.pnl_gbp[min(index - self.first, len(self.pnl_gbp) - 1)]


class AccountSecurityPnl(DomainModel):
    """Without days, the replay could not price or source every holding."""

    schema_version: int = 1
    as_of: datetime
    days: list[date] = Field(default_factory=list)
    cash_income_gbp: list[float] = Field(default_factory=list)
    securities: list[SecurityPnl] = Field(default_factory=list)


def security_pnl_key(code: str) -> str:
    return f"account/nav/securities_{code.lower()}.json"


def mark_security_pnl(
    ledger: AccountSecurityPnl, positions: Sequence[Mapping[str, Any]], as_of: datetime
) -> AccountSecurityPnl | None:
    held = {p.get("isin") or p.get("broker_ticker") or p.get("ticker"): p for p in positions}
    if not ledger.days or as_of < ledger.as_of or len(held) != len(positions):
        return None
    days = ledger.days.copy()
    income = ledger.cash_income_gbp.copy()
    if days[-1] != as_of.date():
        days.append(as_of.date())
        income.append(income[-1])
    securities = []
    for security in ledger.securities:
        if not security.quantity:
            securities.append(security)
            continue
        position = held.pop(security.key, {})
        try:
            quantity = parse_broker_decimal(position.get("quantity"))
            value = round(parse_broker_decimal(position.get("current_value_gbp")), 4)
        except ValueError:
            return None
        if quantity != security.quantity:
            return None
        total = float(Decimal(str(security.pnl_gbp[-1])) + value - security.value_gbp)
        offset = len(days) - 1 - security.first
        pnl = security.pnl_gbp[:offset]
        if not pnl or pnl[-1] != total:
            if len(pnl) < offset:
                pnl.extend([pnl[-1]] * (offset - len(pnl)))
            pnl.append(total)
        securities.append(security.model_copy(update={"pnl_gbp": pnl, "value_gbp": value}))
    if held:
        return None
    return AccountSecurityPnl(as_of=as_of, days=days, cash_income_gbp=income, securities=securities)


def security_pnl(
    *,
    values: pd.DataFrame,
    events: Sequence["LedgerEvent"],
    event_indices: Sequence[int],
    cash_fx: pd.DataFrame,
    positions: Mapping[str, Mapping[str, Any]],
    labels: Mapping[str, tuple[str, str]],
    as_of: datetime,
) -> AccountSecurityPnl:
    """Accumulate each security's value and cash on the replay's valuation days."""

    days = values.index
    cash: defaultdict[str | None, np.ndarray] = defaultdict(lambda: np.zeros(len(days)))
    for event, index in zip(events, event_indices, strict=True):
        if event.external or event.unmapped or not event.cash:
            continue
        rate = event.settlement[0] if event.settlement else cash_fx.at[days[index], event.currency]
        known = isinstance(event.identity, str) and event.identity in values
        cash[event.identity if known else None][index] += event.cash / rate
    income = np.round(np.cumsum(cash[None]), 4)
    if not np.isfinite(income).all():
        return AccountSecurityPnl(as_of=as_of)
    securities = []
    for identity in values.columns:
        position = positions.get(identity, {})
        value = values[identity].to_numpy(dtype=float, copy=True)
        broker_value = position.get("current_value_gbp")
        if broker_value is not None:
            value[-1] = float(broker_value)
        total = np.round(value + np.cumsum(cash[identity]), 4)
        if not np.isfinite(total).all():
            return AccountSecurityPnl(as_of=as_of)
        active = np.flatnonzero((value != 0) | (cash[identity] != 0))
        if not active.size:
            continue
        first = int(active[0])
        changed = np.flatnonzero(np.diff(total[first:]))
        last = first + (int(changed[-1]) + 1 if changed.size else 0)
        ticker, name = labels[identity]
        securities.append(
            SecurityPnl(
                isin=identity.removeprefix("isin:") if identity.startswith("isin:") else "",
                ticker=str(position.get("ticker") or ticker),
                name=str(position.get("name") or name),
                instrument=position.get("broker_ticker") or None,
                first=first,
                pnl_gbp=total[first : last + 1].tolist(),
                quantity=Decimal(str(position.get("quantity") or 0)),
                value_gbp=Decimal(str(round(float(value[-1]), 4))),
            )
        )
    return AccountSecurityPnl(
        as_of=as_of,
        days=[day.date() for day in days],
        cash_income_gbp=income.tolist(),
        securities=securities,
    )
