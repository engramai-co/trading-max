"""Offline, statement-anchored Invest and ISA journal."""

import csv
import hashlib
import io
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Context, Decimal, Inexact, localcontext
from itertools import groupby
from pathlib import Path
from typing import Literal

from trading_max.domain.transaction_identity import Occurrence, reconcile_occurrences
from trading_max.infrastructure.durable_files import atomic_json

type Account = Literal["invest", "isa"]


@dataclass(frozen=True)
class Statement:
    account: Account
    content: bytes

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.content).hexdigest()


@dataclass(frozen=True)
class Source:
    digest: str
    record: int


@dataclass(frozen=True)
class Posting:
    book: str
    unit: str
    amount: Decimal


@dataclass(frozen=True)
class Event:
    account: Account
    reference: str
    revision: int
    occurred_at: datetime
    action: str
    cash: tuple[tuple[str, Decimal], ...]
    security: str
    shares: Decimal
    charges: tuple[Posting, ...]


@dataclass(frozen=True)
class Entry:
    event: Event
    sources: tuple[Source, ...]
    postings: tuple[Posting, ...]

    def __post_init__(self):
        balances = defaultdict(Decimal)
        for posting in self.postings:
            balances[posting.unit] += posting.amount
        if not balances or any(balances.values()):
            raise ValueError("unbalanced entry")


@dataclass(frozen=True)
class Snapshot:
    as_of: datetime
    cash: dict[str, Decimal]
    shares: dict[str, Decimal]
    unsourced: dict[str, Source]


@dataclass(frozen=True)
class Ledger:
    originals: tuple[Statement, ...]
    entries: tuple[Entry, ...]
    snapshots: dict[Account, Snapshot]


_OPENING = {"opening cash", "opening shares"}
_SPLIT = {"stock split open", "stock split close"}
_COUNTERPARTIES = {
    "opening cash": "opening",
    "deposit": "capital",
    "withdrawal": "capital",
    "card debit": "capital",
    "spending cashback": "capital",
    "transfer": "transfer",
    "currency conversion": "fx",
    "interest on cash": "interest",
    "lending interest": "interest",
    "dividend": "dividend",
    "dividend (dividend)": "dividend",
    "dividend adjustment": "dividend",
    "adr fee": "fee",
}


def _amount(text: str) -> Decimal:
    if not re.fullmatch(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:[.][0-9]+)?", text):
        raise ValueError("invalid decimal amount")
    return Decimal(text.replace(",", ""))


def _currency(text: str) -> str:
    if not re.fullmatch("[A-Z]{3}", text):
        raise ValueError("invalid currency")
    return text


def _event(account: Account, row: dict[str, str]) -> Event:
    reference = row.get("ID", "")
    revision = int(row.get("Revision") or 0)
    if revision < 0 or (revision and not reference):
        raise ValueError("invalid revision")
    if ":" not in row["Time (UTC)"]:
        raise ValueError("missing statement time")
    stamp = datetime.fromisoformat(row["Time (UTC)"])
    occurred_at = stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC)
    action = row["Action"].lower()
    trade = re.fullmatch(r"(?:(?:market|limit|stop|stop limit) )?(buy|sell)", action)
    if not trade and action not in _OPENING | _SPLIT and action not in _COUNTERPARTIES:
        raise ValueError("unsupported statement action")

    total = _amount(row["Total"])
    if (action in {"deposit", "spending cashback"} and total < 0) or (
        action in {"withdrawal", "card debit"} and total > 0
    ):
        raise ValueError("unexpected cash sign")
    isin = row.get("ISIN", "").upper()
    ticker = row.get("Ticker", "").upper()
    security = f"isin:{isin}" if isin else f"ticker:{ticker}" if ticker else ""
    shares = Decimal(0)
    if trade or action in _SPLIT or action == "opening shares":
        if not security:
            raise ValueError("missing security")
        shares = _amount(row.get("No. of shares", ""))
        if shares <= 0:
            raise ValueError("invalid share amount")
        if action.endswith("sell") or action == "stock split close":
            shares = -shares
    charges = []
    for key, text in sorted(row.items()):
        if text and key.lower().endswith((" fee", " tax", " duty", " charge")):
            charge = _amount(text)
            if charge:
                book = "withholding" if key == "Withholding tax" else "fee"
                charges.append(
                    Posting(book, _currency(row.get(f"Currency ({key})", "")), abs(charge))
                )
    cash = []
    if action in _SPLIT or action == "opening shares":
        if total or charges:
            raise ValueError("unexpected cash on share movement")
    else:
        unit = _currency(row.get("Currency (Total)", ""))
        if (trade and total < 0) or (action in _OPENING and (charges or total < 0)):
            raise ValueError("invalid settlement amount")
        cash.append((unit, -total if action.endswith("buy") else total))
        if action == "currency conversion":
            if not row.get("Converted total"):
                raise ValueError("missing conversion leg")
            other = _currency(row.get("Currency (Converted total)", ""))
            converted = _amount(row["Converted total"])
            if other == unit or total >= 0 or converted <= 0:
                raise ValueError("invalid conversion legs")
            cash.append((other, converted))
    return Event(
        account,
        reference,
        revision,
        occurred_at,
        action,
        tuple(cash),
        security,
        shares,
        tuple(charges),
    )


