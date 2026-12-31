"""Itemised offline checks of two monthly statements against a replayed journal."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Context, Decimal, Inexact, localcontext

from trading_max.analytics.shadow_ledger import Account, Snapshot, Source, Statement, replay


@dataclass(frozen=True)
class Balance:
    quantity: Decimal
    value_gbp: Decimal
    broker_mark_gbp: Decimal | None = None


@dataclass(frozen=True)
class MonthlyClose:
    account: Account
    cutoff: datetime
    source: str
    cash: Mapping[str, Balance]
    shares: Mapping[str, Balance]
    total_gbp: Decimal


@dataclass(frozen=True)
class Marks:
    source: str
    gbp_per_unit: Mapping[str, Decimal]


@dataclass(frozen=True)
class Check:
    kind: str
    unit: str
    expected: Decimal
    actual: Decimal
    delta: Decimal
    status: str
    evidence: str | Source | None


@dataclass(frozen=True)
class Comparison:
    close: MonthlyClose
    marks: Marks
    rows: tuple[Check, ...]


def _decimal(value: object) -> bool:
    return isinstance(value, Decimal) and value.is_finite()


def _check(
    kind: str, unit: str, expected: Decimal, actual: Decimal, evidence: str | Source | None = None
) -> Check:
    if not _decimal(expected):
        raise ValueError("invalid statement amount")
    if isinstance(evidence, Source):
        status = "unsourced"
    elif actual == expected:
        status = "matched"
    else:
        status = "explained" if evidence else "mismatch"
    return Check(kind, unit, expected, actual, actual - expected, status, evidence)


def _compare(snapshot: Snapshot, close: MonthlyClose, marks: Marks) -> Comparison:
    if not close.cash:
        raise ValueError("missing statement evidence")
    rows = []
    actual_total = Decimal(0)
    reported_total = Decimal(0)
    for kind, balances, amounts in (
        ("cash", close.cash, snapshot.cash),
        ("shares", close.shares, snapshot.shares),
    ):
        for unit in sorted(balances.keys() | amounts.keys()):
            line = balances.get(unit, Balance(Decimal(0), Decimal(0)))
            amount = amounts.get(unit, Decimal(0))
            native = _check(kind, unit, line.quantity, amount, snapshot.unsourced.get(unit))
            rows.append(native)
            rate = Decimal(1) if unit == "GBP" else marks.gbp_per_unit.get(unit)
            if amount and (not _decimal(rate) or rate <= 0):
                raise ValueError(f"missing or invalid mark for {unit}")
            value = amount * rate if amount else Decimal(0)
            broker = line.broker_mark_gbp
            evidence = None
            if broker is not None:
                if not _decimal(broker) or broker <= 0 or (unit == "GBP" and broker != 1):
                    raise ValueError("invalid statement mark")
                if (
                    native.status == "matched"
                    and value != line.value_gbp
                    and amount * broker == line.value_gbp
                ):
                    evidence = f"{amount} × ({rate} [{marks.source}] − {broker} [{close.source}])"
            rows.append(_check("value_gbp", unit, line.value_gbp, value, evidence))
            actual_total += value
            reported_total += line.value_gbp
    if reported_total != close.total_gbp:
        rows.append(_check("statement_sum_gbp", "GBP", close.total_gbp, reported_total))
    explanation = None
    if actual_total != reported_total and all(r.status in {"matched", "explained"} for r in rows):
        explanation = "Sum of evidenced mark differences"
    rows.append(_check("total_gbp", "GBP", close.total_gbp, actual_total, explanation))
    return Comparison(close, marks, tuple(rows))


def _utc_cutoff(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("statement and mark cutoffs require a UTC offset")
    return value.astimezone(UTC)


def compare_months(
    statements: Iterable[Statement],
    closes: Iterable[MonthlyClose],
    marks: Mapping[datetime, Marks],
) -> tuple[Comparison, ...]:
    originals = tuple(statements)
    by_cutoff = {}
    sources = set()
    for close in closes:
        accounts = by_cutoff.setdefault(_utc_cutoff(close.cutoff), {})
        if close.account in accounts:
            raise ValueError("duplicate statement")
        source = close.source.strip()
        if not source or source in sources:
            raise ValueError("distinct statement sources required")
        sources.add(source)
        accounts[close.account] = close
    cutoffs = sorted(by_cutoff)
    if len(cutoffs) != 2:
        raise ValueError("expected two shared statement cutoffs")
    profiles = {statement.account for statement in originals}
    if any(accounts.keys() != profiles for accounts in by_cutoff.values()):
        raise ValueError("statement coverage differs from journal accounts")
    for account in profiles:
        first, second = (by_cutoff[cutoff][account].cutoff for cutoff in cutoffs)
        if (second.year - first.year) * 12 + second.month - first.month != 1:
            raise ValueError("expected adjacent statement months for each account")
    prices = {_utc_cutoff(instant): sheet for instant, sheet in marks.items()}
    if len(prices) != len(marks):
        raise ValueError("duplicate marks for statement cutoff")
    reports = []
    with localcontext(Context(prec=100)) as context:
        context.traps[Inexact] = True
        for cutoff in cutoffs:
            if cutoff not in prices:
                raise ValueError("missing marks for statement cutoff")
            source = prices[cutoff].source.strip()
            if not source or source in sources:
                raise ValueError("independent mark source required")
            snapshots = replay(originals, as_of=cutoff).snapshots
            for account, snapshot in snapshots.items():
                reports.append(_compare(snapshot, by_cutoff[cutoff][account], prices[cutoff]))
    return tuple(reports)
