"""Deterministic Trading 212 CFD CSV parsing and realised analytics.

The module is deliberately side-effect free: callers provide in-memory CSV
content, and no broker export or canonical ledger is persisted here.  Trading
212 CFD exports do not contain daily marked-to-market equity, so every curve
and drawdown in this module is explicitly realised-only.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import statistics
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any, Literal

from trading_max.domain.transaction_identity import (
    Occurrence,
    TransactionConflict,
    decimal_evidence,
    reconcile_occurrences,
)

from .fx import FxQuote, FxResolver, normalized_currency, resolve_fx

PARSER_VERSION = "trading212-cfd-csv-v5"
CALCULATION_VERSION = "cfd-realised-analysis-v3"
GBP_QUANTUM = Decimal("0.00000001")

type CfdRecordType = Literal[
    "Transaction",
    "Closed position",
    "Overnight interest",
    "Dividend adjustment",
    "Order",
]

_RECORD_TYPES: dict[str, CfdRecordType] = {
    "transaction": "Transaction",
    "closed position": "Closed position",
    "overnight interest": "Overnight interest",
    "dividend adjustment": "Dividend adjustment",
    "order": "Order",
}
_TRANSACTION_TYPES = {
    "deposit": "Deposit",
    "withdrawal": "Withdrawal",
    "transfer": "Transfer",
    "adjustment": "Adjustment",
}

_HEADERS: dict[str, tuple[str, ...]] = {
    "record_type": ("Record Type",),
    "occurred_at": ("Date (UTC)", "Time (UTC)"),
    "account_currency": ("Account currency",),
    "instrument": ("Instrument",),
    "symbol": ("Symbol",),
    "instrument_currency": ("Instrument currency",),
    "direction": ("Direction",),
    "units": ("Units",),
    "position_id": ("Position ID",),
    "order_id": ("Order ID",),
    "order_type": ("Order type",),
    "intent": ("Intent",),
    "status": ("Status",),
    "created_at": ("Date created (UTC)",),
    "opened_at": ("Date opened (UTC)",),
    "closed_at": ("Date closed (UTC)",),
    "average_price": ("Average price (instrument currency)",),
    "close_price": ("Close price (instrument currency)",),
    "executed_price": ("Executed price (instrument currency)",),
    "exchange_rate": ("Exchange rate",),
    "result": ("Result (account currency)",),
    "fx_fee": ("FX fee (account currency)",),
    "result_after_fx": ("Result after FX fee (account currency)",),
    "embedded_overnight": ("Overnight interest (account currency)",),
    "embedded_dividend": ("Dividend adjustment (account currency)",),
    "total_result": ("Total result (account currency)",),
    "transaction_id": ("Transaction ID",),
    "transaction_type": ("Transaction type",),
    "amount": ("Amount (account currency)",),
    "dividend_gross": ("Amount gross (account currency)",),
    "withholding_tax": ("Withholding tax (account currency)",),
    "dividend_net": ("Amount net (account currency)",),
    "info": ("Info",),
}
_KNOWN_HEADERS = frozenset(header.casefold() for aliases in _HEADERS.values() for header in aliases)


class CfdCsvError(ValueError):
    """Base class for a rejected Trading 212 CFD CSV."""


class CfdSchemaError(CfdCsvError):
    """Raised when required columns or values are missing or malformed."""


class CfdDecimalFormatError(CfdSchemaError):
    def __init__(self, context: str, field: str) -> None:
        self.field = field
        super().__init__(
            f"{context} contains invalid decimal {field!r}: "
            "use a decimal point and commas only for thousands"
        )


class CfdRecordTypeError(CfdCsvError):
    """Raised when a record or transaction subtype is not understood."""


class CfdDuplicateConflictError(CfdCsvError):
    """Raised when one broker identity describes different economic events."""


def _json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, Decimal):
        return str(value)
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    return value


class _Serializable:
    """Small JSON-safe serialization contract shared by public dataclasses."""

    def to_dict(self) -> dict[str, Any]:
        return {field.name: _json_value(getattr(self, field.name)) for field in fields(self)}


@dataclass(frozen=True, slots=True)
class CfdEventProvenance(_Serializable):
    source_name: str
    row_number: int
    raw_columns: tuple[tuple[str, str], ...]
    unknown_columns: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class CfdEvent(_Serializable):
    event_id: str
    record_type: CfdRecordType
    occurred_at: datetime
    account_currency: str
    instrument: str | None = None
    symbol: str | None = None
    instrument_currency: str | None = None
    direction: str | None = None
    units: Decimal | None = None
    position_id: str | None = None
    order_id: str | None = None
    transaction_id: str | None = None
    transaction_type: str | None = None
    order_type: str | None = None
    order_intent: str | None = None
    order_status: str | None = None
    created_at: datetime | None = None
    opened_at: datetime | None = None
    closed_at: datetime | None = None
    average_price: Decimal | None = None
    close_price: Decimal | None = None
    executed_price: Decimal | None = None
    exchange_rate: Decimal | None = None
    amount: Decimal | None = None
    gross_result: Decimal | None = None
    fx_fee: Decimal | None = None
    result_after_fx_fee: Decimal | None = None
    embedded_overnight_interest: Decimal | None = None
    embedded_dividend_adjustment: Decimal | None = None
    broker_total_result: Decimal | None = None
    dividend_gross: Decimal | None = None
    withholding_tax: Decimal | None = None
    dividend_net: Decimal | None = None
    notional_account_currency: Decimal | None = None
    info: str | None = None
    provenance: tuple[CfdEventProvenance, ...] = ()


@dataclass(frozen=True, slots=True)
class CfdFileSummary(_Serializable):
    source_name: str
    file_sha256: str
    schema_columns: tuple[str, ...]
    raw_row_count: int
    event_count: int
    coverage_start: datetime | None
    coverage_end: datetime | None
    latest_event_at: datetime | None
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CfdParsedFile(_Serializable):
    source_name: str
    file_sha256: str
    parser_version: str
    schema_columns: tuple[str, ...]
    raw_row_count: int
    events: tuple[CfdEvent, ...]
    coverage_start: datetime | None
    coverage_end: datetime | None
    latest_event_at: datetime | None
    warnings: tuple[str, ...] = ()

    def summary(self) -> CfdFileSummary:
        return CfdFileSummary(
            source_name=self.source_name,
            file_sha256=self.file_sha256,
            schema_columns=self.schema_columns,
            raw_row_count=self.raw_row_count,
            event_count=len(self.events),
            coverage_start=self.coverage_start,
            coverage_end=self.coverage_end,
            latest_event_at=self.latest_event_at,
            warnings=self.warnings,
        )


@dataclass(frozen=True, slots=True)
class CfdLedger(_Serializable):
    parser_version: str
    source_files: tuple[CfdFileSummary, ...]
    raw_row_count: int
    events: tuple[CfdEvent, ...]
    duplicate_event_count: int
    coverage_start: datetime | None
    coverage_end: datetime | None
    latest_event_at: datetime | None
    account_currencies: tuple[str, ...]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CfdCashFlowSummary(_Serializable):
    deposits: Decimal | None
    withdrawals: Decimal | None
    internal_transfers: Decimal | None
    adjustments: Decimal | None
    account_cash_flow: Decimal | None
    household_external_flow: Decimal | None


@dataclass(frozen=True, slots=True)
class CfdRealisedPnlSummary(_Serializable):
    closed_gross_result: Decimal | None
    fx_fees: Decimal | None
    closed_after_fx: Decimal | None
    overnight_interest: Decimal | None
    dividend_adjustment: Decimal | None
    net_realised_pnl: Decimal | None
    financing_drag_to_gross_ratio: Decimal | None
    financing_drag_to_net_ratio: Decimal | None
    max_realised_pnl_drawdown: Decimal | None


@dataclass(frozen=True, slots=True)
class CfdTradeQuality(_Serializable):
    trade_count: int
    wins: int | None
    losses: int | None
    breakeven: int | None
    win_rate: Decimal | None
    average_win: Decimal | None
    average_loss: Decimal | None
    payoff_ratio: Decimal | None
    profit_factor: Decimal | None
    expectancy: Decimal | None
    average_duration_hours: Decimal | None
    median_duration_hours: Decimal | None
    same_day_count: int
    under_one_hour_count: int
    best_trade: Decimal | None
    worst_trade: Decimal | None
    longest_win_streak: int | None
    longest_loss_streak: int | None
    best_trade_concentration: Decimal | None
    top_three_trade_concentration: Decimal | None
    net_without_best_trade: Decimal | None
    status: str = "available"
    unavailable_reason: str | None = None


@dataclass(frozen=True, slots=True)
class CfdAttributionBucket(_Serializable):
    key: str
    trade_count: int
    net_realised_pnl: Decimal


@dataclass(frozen=True, slots=True)
class CfdAttribution(_Serializable):
    by_direction: tuple[CfdAttributionBucket, ...]
    by_instrument: tuple[CfdAttributionBucket, ...]
    by_duration: tuple[CfdAttributionBucket, ...]
    by_date: tuple[CfdAttributionBucket, ...]
    by_weekday: tuple[CfdAttributionBucket, ...]
    status: str = "available"
    unavailable_reason: str | None = None


@dataclass(frozen=True, slots=True)
class CfdRealisedPoint(_Serializable):
    occurred_at: datetime
    event_id: str
    record_type: str
    realised_pnl_change: Decimal | None
    cumulative_realised_pnl: Decimal | None
    account_cash_flow_change: Decimal | None
    cumulative_account_cash_flow: Decimal | None
    realised_cash_equity_proxy: Decimal | None
    realised_pnl_drawdown: Decimal | None


@dataclass(frozen=True, slots=True)
class CfdNotionalSummary(_Serializable):
    total_closed_notional: Decimal | None
    average_closed_notional: Decimal | None
    net_realised_to_notional_ratio: Decimal | None
    financing_cost_to_notional_ratio: Decimal | None
    missing_notional_trade_count: int


@dataclass(frozen=True, slots=True)
class CfdUnmatchedExecutedOrder(_Serializable):
    event_id: str
    order_id: str | None
    position_id: str | None
    occurred_at: datetime
    symbol: str | None
    direction: str | None
    intent: str | None


@dataclass(frozen=True, slots=True)
class CfdReviewCoverage(_Serializable):
    status: Literal["available", "partial", "unavailable"]
    unavailable_reason: str | None
    currency: str | None
    start_date: datetime | None
    end_date: datetime | None
    raw_row_count: int
    event_count: int
    duplicate_event_count: int
    imported_file_count: int
    parser_version: str


@dataclass(frozen=True, slots=True)
class CfdMoneyOutcome(_Serializable):
    status: Literal["available", "partial", "unavailable"]
    unavailable_reason: str | None
    source: str
    opening_realised_cash_equity_proxy_gbp: Decimal | None
    ending_realised_cash_equity_proxy_gbp: Decimal | None
    deposits_gbp: Decimal | None
    withdrawals_gbp: Decimal | None
    internal_transfers_gbp: Decimal | None
    adjustments_gbp: Decimal | None
    account_cash_flow_gbp: Decimal | None
    household_external_flow_gbp: Decimal | None
    net_realised_pnl_gbp: Decimal | None
    max_realised_pnl_drawdown_gbp: Decimal | None
    current_realised_pnl_drawdown_gbp: Decimal | None
    true_nav_available: bool = False


@dataclass(frozen=True, slots=True)
class CfdStrategyRisk(_Serializable):
    status: Literal["unavailable"]
    unavailable_reason: str
    true_nav_available: bool
    twr_total_return: None = None
    sharpe: None = None
    sortino: None = None
    calmar: None = None
    information_ratio: None = None
    annualized_volatility: None = None
    max_drawdown_rate: None = None
    current_drawdown_rate: None = None


@dataclass(frozen=True, slots=True)
class CfdPhaseEvidence(_Serializable):
    type: str
    occurred_at: datetime
    amount_gbp: Decimal
    detail: str


@dataclass(frozen=True, slots=True)
class CfdPhaseContributor(_Serializable):
    key: str
    event_count: int
    realised_pnl: Decimal


@dataclass(frozen=True, slots=True)
class CfdPhase(_Serializable):
    phase_id: str
    classification: str
    start_date: datetime
    end_date: datetime
    opening_realised_cash_equity_proxy_gbp: Decimal
    ending_realised_cash_equity_proxy_gbp: Decimal
    account_cash_flow_gbp: Decimal
    household_external_flow_gbp: Decimal
    realised_pnl_gbp: Decimal
    max_realised_pnl_drawdown_gbp: Decimal
    ending_realised_pnl_drawdown_gbp: Decimal
    top_contributors: tuple[CfdPhaseContributor, ...]
    top_detractors: tuple[CfdPhaseContributor, ...]
    evidence_events: tuple[CfdPhaseEvidence, ...]


@dataclass(frozen=True, slots=True)
class CfdPhases(_Serializable):
    status: Literal["available", "unavailable"]
    unavailable_reason: str | None
    method: str
    method_version: str
    items: tuple[CfdPhase, ...]


@dataclass(frozen=True, slots=True)
class CfdStructuralDiagnostics(_Serializable):
    status: Literal["available", "partial", "unavailable"]
    unavailable_reason: str | None
    observable_only: bool
    psychology_inferred: bool
    total_closed_notional: Decimal | None
    average_closed_notional: Decimal | None
    net_realised_to_notional_ratio: Decimal | None
    financing_cost_to_notional_ratio: Decimal | None
    best_trade_concentration: Decimal | None
    top_three_trade_concentration: Decimal | None
    net_without_best_trade: Decimal | None
    by_direction: tuple[CfdAttributionBucket, ...]
    missing_notional_trade_count: int


@dataclass(frozen=True, slots=True)
class CfdEndingRisk(_Serializable):
    status: Literal["unavailable"]
    unavailable_reason: str
    true_mtm_available: bool
    unmatched_executed_order_count: int
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CfdAnalysis(_Serializable):
    currency: str | None
    event_count: int
    coverage_start: datetime | None
    coverage_end: datetime | None
    coverage: CfdReviewCoverage
    money_outcome: CfdMoneyOutcome
    strategy_risk: CfdStrategyRisk
    phases: CfdPhases
    cash_flows: CfdCashFlowSummary
    realised_pnl: CfdRealisedPnlSummary
    trade_quality: CfdTradeQuality
    attribution: CfdAttribution
    realised_series: tuple[CfdRealisedPoint, ...]
    notional: CfdNotionalSummary
    structural_diagnostics: CfdStructuralDiagnostics
    ending_risk: CfdEndingRisk
    unmatched_executed_orders: tuple[CfdUnmatchedExecutedOrder, ...]
    warnings: tuple[str, ...]
    calculation_version: str = CALCULATION_VERSION
    fx_conversion: dict[str, Any] = field(default_factory=dict)
    cost_allocation: dict[str, Any] = field(default_factory=dict)
    event_amounts: tuple[CfdEventAmounts, ...] = ()
    monetary_data: dict[str, Any] = field(default_factory=dict)


def _header_lookup(fieldnames: Iterable[str]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for header in fieldnames:
        normalized = header.strip().casefold()
        if not normalized:
            raise CfdSchemaError("CFD CSV contains a blank column heading")
        if normalized in lookup:
            raise CfdSchemaError(f"CFD CSV contains a duplicate column heading: {header!r}")
        lookup[normalized] = header
    return lookup


def _resolve_header(lookup: Mapping[str, str], canonical: str) -> str | None:
    for alias in _HEADERS[canonical]:
        if resolved := lookup.get(alias.casefold()):
            return resolved
    return None


def _row_value(row: Mapping[str, str], lookup: Mapping[str, str], canonical: str) -> str:
    header = _resolve_header(lookup, canonical)
    value = row.get(header, "") if header else ""
    return value if canonical == "transaction_id" and value.strip() else value.strip()


def _require_header(lookup: Mapping[str, str], canonical: str, *, context: str) -> None:
    if _resolve_header(lookup, canonical) is None:
        expected = " or ".join(repr(item) for item in _HEADERS[canonical])
        raise CfdSchemaError(f"{context} requires column {expected}")


def _require_value(value: str, *, field: str, context: str) -> str:
    if not value:
        raise CfdSchemaError(f"{context} is missing required value {field!r}")
    return value


def _decimal(value: str, *, field: str, context: str, required: bool = False) -> Decimal | None:
    if not value:
        if required:
            raise CfdSchemaError(f"{context} is missing required numeric value {field!r}")
        return None
    normalized = value.replace("£", "").strip()
    if normalized.startswith("(") and normalized.endswith(")"):
        normalized = f"-{normalized[1:-1]}"
    if "," in normalized:
        if not re.fullmatch(r"[+-]?[1-9]\d{0,2}(?:,\d{3})+(?:\.\d*)?(?:[eE][+-]?\d+)?", normalized):
            raise CfdDecimalFormatError(context, field)
        normalized = normalized.replace(",", "")
    try:
        parsed = Decimal(normalized)
    except InvalidOperation as exc:
        raise CfdSchemaError(f"{context} contains invalid decimal {field!r}: {value!r}") from exc
    if not parsed.is_finite():
        raise CfdSchemaError(f"{context} contains invalid decimal {field!r}: {value!r}")
    return parsed


def _timestamp(value: str, *, field: str, context: str, required: bool = False) -> datetime | None:
    if not value:
        if required:
            raise CfdSchemaError(f"{context} is missing required timestamp {field!r}")
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise CfdSchemaError(f"{context} contains invalid timestamp {field!r}: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _normalized_optional(value: str) -> str | None:
    return value or None


def _notional_account_currency(
    *,
    units: Decimal | None,
    average_price: Decimal | None,
    exchange_rate: Decimal | None,
    instrument_currency: str | None,
    account_currency: str,
) -> Decimal | None:
    if units is None or average_price is None:
        return None
    notional = abs(units * average_price)
    instrument_code = normalized_currency(instrument_currency)
    account_code = normalized_currency(account_currency)
    if instrument_code in {"GBX", "GBPENCE", "GBP PENCE"} and account_code == "GBP":
        return notional / Decimal(100)
    if not instrument_code:
        return None
    if instrument_code == account_code:
        return notional
    if exchange_rate is None or exchange_rate == 0:
        return None
    return notional / exchange_rate


def _event_identity(record_type: CfdRecordType, values: Mapping[str, Any]) -> str:
    transaction_id = values.get("transaction_id")
    order_id = values.get("order_id")
    position_id = values.get("position_id")
    occurred_at = values["occurred_at"]
    if record_type == "Transaction" and transaction_id:
        identity = f"transaction|{transaction_id}"
    elif record_type == "Order" and order_id:
        identity = f"order|{order_id}"
    elif record_type == "Closed position" and position_id and order_id:
        identity = f"closed|{position_id}|{order_id}"
    elif record_type == "Closed position" and position_id:
        identity = f"closed|{position_id}|{occurred_at.isoformat()}"
    else:
        components = [
            record_type,
            occurred_at.isoformat(),
            values.get("account_currency"),
            position_id,
            order_id,
            values.get("instrument"),
            values.get("symbol"),
            values.get("direction"),
            values.get("units"),
            values.get("amount"),
            values.get("dividend_net"),
            values.get("gross_result"),
        ]
        identity = "|".join("" if item is None else str(item) for item in components)
    return "cfd_" + hashlib.sha256(identity.encode()).hexdigest()[:32]


def _validate_type_headers(
    record_type: CfdRecordType, lookup: Mapping[str, str], *, context: str
) -> None:
    required = {
        "Transaction": ("transaction_type", "amount"),
        "Closed position": (
            "position_id",
            "opened_at",
            "closed_at",
            "direction",
            "units",
            "result",
        ),
        "Overnight interest": ("amount",),
        "Dividend adjustment": (),
        "Order": ("order_id", "status", "intent"),
    }[record_type]
    for canonical in required:
        _require_header(lookup, canonical, context=context)
    if record_type == "Dividend adjustment" and not (
        _resolve_header(lookup, "dividend_net") or _resolve_header(lookup, "dividend_gross")
    ):
        raise CfdSchemaError(
            f"{context} requires 'Amount net (account currency)' or "
            "'Amount gross (account currency)'"
        )


def _parse_event(
    row: Mapping[str, str],
    lookup: Mapping[str, str],
    *,
    source_name: str,
    row_number: int,
) -> tuple[CfdEvent, tuple[str, ...]]:
    context = f"{source_name} row {row_number}"
    raw_record_type = _require_value(
        _row_value(row, lookup, "record_type"), field="Record Type", context=context
    )
    record_type = _RECORD_TYPES.get(raw_record_type.casefold().replace("_", " "))
    if record_type is None:
        raise CfdRecordTypeError(f"{context} has unknown Record Type {raw_record_type!r}")
    _validate_type_headers(record_type, lookup, context=context)

    occurred_at = _timestamp(
        _row_value(row, lookup, "occurred_at"),
        field="Date (UTC)",
        context=context,
        required=True,
    )
    if occurred_at is None:  # pragma: no cover
        raise CfdSchemaError(f"{context} is missing Date (UTC)")
    account_currency = normalized_currency(
        _require_value(
            _row_value(row, lookup, "account_currency"),
            field="Account currency",
            context=context,
        )
    )
    transaction_type = _normalized_optional(_row_value(row, lookup, "transaction_type"))
    if record_type == "Transaction":
        transaction_type = _require_value(
            transaction_type or "", field="Transaction type", context=context
        )
        normalized_transaction_type = _TRANSACTION_TYPES.get(transaction_type.casefold())
        if normalized_transaction_type is None:
            raise CfdRecordTypeError(f"{context} has unknown Transaction type {transaction_type!r}")
        transaction_type = normalized_transaction_type

    amount = _decimal(
        _row_value(row, lookup, "amount"),
        field="Amount (account currency)",
        context=context,
        required=record_type in {"Transaction", "Overnight interest"},
    )
    dividend_gross = _decimal(
        _row_value(row, lookup, "dividend_gross"),
        field="Amount gross (account currency)",
        context=context,
    )
    dividend_net = _decimal(
        _row_value(row, lookup, "dividend_net"),
        field="Amount net (account currency)",
        context=context,
    )
    if record_type == "Dividend adjustment" and dividend_net is None and dividend_gross is None:
        raise CfdSchemaError(f"{context} has no dividend amount")

    units = _decimal(
        _row_value(row, lookup, "units"),
        field="Units",
        context=context,
        required=record_type == "Closed position",
    )
    average_price = _decimal(
        _row_value(row, lookup, "average_price"),
        field="Average price (instrument currency)",
        context=context,
    )
    exchange_rate = _decimal(
        _row_value(row, lookup, "exchange_rate"), field="Exchange rate", context=context
    )
    instrument_currency = _normalized_optional(_row_value(row, lookup, "instrument_currency"))
    values: dict[str, Any] = {
        "record_type": record_type,
        "occurred_at": occurred_at,
        "account_currency": account_currency,
        "instrument": _normalized_optional(_row_value(row, lookup, "instrument")),
        "symbol": _normalized_optional(_row_value(row, lookup, "symbol")),
        "instrument_currency": instrument_currency,
        "direction": _normalized_optional(_row_value(row, lookup, "direction")),
        "units": units,
        "position_id": _normalized_optional(_row_value(row, lookup, "position_id")),
        "order_id": _normalized_optional(_row_value(row, lookup, "order_id")),
        "transaction_id": _normalized_optional(_row_value(row, lookup, "transaction_id")),
        "transaction_type": transaction_type,
        "order_type": _normalized_optional(_row_value(row, lookup, "order_type")),
        "order_intent": _normalized_optional(_row_value(row, lookup, "intent")),
        "order_status": _normalized_optional(_row_value(row, lookup, "status")),
        "created_at": _timestamp(
            _row_value(row, lookup, "created_at"), field="Date created (UTC)", context=context
        ),
        "opened_at": _timestamp(
            _row_value(row, lookup, "opened_at"),
            field="Date opened (UTC)",
            context=context,
            required=record_type == "Closed position",
        ),
        "closed_at": _timestamp(
            _row_value(row, lookup, "closed_at"),
            field="Date closed (UTC)",
            context=context,
            required=record_type == "Closed position",
        ),
        "average_price": average_price,
        "close_price": _decimal(
            _row_value(row, lookup, "close_price"),
            field="Close price (instrument currency)",
            context=context,
        ),
        "executed_price": _decimal(
            _row_value(row, lookup, "executed_price"),
            field="Executed price (instrument currency)",
            context=context,
        ),
        "exchange_rate": exchange_rate,
        "amount": amount,
        "gross_result": _decimal(
            _row_value(row, lookup, "result"),
            field="Result (account currency)",
            context=context,
            required=record_type == "Closed position",
        ),
        "fx_fee": _decimal(
            _row_value(row, lookup, "fx_fee"),
            field="FX fee (account currency)",
            context=context,
        ),
        "result_after_fx_fee": _decimal(
            _row_value(row, lookup, "result_after_fx"),
            field="Result after FX fee (account currency)",
            context=context,
        ),
        "embedded_overnight_interest": _decimal(
            _row_value(row, lookup, "embedded_overnight"),
            field="Overnight interest (account currency)",
            context=context,
        ),
        "embedded_dividend_adjustment": _decimal(
            _row_value(row, lookup, "embedded_dividend"),
            field="Dividend adjustment (account currency)",
            context=context,
        ),
        "broker_total_result": _decimal(
            _row_value(row, lookup, "total_result"),
            field="Total result (account currency)",
            context=context,
        ),
        "dividend_gross": dividend_gross,
        "withholding_tax": _decimal(
            _row_value(row, lookup, "withholding_tax"),
            field="Withholding tax (account currency)",
            context=context,
        ),
        "dividend_net": dividend_net,
        "notional_account_currency": _notional_account_currency(
            units=units,
            average_price=average_price,
            exchange_rate=exchange_rate,
            instrument_currency=instrument_currency,
            account_currency=account_currency,
        ),
        "info": _normalized_optional(_row_value(row, lookup, "info")),
    }
    if (
        record_type == "Dividend adjustment"
        and values["dividend_net"] is None
        and values["withholding_tax"] == 0
    ):
        values["dividend_net"] = values["dividend_gross"]
    if record_type == "Closed position":
        if values["result_after_fx_fee"] is None and values["fx_fee"] is not None:
            values["result_after_fx_fee"] = values["gross_result"] + values["fx_fee"]
        elif values["fx_fee"] is None and values["result_after_fx_fee"] is not None:
            values["fx_fee"] = values["result_after_fx_fee"] - values["gross_result"]
        _require_value(values["position_id"] or "", field="Position ID", context=context)
        _require_value(values["direction"] or "", field="Direction", context=context)
    if record_type == "Order":
        _require_value(values["order_id"] or "", field="Order ID", context=context)
        values["order_status"] = _require_value(
            values["order_status"] or "", field="Status", context=context
        ).upper()
        if values["order_intent"]:
            values["order_intent"] = values["order_intent"].upper()

    warnings: list[str] = []
    if record_type == "Closed position" and values["result_after_fx_fee"] is not None:
        expected_after_fx = values["gross_result"] + values["fx_fee"]
        if abs(values["result_after_fx_fee"] - expected_after_fx) > Decimal("0.01"):
            warnings.append(f"{context}: Result after FX fee does not reconcile to Result + FX fee")
    if record_type == "Transaction" and transaction_type == "Transfer" and not values["info"]:
        warnings.append(
            f"{context}: internal Transfer has no Info value describing the counter-account"
        )

    raw_columns = tuple((str(key), value or "") for key, value in row.items())
    unknown_columns = tuple(
        (str(key), value or "")
        for key, value in row.items()
        if str(key).casefold() not in _KNOWN_HEADERS and (value or "").strip()
    )
    provenance = CfdEventProvenance(
        source_name=source_name,
        row_number=row_number,
        raw_columns=raw_columns,
        unknown_columns=unknown_columns,
    )
    event_id = _event_identity(record_type, values)
    return CfdEvent(event_id=event_id, provenance=(provenance,), **values), tuple(warnings)


def is_cfd_decimal_correction(content: bytes, replacement: CfdParsedFile) -> bool:
    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline=""))
    if tuple(key.strip() for key in reader.fieldnames or ()) != replacement.schema_columns:
        return False
    lookup = _header_lookup(replacement.schema_columns)
    rows = [row for row in reader if any((value or "").strip() for value in row.values())]
    if len(rows) != replacement.raw_row_count:
        return False
    for row, event in zip(rows, replacement.events, strict=True):
        old = {key.strip(): value or "" for key, value in row.items()}
        new = dict(event.provenance[0].raw_columns)
        while old != new:
            try:
                _parse_event(
                    old,
                    lookup,
                    source_name=replacement.source_name,
                    row_number=event.provenance[0].row_number,
                )
            except CfdDecimalFormatError as exc:
                key = lookup[exc.field.casefold()]
                before, after = old[key], new[key]
                if before == after or re.sub(r"[.,]", "", before) != re.sub(r"[.,]", "", after):
                    return False
                if (
                    before.count(",") == 1
                    and "." not in before
                    and after != before.replace(",", ".")
                ):
                    return False
                old[key] = after
            else:
                return False
    return True


def parse_cfd_csv_bytes(content: bytes, source_name: str) -> CfdParsedFile:
    """Parse one Trading 212 CFD export from bytes without filesystem writes."""

    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CfdCsvError(f"{source_name} is not valid UTF-8 CSV") from exc
    return _parse_cfd_csv(
        text, source_name=source_name, file_sha256=hashlib.sha256(content).hexdigest()
    )


def parse_cfd_csv_text(content: str, source_name: str) -> CfdParsedFile:
    """Parse one Trading 212 CFD export from text without filesystem writes."""

    encoded = content.encode("utf-8")
    return _parse_cfd_csv(
        content.lstrip("\ufeff"),
        source_name=source_name,
        file_sha256=hashlib.sha256(encoded).hexdigest(),
    )


def _parse_cfd_csv(content: str, *, source_name: str, file_sha256: str) -> CfdParsedFile:
    reader = csv.DictReader(io.StringIO(content, newline=""))
    if reader.fieldnames is None:
        raise CfdSchemaError(f"{source_name} has no CSV header")
    schema_columns = tuple(header.strip() for header in reader.fieldnames)
    lookup = _header_lookup(schema_columns)
    for required in ("record_type", "occurred_at", "account_currency"):
        _require_header(lookup, required, context=source_name)

    events: list[CfdEvent] = []
    warnings: list[str] = []
    for row_number, raw_row in enumerate(reader, start=2):
        if None in raw_row:
            raise CfdSchemaError(f"{source_name} row {row_number} has more values than columns")
        row = {str(key).strip(): value or "" for key, value in raw_row.items()}
        if not any(value.strip() for value in row.values()):
            continue
        event, event_warnings = _parse_event(
            row, lookup, source_name=source_name, row_number=row_number
        )
        events.append(event)
        warnings.extend(event_warnings)

    if not events:
        raise CfdSchemaError(f"{source_name} contains no CFD records")
    timestamps = [event.occurred_at for event in events]
    return CfdParsedFile(
        source_name=source_name,
        file_sha256=file_sha256,
        parser_version=PARSER_VERSION,
        schema_columns=schema_columns,
        raw_row_count=len(events),
        events=tuple(events),
        coverage_start=min(timestamps),
        coverage_end=max(timestamps),
        latest_event_at=max(timestamps),
        warnings=tuple(warnings),
    )


_NUMERIC_EXTRAS = {
    "interest rate (instrument currency)",
    "spread (account currency)",
    "target price (instrument currency)",
}


_POSITION_FIELDS = ("position_id", "order_id", "direction", "units")
_ID_FIELDS = {
    "Order": (*_POSITION_FIELDS, "order_status", "order_intent", "executed_price"),
    "Closed position": (
        *_POSITION_FIELDS,
        "gross_result",
        "fx_fee",
        "result_after_fx_fee",
        "embedded_overnight_interest",
        "embedded_dividend_adjustment",
    ),
    "Dividend adjustment": ("dividend_gross", "dividend_net", "withholding_tax"),
}


def _cfd_occurrences(parsed: CfdParsedFile, warnings: list[str]) -> Iterable[Occurrence[CfdEvent]]:
    seen = set()
    for event in parsed.events:
        kind = event.record_type
        key = (kind, event.occurred_at, event.account_currency)
        if kind in {"Order", "Closed position"}:
            identifier = event.event_id
        else:
            identifier = f"{kind}|{event.transaction_id}" if event.transaction_id else ""
            if kind == "Transaction":
                key += (event.transaction_type, event.amount)
            elif kind == "Overnight interest":
                key += (event.amount,)
        evidence = {
            column.name: value
            for column in fields(event)
            if column.name not in {"event_id", "provenance"}
            and (value := getattr(event, column.name)) is not None
        }
        if event.provenance:
            source = event.provenance[0]
            for column, text in source.unknown_columns:
                name = column.casefold()
                evidence["extra:" + name] = (
                    decimal_evidence(text) if name in _NUMERIC_EXTRAS else text
                )
            signature = frozenset(evidence.items())
            if not identifier and signature in seen:
                warnings.append(
                    f"Ambiguous identical {kind} rows in same file at row {source.row_number}, both retained"
                )
            seen.add(signature)
        basis = (
            frozenset({"dividend_gross", "dividend_net"}.intersection(evidence))
            if kind == "Dividend adjustment"
            else frozenset()
        )
        yield Occurrence(identifier, key, evidence, [event], basis, _ID_FIELDS.get(kind, ()))


def _canonical_amount(value: Decimal) -> str:
    if not value:
        return "0"
    sign, digits, exponent = value.as_tuple()
    raw = "".join(map(str, digits))
    compact = raw.rstrip("0")
    return f"{sign}:{compact}:{int(exponent) + len(raw) - len(compact)}"


def _combined_event(group: Occurrence[CfdEvent], counts: dict[str, int]) -> CfdEvent:
    first = group.rows[0]
    provenance = tuple(dict.fromkeys(p for row in group.rows for p in row.provenance))
    values = {key: value for key, value in group.evidence.items() if not key.startswith("extra:")}
    event = replace(first, **values, provenance=provenance)
    if event.record_type in {"Order", "Closed position"}:
        return event
    if event.transaction_id:
        if event.record_type == "Transaction":
            return event
        identity = group.identifier
    else:
        all_values = {
            column.name: getattr(event, column.name)
            for column in fields(event)
            if column.name not in {"event_id", "provenance"}
        }
        extras = sorted((k, v) for k, v in group.evidence.items() if k.startswith("extra:"))
        key = json.dumps(
            [all_values, extras],
            default=lambda v: _canonical_amount(v) if isinstance(v, Decimal) else v.isoformat(),
            sort_keys=True,
        )
        counts[key] += 1
        identity = f"cash|{key}|{counts[key]}"
    return replace(event, event_id="cfd_" + hashlib.sha256(identity.encode()).hexdigest()[:32])


def combine_cfd_ledgers(files: Iterable[CfdParsedFile]) -> CfdLedger:
    """Combine parsed files and stably deduplicate overlapping broker events."""

    parsed_files = tuple(files)
    if not parsed_files:
        return CfdLedger(
            parser_version=PARSER_VERSION,
            source_files=(),
            raw_row_count=0,
            events=(),
            duplicate_event_count=0,
            coverage_start=None,
            coverage_end=None,
            latest_event_at=None,
            account_currencies=(),
        )
    versions = {parsed.parser_version for parsed in parsed_files}
    if versions != {PARSER_VERSION}:
        raise CfdSchemaError(f"cannot combine CFD parser versions: {sorted(versions)}")

    warnings = [warning for parsed in parsed_files for warning in parsed.warnings]
    seen_file_hashes: set[str] = set()
    for parsed in parsed_files:
        if parsed.file_sha256 in seen_file_hashes:
            warnings.append(f"duplicate CFD export content supplied: {parsed.source_name}")
        seen_file_hashes.add(parsed.file_sha256)
    try:
        groups = reconcile_occurrences(_cfd_occurrences(file, warnings) for file in parsed_files)
    except TransactionConflict as exc:
        raise CfdDuplicateConflictError(
            f"conflicting CFD rows for canonical event ID: {exc}"
        ) from exc
    counts: dict[str, int] = defaultdict(int)
    groups.sort(
        key=lambda group: (group.rows[0].occurred_at, min(row.event_id for row in group.rows))
    )
    events = tuple(_combined_event(group, counts) for group in groups)
    duplicate_count = sum(parsed.raw_row_count for parsed in parsed_files) - len(events)
    timestamps = [event.occurred_at for event in events]
    return CfdLedger(
        parser_version=PARSER_VERSION,
        source_files=tuple(parsed.summary() for parsed in parsed_files),
        raw_row_count=sum(parsed.raw_row_count for parsed in parsed_files),
        events=events,
        duplicate_event_count=duplicate_count,
        coverage_start=min(timestamps) if timestamps else None,
        coverage_end=max(timestamps) if timestamps else None,
        latest_event_at=max(timestamps) if timestamps else None,
        account_currencies=tuple(sorted({event.account_currency for event in events})),
        warnings=tuple(dict.fromkeys(warnings)),
    )


def _zero_if_none(value: Decimal | None) -> Decimal:
    return value if value is not None else Decimal(0)


def _closed_after_fx(event: CfdEvent) -> Decimal | None:
    if event.result_after_fx_fee is not None:
        return event.result_after_fx_fee
    if event.gross_result is not None and event.fx_fee is not None:
        return event.gross_result + event.fx_fee
    return None


def _trade_result(event: CfdEvent, allocated_costs: Mapping[str, Decimal]) -> Decimal:
    return (
        _zero_if_none(_closed_after_fx(event))
        + _zero_if_none(event.embedded_overnight_interest)
        + _zero_if_none(event.embedded_dividend_adjustment)
        + allocated_costs.get(event.event_id, Decimal(0))
    )


def _ratio(numerator: Decimal, denominator: Decimal) -> Decimal | None:
    return numerator / denominator if denominator != 0 else None


def _decimal_mean(values: list[Decimal]) -> Decimal | None:
    return sum(values, Decimal(0)) / len(values) if values else None


def _longest_streak(results: list[Decimal], *, winning: bool) -> int:
    longest = current = 0
    for result in results:
        matches = result > 0 if winning else result < 0
        current = current + 1 if matches else 0
        longest = max(longest, current)
    return longest


def _duration_hours(event: CfdEvent) -> Decimal | None:
    if event.opened_at is None or event.closed_at is None:
        return None
    return Decimal(str((event.closed_at - event.opened_at).total_seconds())) / Decimal(3600)


def _duration_bucket(event: CfdEvent) -> str:
    hours = _duration_hours(event)
    if hours is None:
        return "unknown"
    if hours < 1:
        return "under_1_hour"
    if hours < 24:
        return "same_day_1_to_24_hours"
    if hours < 24 * 8:
        return "1_to_7_days"
    if hours < 24 * 31:
        return "8_to_30_days"
    return "31_days_or_more"


def _canonical_direction(direction: str | None) -> str:
    normalized = (direction or "").strip().casefold()
    if normalized in {"buy", "long"}:
        return "long"
    if normalized in {"sell", "short"}:
        return "short"
    return normalized or "unknown"


def _attribution_buckets(
    trades: list[tuple[CfdEvent, Decimal]], key_function: Callable[[CfdEvent], str]
) -> tuple[CfdAttributionBucket, ...]:
    values: dict[str, Decimal] = defaultdict(Decimal)
    counts: dict[str, int] = defaultdict(int)
    for event, result in trades:
        key = str(key_function(event))
        values[key] += result
        counts[key] += int(event.record_type == "Closed position")
    return tuple(
        CfdAttributionBucket(key=key, trade_count=counts[key], net_realised_pnl=value)
        for key, value in sorted(values.items(), key=lambda item: (-item[1], item[0]))
    )


def _cash_flows(events: Iterable[CfdEvent]) -> CfdCashFlowSummary:
    totals = defaultdict(Decimal)
    for event in events:
        if event.record_type == "Transaction" and event.transaction_type:
            totals[event.transaction_type] += _zero_if_none(event.amount)
    return CfdCashFlowSummary(
        deposits=totals["Deposit"],
        withdrawals=totals["Withdrawal"],
        internal_transfers=totals["Transfer"],
        adjustments=totals["Adjustment"],
        account_cash_flow=sum(totals.values(), Decimal(0)),
        household_external_flow=totals["Deposit"] + totals["Withdrawal"],
    )


def _realised_series(
    events: tuple[CfdEvent, ...],
) -> tuple[CfdRealisedPoint, ...]:
    cumulative_pnl = Decimal(0)
    cumulative_cash_flow = Decimal(0)
    running_max = Decimal(0)
    points: list[CfdRealisedPoint] = []
    for event in events:
        pnl_change = Decimal(0)
        cash_change = Decimal(0)
        if event.record_type == "Closed position":
            pnl_change = _zero_if_none(_closed_after_fx(event))
            pnl_change += _zero_if_none(event.embedded_overnight_interest)
            pnl_change += _zero_if_none(event.embedded_dividend_adjustment)
        elif event.record_type == "Overnight interest":
            pnl_change = _zero_if_none(event.amount)
        elif event.record_type == "Dividend adjustment":
            pnl_change = _zero_if_none(event.dividend_net)
        elif event.record_type == "Transaction":
            cash_change = _zero_if_none(event.amount)
        else:
            continue
        cumulative_pnl += pnl_change
        cumulative_cash_flow += cash_change
        running_max = max(running_max, cumulative_pnl)
        points.append(
            CfdRealisedPoint(
                occurred_at=event.occurred_at,
                event_id=event.event_id,
                record_type=event.record_type,
                realised_pnl_change=pnl_change,
                cumulative_realised_pnl=cumulative_pnl,
                account_cash_flow_change=cash_change,
                cumulative_account_cash_flow=cumulative_cash_flow,
                realised_cash_equity_proxy=cumulative_cash_flow + cumulative_pnl,
                realised_pnl_drawdown=cumulative_pnl - running_max,
            )
        )
    return tuple(points)


def _trade_quality(trades: list[tuple[CfdEvent, Decimal]]) -> CfdTradeQuality:
    results = [result for _, result in trades]
    wins = [result for result in results if result > 0]
    losses = [result for result in results if result < 0]
    durations = [
        duration for event, _ in trades if (duration := _duration_hours(event)) is not None
    ]
    total = sum(results, Decimal(0))
    sorted_positive = sorted(wins, reverse=True)
    best = max(results) if results else None
    return CfdTradeQuality(
        trade_count=len(results),
        wins=len(wins),
        losses=len(losses),
        breakeven=len(results) - len(wins) - len(losses),
        win_rate=_ratio(Decimal(len(wins)), Decimal(len(results))),
        average_win=_decimal_mean(wins),
        average_loss=_decimal_mean(losses),
        payoff_ratio=(
            _ratio(_decimal_mean(wins) or Decimal(0), abs(_decimal_mean(losses) or Decimal(0)))
            if wins and losses
            else None
        ),
        profit_factor=_ratio(sum(wins, Decimal(0)), abs(sum(losses, Decimal(0)))),
        expectancy=_decimal_mean(results),
        average_duration_hours=_decimal_mean(durations),
        median_duration_hours=(Decimal(str(statistics.median(durations))) if durations else None),
        same_day_count=sum(duration < 24 for duration in durations),
        under_one_hour_count=sum(duration < 1 for duration in durations),
        best_trade=best,
        worst_trade=min(results) if results else None,
        longest_win_streak=_longest_streak(results, winning=True),
        longest_loss_streak=_longest_streak(results, winning=False),
        best_trade_concentration=(
            _ratio(best, sum(wins, Decimal(0))) if best is not None and best > 0 else None
        ),
        top_three_trade_concentration=(
            _ratio(sum(sorted_positive[:3], Decimal(0)), sum(wins, Decimal(0)))
            if sorted_positive
            else None
        ),
        net_without_best_trade=total - best if best is not None else None,
    )


def _unmatched_executed_orders(
    events: tuple[CfdEvent, ...],
) -> tuple[CfdUnmatchedExecutedOrder, ...]:
    closed_position_ids = {
        event.position_id
        for event in events
        if event.record_type == "Closed position" and event.position_id
    }
    result = []
    for event in events:
        if event.record_type != "Order" or (event.order_status or "").upper() != "EXECUTED":
            continue
        if event.position_id and event.position_id in closed_position_ids:
            continue
        result.append(
            CfdUnmatchedExecutedOrder(
                event_id=event.event_id,
                order_id=event.order_id,
                position_id=event.position_id,
                occurred_at=event.occurred_at,
                symbol=event.symbol,
                direction=event.direction,
                intent=event.order_intent,
            )
        )
    return tuple(result)


def _phase_state(
    *,
    opening_proxy: Decimal,
    cash_flow: Decimal,
    realised_pnl: Decimal,
    previous_drawdown: Decimal,
    ending_drawdown: Decimal,
) -> str:
    large_flow_threshold = max(Decimal(100), abs(opening_proxy) * Decimal("0.25"))
    if abs(cash_flow) >= large_flow_threshold:
        return "large_cash_flow"
    if realised_pnl < 0 and ending_drawdown < previous_drawdown:
        return "drawdown_formation"
    if realised_pnl > 0 and previous_drawdown < 0 and ending_drawdown > previous_drawdown:
        return "drawdown_recovery"
    if realised_pnl > 0:
        return "profit_phase"
    if realised_pnl < 0:
        return "loss_phase"
    if cash_flow != 0:
        return "cash_flow_phase"
    return "flat_phase"


def _phase_contributors(
    points: Iterable[CfdRealisedPoint],
    event_by_id: Mapping[str, CfdEvent],
) -> tuple[tuple[CfdPhaseContributor, ...], tuple[CfdPhaseContributor, ...]]:
    totals: dict[str, Decimal] = defaultdict(Decimal)
    counts: dict[str, int] = defaultdict(int)
    for point in points:
        if point.realised_pnl_change == 0:
            continue
        event = event_by_id[point.event_id]
        key = event.symbol or event.instrument or event.record_type
        totals[key] += point.realised_pnl_change
        counts[key] += 1
    buckets = [
        CfdPhaseContributor(key=key, event_count=counts[key], realised_pnl=value)
        for key, value in totals.items()
    ]
    contributors = tuple(
        sorted(
            (bucket for bucket in buckets if bucket.realised_pnl > 0),
            key=lambda bucket: (-bucket.realised_pnl, bucket.key),
        )[:3]
    )
    detractors = tuple(
        sorted(
            (bucket for bucket in buckets if bucket.realised_pnl < 0),
            key=lambda bucket: (bucket.realised_pnl, bucket.key),
        )[:3]
    )
    return contributors, detractors


def _phase_evidence(points: list[CfdRealisedPoint]) -> tuple[CfdPhaseEvidence, ...]:
    first = points[0]
    last = points[-1]
    largest_pnl = max(points, key=lambda point: abs(point.realised_pnl_change))
    trough = min(points, key=lambda point: point.realised_pnl_drawdown)
    largest_flow = max(points, key=lambda point: abs(point.account_cash_flow_change))
    candidates = [
        CfdPhaseEvidence(
            type="phase_start",
            occurred_at=first.occurred_at,
            amount_gbp=first.realised_pnl_change,
            detail="first canonical event in this deterministic phase",
        ),
        CfdPhaseEvidence(
            type="largest_absolute_realised_change",
            occurred_at=largest_pnl.occurred_at,
            amount_gbp=largest_pnl.realised_pnl_change,
            detail="largest absolute realised P&L event in this phase",
        ),
        CfdPhaseEvidence(
            type="realised_drawdown_trough",
            occurred_at=trough.occurred_at,
            amount_gbp=trough.realised_pnl_drawdown,
            detail="lowest cumulative realised-P&L drawdown in this phase",
        ),
    ]
    if largest_flow.account_cash_flow_change != 0:
        candidates.append(
            CfdPhaseEvidence(
                type="largest_account_cash_flow",
                occurred_at=largest_flow.occurred_at,
                amount_gbp=largest_flow.account_cash_flow_change,
                detail="largest account cash-flow event in this phase",
            )
        )
    if last.event_id != first.event_id:
        candidates.append(
            CfdPhaseEvidence(
                type="phase_end",
                occurred_at=last.occurred_at,
                amount_gbp=last.realised_pnl_change,
                detail="last canonical event in this deterministic phase",
            )
        )
    seen: set[tuple[str, str]] = set()
    evidence: list[CfdPhaseEvidence] = []
    for item in candidates:
        identity = (item.type, item.occurred_at.isoformat())
        if identity not in seen:
            seen.add(identity)
            evidence.append(item)
    return tuple(evidence)


def _cfd_phases(
    series: tuple[CfdRealisedPoint, ...],
    events: tuple[CfdEvent, ...],
) -> CfdPhases:
    method = "daily realised money-state machine; contiguous equal states form phases"
    if len(series) < 2:
        return CfdPhases(
            status="unavailable",
            unavailable_reason=(
                "deterministic CFD phase segmentation requires at least two realised/cash events"
            ),
            method=method,
            method_version=CALCULATION_VERSION,
            items=(),
        )

    event_by_id = {event.event_id: event for event in events}
    daily: list[dict[str, Any]] = []
    for point in series:
        day = point.occurred_at.date()
        if not daily or daily[-1]["day"] != day:
            opening = (
                point.realised_cash_equity_proxy
                - point.realised_pnl_change
                - point.account_cash_flow_change
            )
            daily.append(
                {
                    "day": day,
                    "opening_proxy": opening,
                    "ending_proxy": point.realised_cash_equity_proxy,
                    "cash_flow": point.account_cash_flow_change,
                    "realised_pnl": point.realised_pnl_change,
                    "ending_drawdown": point.realised_pnl_drawdown,
                    "points": [point],
                }
            )
        else:
            daily[-1]["ending_proxy"] = point.realised_cash_equity_proxy
            daily[-1]["cash_flow"] += point.account_cash_flow_change
            daily[-1]["realised_pnl"] += point.realised_pnl_change
            daily[-1]["ending_drawdown"] = point.realised_pnl_drawdown
            daily[-1]["points"].append(point)

    previous_drawdown = Decimal(0)
    for observation in daily:
        observation["classification"] = _phase_state(
            opening_proxy=observation["opening_proxy"],
            cash_flow=observation["cash_flow"],
            realised_pnl=observation["realised_pnl"],
            previous_drawdown=previous_drawdown,
            ending_drawdown=observation["ending_drawdown"],
        )
        previous_drawdown = observation["ending_drawdown"]

    groups: list[list[dict[str, Any]]] = []
    for observation in daily:
        if not groups or groups[-1][-1]["classification"] != observation["classification"]:
            groups.append([observation])
        else:
            groups[-1].append(observation)

    phases: list[CfdPhase] = []
    for index, group in enumerate(groups, start=1):
        points = [point for observation in group for point in observation["points"]]
        event_ids = {point.event_id for point in points}
        household_flow = sum(
            (
                event.amount or Decimal(0)
                for event in events
                if event.event_id in event_ids
                and event.record_type == "Transaction"
                and event.transaction_type in {"Deposit", "Withdrawal"}
            ),
            Decimal(0),
        )
        contributors, detractors = _phase_contributors(points, event_by_id)
        phases.append(
            CfdPhase(
                phase_id=f"cfd-phase-{index}",
                classification=group[0]["classification"],
                start_date=points[0].occurred_at,
                end_date=points[-1].occurred_at,
                opening_realised_cash_equity_proxy_gbp=group[0]["opening_proxy"],
                ending_realised_cash_equity_proxy_gbp=group[-1]["ending_proxy"],
                account_cash_flow_gbp=sum(
                    (observation["cash_flow"] for observation in group), Decimal(0)
                ),
                household_external_flow_gbp=household_flow,
                realised_pnl_gbp=sum(
                    (observation["realised_pnl"] for observation in group), Decimal(0)
                ),
                max_realised_pnl_drawdown_gbp=min(point.realised_pnl_drawdown for point in points),
                ending_realised_pnl_drawdown_gbp=points[-1].realised_pnl_drawdown,
                top_contributors=contributors,
                top_detractors=detractors,
                evidence_events=_phase_evidence(points),
            )
        )
    return CfdPhases(
        status="available",
        unavailable_reason=None,
        method=method,
        method_version=CALCULATION_VERSION,
        items=tuple(phases),
    )


def _analyse_gbp_ledger(
    ledger: CfdLedger,
    allocated_costs: Mapping[str, Decimal],
    unallocated_costs: list[tuple[CfdEvent, Decimal]],
) -> CfdAnalysis:
    """Calculate realised-only CFD cash, P&L, trade, and risk diagnostics."""

    events = ledger.events
    closed = [event for event in events if event.record_type == "Closed position"]
    trades = [(event, _trade_result(event, allocated_costs)) for event in closed]
    closed_gross = sum((_zero_if_none(event.gross_result) for event in closed), Decimal(0))
    fx_fees = sum((_zero_if_none(event.fx_fee) for event in closed), Decimal(0))
    closed_after_fx = sum((_zero_if_none(_closed_after_fx(event)) for event in closed), Decimal(0))
    standalone_overnight = sum(
        (
            _zero_if_none(event.amount)
            for event in events
            if event.record_type == "Overnight interest"
        ),
        Decimal(0),
    )
    embedded_overnight_fallback = sum(
        (_zero_if_none(event.embedded_overnight_interest) for event in closed),
        Decimal(0),
    )
    standalone_dividends = sum(
        (
            _zero_if_none(event.dividend_net)
            for event in events
            if event.record_type == "Dividend adjustment"
        ),
        Decimal(0),
    )
    embedded_dividend_fallback = sum(
        (_zero_if_none(event.embedded_dividend_adjustment) for event in closed),
        Decimal(0),
    )
    effective_overnight = standalone_overnight + embedded_overnight_fallback
    effective_dividends = standalone_dividends + embedded_dividend_fallback
    net_realised = closed_after_fx + effective_overnight + effective_dividends
    financing_drag = abs(min(effective_overnight, Decimal(0)))
    series = _realised_series(events)
    max_drawdown = min((point.realised_pnl_drawdown for point in series), default=Decimal(0))
    notionals = [
        event.notional_account_currency
        for event in closed
        if event.notional_account_currency is not None
    ]
    total_notional = sum(notionals, Decimal(0))
    unmatched = _unmatched_executed_orders(events)
    cash_flows = _cash_flows(events)
    trade_quality = _trade_quality(trades)
    phases = _cfd_phases(series, events)

    warnings = list(ledger.warnings)
    if events:
        warnings.append(
            "CFD exports do not provide daily broker equity or open-position MTM; money and "
            "drawdown fields are realised-only proxies and strategy TWR/risk metrics are unavailable"
        )
    if unmatched:
        warnings.append(
            "executed orders without a matching closed-position event may be open or outside coverage; "
            "current MTM is unavailable"
        )
    attributed = [*trades, *unallocated_costs]
    attribution = CfdAttribution(
        by_direction=_attribution_buckets(
            attributed,
            lambda event: (
                _canonical_direction(event.direction)
                if event.record_type == "Closed position"
                else "unallocated_costs"
            ),
        ),
        by_instrument=_attribution_buckets(
            attributed, lambda event: event.symbol or event.instrument or "unallocated_costs"
        ),
        by_duration=_attribution_buckets(
            attributed,
            lambda event: (
                _duration_bucket(event)
                if event.record_type == "Closed position"
                else "unallocated_costs"
            ),
        ),
        by_date=_attribution_buckets(
            attributed, lambda event: (event.closed_at or event.occurred_at).date().isoformat()
        ),
        by_weekday=_attribution_buckets(
            attributed, lambda event: (event.closed_at or event.occurred_at).strftime("%A")
        ),
    )
    return CfdAnalysis(
        currency=ledger.account_currencies[0] if len(ledger.account_currencies) == 1 else None,
        event_count=len(events),
        coverage_start=ledger.coverage_start,
        coverage_end=ledger.coverage_end,
        coverage=CfdReviewCoverage(
            status=(
                "unavailable"
                if not events
                else "available"
                if len(ledger.account_currencies) == 1
                else "partial"
            ),
            unavailable_reason=(
                "no canonical CFD events are available"
                if not events
                else (
                    "multiple account currencies prevent one comparable aggregate currency"
                    if len(ledger.account_currencies) > 1
                    else None
                )
            ),
            currency=(
                ledger.account_currencies[0] if len(ledger.account_currencies) == 1 else None
            ),
            start_date=ledger.coverage_start,
            end_date=ledger.coverage_end,
            raw_row_count=ledger.raw_row_count,
            event_count=len(events),
            duplicate_event_count=ledger.duplicate_event_count,
            imported_file_count=len(ledger.source_files),
            parser_version=ledger.parser_version,
        ),
        money_outcome=CfdMoneyOutcome(
            status="partial" if events else "unavailable",
            unavailable_reason=(
                "realised cash-equity proxy excludes open-position MTM and true broker equity"
                if events
                else "no canonical CFD events are available"
            ),
            source="realised_cash_equity_proxy",
            opening_realised_cash_equity_proxy_gbp=Decimal(0),
            ending_realised_cash_equity_proxy_gbp=(
                series[-1].realised_cash_equity_proxy if series else Decimal(0)
            ),
            deposits_gbp=cash_flows.deposits,
            withdrawals_gbp=cash_flows.withdrawals,
            internal_transfers_gbp=cash_flows.internal_transfers,
            adjustments_gbp=cash_flows.adjustments,
            account_cash_flow_gbp=cash_flows.account_cash_flow,
            household_external_flow_gbp=cash_flows.household_external_flow,
            net_realised_pnl_gbp=net_realised,
            max_realised_pnl_drawdown_gbp=max_drawdown,
            current_realised_pnl_drawdown_gbp=(
                series[-1].realised_pnl_drawdown if series else Decimal(0)
            ),
        ),
        strategy_risk=CfdStrategyRisk(
            status="unavailable",
            unavailable_reason=(
                "Trading 212 CFD CSV exports lack daily broker equity and open-position MTM; "
                "TWR, Sharpe, Sortino, Calmar, IR, volatility, and percentage drawdown are not "
                "mathematically available"
            ),
            true_nav_available=False,
        ),
        phases=phases,
        cash_flows=cash_flows,
        realised_pnl=CfdRealisedPnlSummary(
            closed_gross_result=closed_gross,
            fx_fees=fx_fees,
            closed_after_fx=closed_after_fx,
            overnight_interest=effective_overnight,
            dividend_adjustment=effective_dividends,
            net_realised_pnl=net_realised,
            financing_drag_to_gross_ratio=_ratio(financing_drag, abs(closed_gross)),
            financing_drag_to_net_ratio=_ratio(financing_drag, abs(net_realised)),
            max_realised_pnl_drawdown=max_drawdown,
        ),
        trade_quality=trade_quality,
        attribution=attribution,
        realised_series=series,
        notional=CfdNotionalSummary(
            total_closed_notional=total_notional,
            average_closed_notional=_decimal_mean(notionals),
            net_realised_to_notional_ratio=_ratio(net_realised, total_notional),
            financing_cost_to_notional_ratio=_ratio(financing_drag, total_notional),
            missing_notional_trade_count=len(closed) - len(notionals),
        ),
        structural_diagnostics=CfdStructuralDiagnostics(
            status=(
                "unavailable"
                if not trades
                else "partial"
                if len(closed) != len(notionals)
                else "available"
            ),
            unavailable_reason=(
                "closed positions are unavailable for leverage and concentration diagnostics"
                if not trades
                else (
                    f"{len(closed) - len(notionals)} closed positions lack reliable notional"
                    if len(closed) != len(notionals)
                    else None
                )
            ),
            observable_only=True,
            psychology_inferred=False,
            total_closed_notional=total_notional,
            average_closed_notional=_decimal_mean(notionals),
            net_realised_to_notional_ratio=_ratio(net_realised, total_notional),
            financing_cost_to_notional_ratio=_ratio(financing_drag, total_notional),
            best_trade_concentration=trade_quality.best_trade_concentration,
            top_three_trade_concentration=trade_quality.top_three_trade_concentration,
            net_without_best_trade=trade_quality.net_without_best_trade,
            by_direction=attribution.by_direction,
            missing_notional_trade_count=len(closed) - len(notionals),
        ),
        ending_risk=CfdEndingRisk(
            status="unavailable",
            unavailable_reason=(
                "the export does not contain a complete current open-position snapshot, margin "
                "state, or mark-to-market equity"
            ),
            true_mtm_available=False,
            unmatched_executed_order_count=len(unmatched),
            warnings=(
                (
                    f"{len(unmatched)} executed orders are unmatched to a closed position; they are "
                    "risk hints only"
                ),
            )
            if unmatched
            else (
                "no unmatched executed orders were found, but the export still cannot prove that "
                "current open-position risk is zero",
            ),
        ),
        unmatched_executed_orders=unmatched,
        warnings=tuple(dict.fromkeys(warnings)),
    )


@dataclass(frozen=True, slots=True)
class CfdEventAmounts(_Serializable):
    """Effective GBP event components shared by analytics and the CSV publisher."""

    event_id: str
    account_cash_flow_gbp: Decimal | None
    closed_after_fx_gbp: Decimal | None
    overnight_interest_gbp: Decimal | None
    dividend_adjustment_gbp: Decimal | None


@dataclass(frozen=True, slots=True)
class _CostShare:
    event_id: str
    closed_event_id: str | None
    amount: Decimal
    method: str


_COST_FIELDS = {
    "Overnight interest": "embedded_overnight_interest",
    "Dividend adjustment": "embedded_dividend_adjustment",
}
_MONEY_FIELDS = (
    "amount",
    "gross_result",
    "fx_fee",
    "result_after_fx_fee",
    "embedded_overnight_interest",
    "embedded_dividend_adjustment",
    "broker_total_result",
    "dividend_gross",
    "withholding_tax",
    "dividend_net",
    "notional_account_currency",
)


def _cost_amount(event: CfdEvent) -> Decimal | None:
    return event.amount if event.record_type == "Overnight interest" else event.dividend_net


def _cost_compatible(cost: CfdEvent, close: CfdEvent) -> bool:
    return (
        normalized_currency(cost.account_currency) == normalized_currency(close.account_currency)
        and not (cost.position_id and close.position_id != cost.position_id)
        and not (cost.symbol and close.symbol and cost.symbol != close.symbol)
        and not (
            cost.direction
            and close.direction
            and _canonical_direction(cost.direction) != _canonical_direction(close.direction)
        )
    )


def _allocate_costs(
    events: tuple[CfdEvent, ...],
) -> tuple[list[_CostShare], dict[tuple[str, str], Decimal | None], list[dict[str, str]]]:
    """Allocate each signed cost once, with no guess from position ID alone.

    A unique close-order link wins. Otherwise the charge must fall in a close's
    actual holding interval and allocations follow closed quantity. Only executed
    opening orders can establish a larger held quantity; a financing row's Units
    does not prove the position size. Unmatched evidenced quantity is retained.
    Embedded totals are deduplicated only against compatible native allocations;
    unresolved overlap is unknown, never silently counted twice or discarded.
    """
    closed = [event for event in events if event.record_type == "Closed position"]
    shares: list[_CostShare] = []
    for cost in events:
        if cost.record_type not in _COST_FIELDS:
            continue
        amount = _zero_if_none(_cost_amount(cost))
        if cost.order_id:
            linked = [close for close in closed if close.order_id == cost.order_id]
            if len(linked) == 1 and _cost_compatible(cost, linked[0]):
                shares.append(_CostShare(cost.event_id, linked[0].event_id, amount, "order_id"))
            else:
                shares.append(_CostShare(cost.event_id, None, amount, "unresolved_order_link"))
            continue
        candidates = [
            close
            for close in closed
            if cost.position_id
            and close.position_id == cost.position_id
            and _cost_compatible(cost, close)
            and close.opened_at is not None
            and close.closed_at is not None
            and close.opened_at <= cost.occurred_at <= close.closed_at
            and close.units is not None
            and abs(close.units) > 0
        ]
        if not candidates:
            shares.append(_CostShare(cost.event_id, None, amount, "no_matching_holding_interval"))
            continue
        candidates.sort(key=lambda close: (close.closed_at, close.event_id))
        closed_units = sum((abs(close.units) for close in candidates), Decimal(0))
        opened_units = sum(
            (
                abs(order.units)
                for order in events
                if order.record_type == "Order"
                and order.order_status == "EXECUTED"
                and order.order_intent == "OPEN"
                and order.position_id == cost.position_id
                and _cost_compatible(cost, order)
                and order.occurred_at <= cost.occurred_at
                and order.units is not None
            ),
            Decimal(0),
        )
        previously_closed_units = sum(
            (
                abs(close.units)
                for close in closed
                if close.position_id == cost.position_id
                and _cost_compatible(cost, close)
                and close.closed_at is not None
                and close.closed_at < cost.occurred_at
                and close.units is not None
            ),
            Decimal(0),
        )
        denominator = max(closed_units, opened_units - previously_closed_units)
        allocated_total = amount * closed_units / denominator
        assigned = Decimal(0)
        for index, close in enumerate(candidates):
            share = (
                allocated_total - assigned
                if index == len(candidates) - 1
                else amount * abs(close.units) / denominator
            )
            shares.append(
                _CostShare(cost.event_id, close.event_id, share, "holding_interval_units")
            )
            assigned += share
        if assigned != amount:
            shares.append(_CostShare(cost.event_id, None, amount - assigned, "unclosed_quantity"))

    by_id = {event.event_id: event for event in events}
    embedded: dict[tuple[str, str], Decimal | None] = {}
    conflicts: list[dict[str, str]] = []
    for close in closed:
        for kind, attribute in _COST_FIELDS.items():
            value = _zero_if_none(getattr(close, attribute))
            key = (close.event_id, attribute)
            embedded[key] = value
            if value == 0:
                continue
            linked = [
                share
                for share in shares
                if share.closed_event_id == close.event_id
                and by_id[share.event_id].record_type == kind
                and _cost_amount(by_id[share.event_id]) != 0
            ]
            if linked:
                if any(_cost_amount(by_id[share.event_id]) is None for share in linked):
                    embedded[key] = None
                elif sum((share.amount for share in linked), Decimal(0)) == value:
                    embedded[key] = Decimal(0)
                else:
                    embedded[key] = None
                    conflicts.append(
                        {
                            "closed_event_id": close.event_id,
                            "component": kind,
                            "reason": "embedded_standalone_amount_conflict",
                        }
                    )
            elif any(
                share.closed_event_id is None
                and share.amount != 0
                and by_id[share.event_id].record_type == kind
                and close.position_id
                and by_id[share.event_id].position_id == close.position_id
                for share in shares
            ):
                embedded[key] = None
                conflicts.append(
                    {
                        "closed_event_id": close.event_id,
                        "component": kind,
                        "reason": "ambiguous_embedded_overlap",
                    }
                )
    return shares, embedded, conflicts


def _event_fx(event: CfdEvent, resolver: FxResolver | None) -> FxQuote | None:
    rate = None
    if event.exchange_rate is not None and event.exchange_rate > 0:
        instrument_currency = normalized_currency(event.instrument_currency)
        if instrument_currency in {"GBP", "GBX"}:
            rate = Decimal(100 if instrument_currency == "GBX" else 1) / event.exchange_rate
    return resolve_fx(
        event.account_currency,
        event.occurred_at,
        resolver=resolver,
        broker_rate_native_per_gbp=rate,
    )


def _gbp(amount: Decimal | None, quote: FxQuote | None) -> Decimal | None:
    if amount is None or amount == 0:
        return amount
    if quote is None:
        return None
    converted = quote.to_gbp(amount)
    if quote.currency in {"GBP", "GBX"}:
        return converted
    return _gbp_precision(converted)


def _gbp_precision(value: Decimal) -> Decimal:
    rounded = value.quantize(GBP_QUANTUM, rounding=ROUND_HALF_EVEN)
    return Decimal(format(rounded, "f").rstrip("0").rstrip(".") or "0")


def _sum_known(values: Iterable[Decimal | None]) -> Decimal | None:
    total = Decimal(0)
    for value in values:
        if value is None:
            return None
        total += value
    return total


def analyse_cfd_ledger(
    ledger: CfdLedger,
    *,
    fx_resolver: FxResolver | None = None,
) -> CfdAnalysis:
    """Convert each dated monetary event to GBP and preserve unavailable results.

    The native ledger remains immutable. No resolver means foreign amounts are
    unavailable unless a broker GBP cross is present; import preview never needs
    a provider call. The publishing stage injects the historical FX resolver.
    """
    shares, embedded, conflicts = _allocate_costs(ledger.events)
    quotes: dict[str, FxQuote | None] = {}
    missing: list[str] = []
    evidence: list[dict[str, Any]] = []
    converted: list[CfdEvent] = []
    components: list[CfdEventAmounts] = []
    for event in ledger.events:
        needs_fx = event.record_type != "Order" and any(
            getattr(event, key) not in (None, Decimal(0)) for key in _MONEY_FIELDS
        )
        quote = _event_fx(event, fx_resolver) if needs_fx else None
        quotes[event.event_id] = quote
        if quote is not None:
            evidence.append({"event_id": event.event_id, **quote.as_dict()})
        elif needs_fx:
            missing.append(event.event_id)
        values = {key: _gbp(getattr(event, key), quote) for key in _MONEY_FIELDS}
        cash = closed = overnight = dividend = Decimal(0)
        if event.record_type == "Closed position":
            closed = _gbp(_closed_after_fx(event), quote)
            overnight = _gbp(embedded[(event.event_id, "embedded_overnight_interest")], quote)
            dividend = _gbp(embedded[(event.event_id, "embedded_dividend_adjustment")], quote)
            values["embedded_overnight_interest"] = overnight
            values["embedded_dividend_adjustment"] = dividend
        elif event.record_type == "Transaction":
            cash = _gbp(_zero_if_none(event.amount), quote)
        elif event.record_type == "Overnight interest":
            overnight = _gbp(_cost_amount(event), quote)
        elif event.record_type == "Dividend adjustment":
            dividend = _gbp(_cost_amount(event), quote)
        converted.append(replace(event, account_currency="GBP", **values))
        components.append(CfdEventAmounts(event.event_id, cash, closed, overnight, dividend))

    native_by_id = {event.event_id: event for event in ledger.events}
    converted_by_id = {event.event_id: event for event in converted}
    allocations: dict[str, Decimal] = defaultdict(Decimal)
    unallocated: list[tuple[CfdEvent, Decimal]] = []
    allocation_rows: list[dict[str, Any]] = []
    unknown_trades = {
        item.event_id
        for item in components
        if native_by_id[item.event_id].record_type == "Closed position"
        and None
        in (item.closed_after_fx_gbp, item.overnight_interest_gbp, item.dividend_adjustment_gbp)
    }
    for event_id in dict.fromkeys(share.event_id for share in shares):
        event_shares = [share for share in shares if share.event_id == event_id]
        total_gbp = _gbp(_cost_amount(native_by_id[event_id]), quotes[event_id])
        assigned_gbp = Decimal(0)
        for index, share in enumerate(event_shares):
            value = (
                None
                if total_gbp is None
                else total_gbp - assigned_gbp
                if index == len(event_shares) - 1
                else _gbp_precision(_gbp(share.amount, quotes[event_id]))
            )
            if value is not None:
                assigned_gbp += value
            allocation_rows.append(
                {
                    "event_id": event_id,
                    "closed_event_id": share.closed_event_id,
                    "native_currency": native_by_id[event_id].account_currency,
                    "native_amount": share.amount
                    if _cost_amount(native_by_id[event_id]) is not None
                    else None,
                    "amount_gbp": value,
                    "method": share.method,
                }
            )
            if share.closed_event_id is not None:
                if value is None:
                    unknown_trades.add(share.closed_event_id)
                else:
                    allocations[share.closed_event_id] += value
            elif value is not None:
                unallocated.append((converted_by_id[event_id], value))
    normalized = replace(
        ledger,
        events=tuple(converted),
        account_currencies=("GBP",) if ledger.events else (),
    )
    analysis = _analyse_gbp_ledger(normalized, allocations, unallocated)
    fx_metadata = {
        "status": "partial" if missing and evidence else "unavailable" if missing else "available",
        "currency": "GBP",
        "native_currencies": list(ledger.account_currencies),
        "foreign_gbp_rounding_quantum": str(GBP_QUANTUM),
        "missing_event_ids": missing,
        "evidence": evidence,
    }
    monetary_missing = [
        event.event_id
        for event in ledger.events
        if (event.record_type == "Closed position" and _closed_after_fx(event) is None)
        or (event.record_type in _COST_FIELDS and _cost_amount(event) is None)
    ]
    allocation_metadata = {
        "status": "unavailable"
        if conflicts
        else "partial"
        if any(
            row["amount_gbp"] is None
            or (row["closed_event_id"] is None and row["native_amount"] != 0)
            for row in allocation_rows
        )
        else "available",
        "method": "order_link_then_holding_interval_quantity",
        "gbp_allocation_quantum": str(GBP_QUANTUM),
        "remainder_policy": "final_share_preserves_converted_event_total",
        "allocations": allocation_rows,
        "conflicts": conflicts,
        "deduplicated_embedded": [
            {
                "closed_event_id": key[0],
                "component": key[1],
                "native_amount": getattr(native_by_id[key[0]], key[1]),
            }
            for key, value in embedded.items()
            if value == 0 and getattr(native_by_id[key[0]], key[1])
        ],
        "unallocated_costs_gbp": _sum_known(
            row["amount_gbp"] for row in allocation_rows if row["closed_event_id"] is None
        ),
    }
    warnings = list(analysis.warnings)
    if monetary_missing:
        warnings.append(
            "monetary_data_unavailable: net monetary fields are missing for "
            + ", ".join(monetary_missing)
        )
    if missing:
        warnings.append("fx_unavailable: dated GBP conversion is missing for " + ", ".join(missing))
    if conflicts:
        warnings.append(
            "cost_allocation_conflict: embedded and standalone costs cannot be reconciled"
        )
    if any(value == 0 and getattr(native_by_id[key[0]], key[1]) for key, value in embedded.items()):
        warnings.append(
            "matched embedded totals were not added because standalone overnight/dividend events "
            "are authoritative and allocated once"
        )
    if allocation_metadata["status"] == "partial":
        warnings.append(
            "unallocated_costs: costs without sufficient close evidence remain in total P&L"
        )
    analysis = replace(
        analysis,
        fx_conversion=fx_metadata,
        cost_allocation=allocation_metadata,
        event_amounts=tuple(components),
        warnings=tuple(warnings),
        monetary_data={
            "status": "partial" if monetary_missing else "available",
            "missing_event_ids": monetary_missing,
        },
    )
    return _apply_unavailable_amounts(
        analysis, normalized, tuple(components), unknown_trades, conflicts
    )


def _apply_unavailable_amounts(
    analysis: CfdAnalysis,
    ledger: CfdLedger,
    components: tuple[CfdEventAmounts, ...],
    unknown_trades: set[str],
    conflicts: list[dict[str, str]],
) -> CfdAnalysis:
    """Recompute optional aggregates, keeping missing cash separate from missing P&L."""
    by_id = {event.event_id: event for event in ledger.events}
    amounts = {item.event_id: item for item in components}
    flow_types = {
        "Deposit": "deposits",
        "Withdrawal": "withdrawals",
        "Transfer": "internal_transfers",
        "Adjustment": "adjustments",
    }
    cash_fields = {
        name: _sum_known(
            item.account_cash_flow_gbp
            for item in components
            if by_id[item.event_id].transaction_type == kind
            and by_id[item.event_id].record_type == "Transaction"
        )
        for kind, name in flow_types.items()
    }
    cash_fields["account_cash_flow"] = _sum_known(cash_fields.values())
    cash_fields["household_external_flow"] = _sum_known(
        (cash_fields["deposits"], cash_fields["withdrawals"])
    )
    cash = CfdCashFlowSummary(**cash_fields)
    closed_events = [event for event in ledger.events if event.record_type == "Closed position"]
    pnl_fields = {
        "closed_gross_result": _sum_known(event.gross_result for event in closed_events),
        "fx_fees": _sum_known(
            event.fx_fee
            if event.fx_fee is not None
            else None
            if amounts[event.event_id].closed_after_fx_gbp is None
            else Decimal(0)
            for event in closed_events
        ),
        "closed_after_fx": _sum_known(item.closed_after_fx_gbp for item in components),
        "overnight_interest": _sum_known(item.overnight_interest_gbp for item in components),
        "dividend_adjustment": _sum_known(item.dividend_adjustment_gbp for item in components),
    }
    net = _sum_known(
        pnl_fields[key] for key in ("closed_after_fx", "overnight_interest", "dividend_adjustment")
    )
    cumulative_pnl = cumulative_cash = peak = Decimal(0)
    series: list[CfdRealisedPoint] = []
    for point in analysis.realised_series:
        item = amounts[point.event_id]
        change = _sum_known(
            (item.closed_after_fx_gbp, item.overnight_interest_gbp, item.dividend_adjustment_gbp)
        )
        cumulative_pnl = _sum_known((cumulative_pnl, change))
        cumulative_cash = _sum_known((cumulative_cash, item.account_cash_flow_gbp))
        peak = max(peak, cumulative_pnl) if cumulative_pnl is not None else None
        series.append(
            replace(
                point,
                realised_pnl_change=change,
                cumulative_realised_pnl=cumulative_pnl,
                account_cash_flow_change=item.account_cash_flow_gbp,
                cumulative_account_cash_flow=cumulative_cash,
                realised_cash_equity_proxy=_sum_known((cumulative_cash, cumulative_pnl)),
                realised_pnl_drawdown=cumulative_pnl - peak if cumulative_pnl is not None else None,
            )
        )
    drawdown = (
        min((point.realised_pnl_drawdown for point in series), default=Decimal(0))
        if net is not None
        else None
    )
    financing = (
        abs(min(pnl_fields["overnight_interest"], Decimal(0)))
        if pnl_fields["overnight_interest"] is not None
        else None
    )
    pnl = CfdRealisedPnlSummary(
        **pnl_fields,
        net_realised_pnl=net,
        max_realised_pnl_drawdown=drawdown,
        financing_drag_to_gross_ratio=_ratio(financing, abs(pnl_fields["closed_gross_result"]))
        if financing is not None and pnl_fields["closed_gross_result"] is not None
        else None,
        financing_drag_to_net_ratio=_ratio(financing, abs(net))
        if financing is not None and net is not None
        else None,
    )
    monetary_missing_ids = set(analysis.monetary_data["missing_event_ids"])
    reason = (
        "cost_allocation_conflict"
        if conflicts
        else "fx_unavailable"
        if analysis.fx_conversion["missing_event_ids"]
        else "monetary_data_unavailable"
    )
    unknown_pnl = net is None
    unknown_cash = cash.account_cash_flow is None
    money = replace(
        analysis.money_outcome,
        **{f"{key}_gbp": value for key, value in cash_fields.items()},
        net_realised_pnl_gbp=net,
        max_realised_pnl_drawdown_gbp=drawdown,
        ending_realised_cash_equity_proxy_gbp=series[-1].realised_cash_equity_proxy
        if series
        else Decimal(0),
        current_realised_pnl_drawdown_gbp=series[-1].realised_pnl_drawdown
        if series
        else Decimal(0),
        unavailable_reason=reason
        if unknown_pnl or unknown_cash
        else analysis.money_outcome.unavailable_reason,
    )
    quality = analysis.trade_quality
    if unknown_trades:
        dependent = (
            "wins",
            "losses",
            "breakeven",
            "win_rate",
            "average_win",
            "average_loss",
            "payoff_ratio",
            "profit_factor",
            "expectancy",
            "best_trade",
            "worst_trade",
            "longest_win_streak",
            "longest_loss_streak",
            "best_trade_concentration",
            "top_three_trade_concentration",
            "net_without_best_trade",
        )
        quality = replace(
            quality, **dict.fromkeys(dependent), status="unavailable", unavailable_reason=reason
        )
    attribution = analysis.attribution
    if unknown_pnl:
        attribution = CfdAttribution(
            (), (), (), (), (), status="unavailable", unavailable_reason=reason
        )
    notional = analysis.notional
    missing_fx_ids = set(analysis.fx_conversion["missing_event_ids"])
    if notional.missing_notional_trade_count or any(
        event.event_id in missing_fx_ids for event in closed_events
    ):
        notional = replace(notional, total_closed_notional=None, average_closed_notional=None)
    total_notional = notional.total_closed_notional
    notional = replace(
        notional,
        net_realised_to_notional_ratio=_ratio(net, total_notional)
        if net is not None and total_notional is not None
        else None,
        financing_cost_to_notional_ratio=_ratio(financing, total_notional)
        if financing is not None and total_notional is not None
        else None,
    )
    structural = replace(
        analysis.structural_diagnostics,
        **{
            key: getattr(notional, key)
            for key in (
                "total_closed_notional",
                "average_closed_notional",
                "net_realised_to_notional_ratio",
                "financing_cost_to_notional_ratio",
                "missing_notional_trade_count",
            )
        },
        **{
            key: getattr(quality, key)
            for key in (
                "best_trade_concentration",
                "top_three_trade_concentration",
                "net_without_best_trade",
            )
        },
        by_direction=attribution.by_direction,
    )
    if missing_fx_ids or monetary_missing_ids or conflicts:
        structural = replace(structural, status="partial", unavailable_reason=reason)
    phases = analysis.phases
    if unknown_pnl or unknown_cash:
        phases = replace(phases, status="unavailable", unavailable_reason=reason, items=())
    coverage = analysis.coverage
    if missing_fx_ids or monetary_missing_ids or conflicts:
        coverage = replace(coverage, status="partial", unavailable_reason=reason)
    return replace(
        analysis,
        cash_flows=cash,
        realised_pnl=pnl,
        money_outcome=money,
        realised_series=tuple(series),
        trade_quality=quality,
        attribution=attribution,
        notional=notional,
        structural_diagnostics=structural,
        phases=phases,
        coverage=coverage,
    )


__all__ = [
    "CALCULATION_VERSION",
    "PARSER_VERSION",
    "CfdAnalysis",
    "CfdAttribution",
    "CfdAttributionBucket",
    "CfdCashFlowSummary",
    "CfdCsvError",
    "CfdDuplicateConflictError",
    "CfdEvent",
    "CfdEventAmounts",
    "CfdEventProvenance",
    "CfdFileSummary",
    "CfdLedger",
    "CfdNotionalSummary",
    "CfdParsedFile",
    "CfdRealisedPnlSummary",
    "CfdRealisedPoint",
    "CfdRecordTypeError",
    "CfdSchemaError",
    "CfdTradeQuality",
    "CfdUnmatchedExecutedOrder",
    "analyse_cfd_ledger",
    "combine_cfd_ledgers",
    "parse_cfd_csv_bytes",
    "parse_cfd_csv_text",
]
