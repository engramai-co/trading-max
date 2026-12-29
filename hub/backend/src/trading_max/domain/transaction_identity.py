"""Reconcile overlapping broker exports without losing within-file multiplicity."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from trading_max.domain.broker_balance import parse_broker_decimal
from trading_max.domain.transaction_actions import trade_side


class TransactionConflict(ValueError):
    pass


@dataclass(slots=True)
class Occurrence[T]:
    identifier: str
    key: tuple[object, ...]
    evidence: dict[str, object]
    rows: list[T]
    basis: frozenset[str] = frozenset()
    id_fields: tuple[str, ...] | None = None
    sources: set[int] = field(default_factory=set)

    def compatible(self, other: Occurrence[T]) -> bool:
        shared = self.evidence.keys() & other.evidence.keys()
        if self.identifier and other.identifier and self.id_fields is not None:
            shared.intersection_update(self.id_fields)
        return self.key == other.key and all(self.evidence[k] == other.evidence[k] for k in shared)

    def can_overlap(self, other: Occurrence[T]) -> bool:
        return (
            not (self.identifier and other.identifier)
            and self.sources.isdisjoint(other.sources)
            and self.compatible(other)
        )

    def include(self, other: Occurrence[T]) -> None:
        self.evidence.update(other.evidence)
        self.basis |= other.basis
        self.sources.update(other.sources)
        self.rows.extend(other.rows)


def reconcile_occurrences[T](
    exports: Iterable[Iterable[Occurrence[T]]],
) -> list[Occurrence[T]]:
    identified = {}
    buckets = defaultdict(list)
    pending = defaultdict(list)
    result = []
    for source, export in enumerate(exports):
        for row in export:
            row.sources.add(source)
            if not row.identifier:
                pending[row.key].append(row)
                continue
            existing = identified.get(row.identifier)
            if existing is None:
                identified[row.identifier] = row
                buckets[row.key].append(row)
                result.append(row)
            elif existing.compatible(row):
                existing.include(row)
            else:
                raise TransactionConflict("conflicting rows for transaction ID")

    for key, rows in pending.items():
        bucket = buckets[key]
        peers = bucket + rows if len(bucket) + len(rows) > 2 else ()
        for row in peers:
            common = {}
            for peer in peers:
                if row.can_overlap(peer):
                    for name, value in peer.evidence.items():
                        if common.setdefault(name, value) != value:
                            raise TransactionConflict(
                                "ambiguous transaction across exports: conflicting candidates"
                            )
        for row in sorted(rows, key=lambda item: -len(item.evidence)):
            matches = [item for item in bucket if item.can_overlap(row)]
            if not matches:
                result.append(row)
                bucket.append(row)
                continue
            if row.basis:
                matches = [item for item in matches if not row.basis.isdisjoint(item.basis)]
                if not matches:
                    raise TransactionConflict("ambiguous transaction: no comparable amounts")
            first = matches[0]
            if any(
                item.identifier != first.identifier or item.evidence != first.evidence
                for item in matches[1:]
            ):
                raise TransactionConflict(
                    "ambiguous transaction across exports: multiple candidates"
                )
            first.include(row)
    return result


CASH_ONLY_ACTIONS = frozenset(
    {
        "deposit",
        "withdrawal",
        "interest on cash",
        "lending interest",
        "card debit",
        "spending cashback",
        "currency conversion",
    }
)

_LABELS = {"Name", "Merchant name", "Merchant category"}
_NUMBERS = {"No. of shares", "Price / share", "Exchange rate", "Total", "Result"}


def decimal_evidence(value: object) -> object:
    try:
        return parse_broker_decimal(value)
    except ValueError:
        return value


class _Fill(Occurrence[Mapping[str, object]]):
    def can_overlap(self, other: Occurrence[Mapping[str, object]]) -> bool:
        if not super().can_overlap(other):
            return False
        identified, candidate = (self, other) if self.identifier else (other, self)
        name = candidate.evidence.get("Name")
        if not identified.identifier or not name:
            return True
        names = {row["Name"] for row in identified.rows if row.get("Name")}
        if names and name not in names:
            raise TransactionConflict("ambiguous transaction: conflicting fill names")
        return True


def _export_occurrence(row: Mapping[str, object]) -> Occurrence[Mapping[str, object]]:
    identifier = str(row["ID"]) if row.get("ID") is not None else ""
    values = {}
    for column, value in row.items():
        if column == "ID" or value in ("", None) or (identifier and column in _LABELS):
            continue
        if column in _NUMBERS or column.lower().endswith((" fee", " tax", " duty", " charge")):
            value = decimal_evidence(value)
        values[column] = value
    key = tuple(values.get(col) for col in ("Action", "Time (UTC)", "Total", "Currency (Total)"))
    if trade_side(row.get("Action")):
        name = values.pop("Name", None)
        return _Fill(
            identifier, (*key, frozenset(values.items())), {"Name": name} if name else {}, [row]
        )
    if str(row.get("Action") or "").strip().lower() not in CASH_ONLY_ACTIONS:
        key += (frozenset(values.items()),)
    else:
        key += (values.get("Notes"),)
    return Occurrence(identifier, key, values, [row])


def reconcile_export_rows(
    exports: Iterable[Iterable[Mapping[str, object]]],
) -> list[dict[str, object]]:
    groups = reconcile_occurrences(map(_export_occurrence, export) for export in exports)
    return [
        {key: value for row in group.rows for key, value in row.items() if value not in ("", None)}
        for group in groups
    ]