def _rows(statement: Statement) -> Iterator[Occurrence[tuple[Event, Source]]]:
    reader = csv.DictReader(io.StringIO(statement.content.decode("utf-8-sig")), strict=True)
    columns = reader.fieldnames or []
    if not {"Action", "Time (UTC)", "Total"} <= set(columns) or len(set(columns)) != len(columns):
        raise ValueError("invalid statement header")
    digest = statement.digest
    for record, raw in enumerate(reader, 1):
        if None in raw or None in raw.values():
            raise ValueError("invalid statement record")
        row = {key: value.strip() for key, value in raw.items()}
        event = _event(statement.account, row)
        identity = f"{event.account}:{event.revision}:{event.reference}" if event.reference else ""
        key = (replace(event, reference="", revision=0), row.get("Notes", ""))
        yield Occurrence(identity, key, {}, [(event, Source(digest, record))])


def _post(event: Event) -> tuple[Posting, ...]:
    postings = [Posting("cash", unit, amount) for unit, amount in event.cash]
    postings.extend(event.charges)
    due = defaultdict(Decimal)
    for posting in postings:
        due[posting.unit] -= posting.amount
    counterparty = _COUNTERPARTIES.get(event.action, "settlement")
    postings.extend(Posting(counterparty, unit, amount) for unit, amount in due.items())
    if event.shares:
        book = (
            "split"
            if event.action in _SPLIT
            else "opening"
            if event.action in _OPENING
            else "trade"
        )
        postings.extend(
            (
                Posting("shares", event.security, event.shares),
                Posting(book, event.security, -event.shares),
            )
        )
    return tuple(postings)


def _entries(originals: tuple[Statement, ...]) -> Iterator[Entry]:
    groups = reconcile_occurrences(_rows(statement) for statement in originals)
    latest = defaultdict(int)
    for group in groups:
        event, _ = group.rows[0]
        key = event.account, event.reference
        latest[key] = max(latest[key], event.revision)
    for group in groups:
        event, _ = group.rows[0]
        if event.revision == latest[event.account, event.reference]:
            yield Entry(event, tuple(source for _, source in group.rows), _post(event))


def _snapshot(entries: list[Entry], as_of: datetime | None) -> Snapshot:
    cash = defaultdict(Decimal)
    shares = defaultdict(Decimal)
    unsourced = {}
    for _, simultaneous in groupby(entries, lambda e: e.event.occurred_at):
        debits = {}
        for entry in simultaneous:
            for posting in entry.postings:
                unit = posting.unit
                if posting.book not in {"cash", "shares"}:
                    continue
                units = cash if posting.book == "cash" else shares
                if entry.event.action in _OPENING and unit in units:
                    raise ValueError("duplicate opening balance")
                units[unit] += posting.amount
                if units[unit] < 0:
                    deficits = debits if posting.book == "cash" else unsourced
                    deficits.setdefault(unit, entry.sources[0])
        for unit, source in debits.items():
            if cash[unit] < 0:
                unsourced.setdefault(unit, source)
    if not any(e.event.action == "opening cash" for e in entries):
        raise ValueError("missing opening cash evidence")
    return Snapshot(as_of or entries[-1].event.occurred_at, dict(cash), dict(shares), unsourced)


def _order(entry: Entry):
    event = entry.event
    return (event.occurred_at, event.account, event.action == "stock split open", event.reference)


def replay(statements: Iterable[Statement], *, as_of: datetime | None = None) -> Ledger:
    if as_of is not None:
        if as_of.tzinfo is None:
            raise ValueError("as_of requires a UTC offset")
        as_of = as_of.astimezone(UTC)
    originals = tuple(sorted(set(statements), key=lambda s: (s.account, s.digest)))
    accounts = sorted({s.account for s in originals})
    if not accounts or not set(accounts) <= {"invest", "isa"}:
        raise ValueError("expected Invest or ISA statements")
    with localcontext(Context(prec=100)) as context:
        context.traps[Inexact] = True
        entries = sorted(_entries(originals), key=_order)
        active = []
        snapshots = {}
        for account in accounts:
            history = [e for e in entries if e.event.account == account]
            anchors = {e.event.occurred_at for e in history if e.event.action in _OPENING}
            if len(anchors) != 1:
                raise ValueError("expected one opening statement time")
            anchor = anchors.pop()
            selected = [
                e
                for e in history
                if (e.event.action in _OPENING or e.event.occurred_at > anchor)
                and (as_of is None or e.event.occurred_at <= as_of)
            ]
            active.extend(selected)
            snapshots[account] = _snapshot(selected, as_of)
    return Ledger(originals, tuple(sorted(active, key=_order)), snapshots)


def import_batch(directory: Path, statements: Iterable[Statement]) -> Ledger:
    path = directory / "shadow-ledger-v1.json"
    previous = ()
    if path.exists():
        previous = tuple(
            Statement(item["account"], item["csv"].encode())
            for item in json.loads(path.read_bytes())["statements"]
        )
    ledger = replay((*previous, *statements))
    if previous != ledger.originals:
        atomic_json(
            path,
            {
                "statements": [
                    {"account": s.account, "csv": s.content.decode()} for s in ledger.originals
                ]
            },
        )
    return ledger
