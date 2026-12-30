"""Reconstruct a cash-flow-aware historical NAV from a verified broker ledger.

Trading 212 exposes current account equity and transaction exports, but not a
daily historical equity series.  This module replays the official ledger and
values the resulting positions with Yahoo-compatible daily closes.  The last
row is always replaced by the current, reconciled broker valuation so modeled
history is never presented as a broker-native observation.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import sqlite3
import time
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from itertools import accumulate
from pathlib import Path
from typing import Any, Literal, Protocol

import numpy as np
import pandas as pd

from trading_max.analytics.cash_flow_history import (
    EXTERNAL_CASH_TYPES,
    AccountCashFlow,
    AccountCashFlowHistory,
)
from trading_max.analytics.fx import MAX_FX_AGE, normalized_currency
from trading_max.analytics.ledger import (
    UNSOURCED_POSITION,
    _broker_gbp_rate,
    load_transactions,
    unsourced_positions,
)
from trading_max.analytics.market_history import daily_history
from trading_max.analytics.security_pnl import AccountSecurityPnl, security_pnl
from trading_max.domain.broker_balance import (
    BROKER_BALANCE_RELATIVE_TOLERANCE,
    BROKER_BALANCE_TOLERANCE_GBP,
    BrokerBalanceReconciliation,
    broker_balance_tolerance,
    format_broker_decimal,
    parse_broker_decimal,
    reconcile_broker_components,
)
from trading_max.domain.transaction_actions import (
    DIVIDENDS,
    RETURN_OF_CAPITAL,
    UNMAPPED_ACTION,
    trade_side,
)
from trading_max.infrastructure.durable_files import atomic_bytes
from trading_max.ingestion.brokers.trading212 import CASH_EXPORT_COLUMNS, CASH_ONLY_ACTIONS
from trading_max.reference.historical_listings import historical_listing_symbols

EXTERNAL_FLOW_ACTIONS = frozenset({"deposit", "withdrawal", "card debit", "spending cashback"})
CASH_ACTIONS = CASH_ONLY_ACTIONS | DIVIDENDS | {RETURN_OF_CAPITAL, "adr fee", "dividend adjustment"}
SPLIT_ACTIONS = frozenset({"stock split open", "stock split close"})
CASH_RECONCILIATION_TOLERANCE_GBP = float(BROKER_BALANCE_TOLERANCE_GBP)
CASH_RECONCILIATION_RELATIVE_TOLERANCE = float(BROKER_BALANCE_RELATIVE_TOLERANCE)
PENDING_WITHDRAWAL_DAYS = 10

YAHOO_SYMBOL_ALIASES: Mapping[str, str] = {
    "2AMD": "AMD2.L",
    "2MSF": "MSF2.L",
    "3FB": "FB3.L",
    "3MSF": "MSF3.L",
    "3NVD": "NVD3.L",
    "IHCU": "IUHC.L",
    "IIVI": "COHR",
    "MAG5": "MAG7.L",
    "SPL3": "3SPA.L",
}

YAHOO_VENUE_SUFFIXES_BY_CURRENCY: Mapping[str, tuple[str, ...]] = {
    "AUD": (".AX",),
    "CAD": (".TO", ".V"),
    "CHF": (".SW",),
    "DKK": (".CO",),
    "EUR": (".F", ".DE", ".AS", ".PA", ".MI"),
    "HKD": (".HK",),
    "JPY": (".T",),
    "NOK": (".OL",),
    "SEK": (".ST",),
    "TWD": (".TW", ".TWO"),
}


class HistoricalNavError(ValueError):
    """Raised when a historical NAV cannot be reconstructed without guessing."""

    def __init__(self, message: str, *, code: str = "account.nav_reconstruction_failed") -> None:
        super().__init__(message)
        self.code = code


def _is_control_or_queue_error(exc: BaseException) -> bool:
    if isinstance(exc, sqlite3.OperationalError):
        return True
    for cls in type(exc).__mro__:
        if cls.__module__ in {
            "trading_max.application.errors",
            "trading_max.infrastructure.job_queue",
        } and cls.__name__ in {"WorkerShutdown", "PublicationCancelled", "QueueConflict"}:
            return True
    return False


HistoryLoader = Callable[[str, date, date], pd.DataFrame]


@dataclass(frozen=True, slots=True)
class BrokerSnapshotEvidence:
    fetched_at: pd.Timestamp
    total: Decimal
    available: Decimal
    reserved: Decimal
    in_pies: Decimal
    investments: Decimal
    kind: Literal["raw", "metrics"]


class TieredBrokerObservations(Protocol):
    """Two-stage historical observation lookup: local broker originals first, fallback second."""

    def local_observations(
        self, day: date, observed_at: str | None
    ) -> Iterable[BrokerSnapshotEvidence | Mapping[str, Any]]: ...

    def prepare_fallback(self, dates: frozenset[date]) -> None: ...

    def fallback_raw_observations(
        self, day: date, observed_at: str | None
    ) -> Iterable[BrokerSnapshotEvidence | Mapping[str, Any]]: ...

    def fallback_metrics_observations(
        self, day: date, observed_at: str | None
    ) -> Iterable[BrokerSnapshotEvidence | Mapping[str, Any]]: ...


BrokerObservations = (
    Sequence[Mapping[str, Any]]
    | Callable[[date, str | None], Sequence[Mapping[str, Any]]]
    | TieredBrokerObservations
)


def _parse_optional_broker_decimal(value: object) -> Decimal:
    if value is None or (isinstance(value, str) and not value.strip()):
        return Decimal("0")
    return parse_broker_decimal(value, field="snapshot cash component")


def parse_broker_snapshot_evidence(payload: Mapping[str, Any]) -> BrokerSnapshotEvidence | None:
    fetched_raw = payload.get("fetched_at") or payload.get("fetched_at_utc")
    if not fetched_raw:
        return None
    try:
        fetched = pd.Timestamp(str(fetched_raw).replace("Z", "+00:00"))
        if pd.isna(fetched) or fetched.tzinfo is None:
            return None
        fetched = fetched.tz_convert("UTC")
        if isinstance(payload.get("account_summary"), Mapping):
            summary = payload["account_summary"]
            cash_block = summary.get("cash")
            investments_block = summary.get("investments")
            if not isinstance(cash_block, Mapping) or not isinstance(investments_block, Mapping):
                return None
            return BrokerSnapshotEvidence(
                fetched_at=fetched,
                total=parse_broker_decimal(summary["totalValue"], field="totalValue"),
                available=parse_broker_decimal(
                    cash_block["availableToTrade"], field="availableToTrade"
                ),
                reserved=_parse_optional_broker_decimal(cash_block.get("reservedForOrders")),
                in_pies=_parse_optional_broker_decimal(cash_block.get("inPies")),
                investments=parse_broker_decimal(
                    investments_block["currentValue"], field="currentValue"
                ),
                kind="raw",
            )
        if isinstance(payload.get("account"), Mapping):
            acct = payload["account"]
            return BrokerSnapshotEvidence(
                fetched_at=fetched,
                total=parse_broker_decimal(acct["total_value"], field="total_value"),
                available=parse_broker_decimal(acct["cash_available"], field="cash_available"),
                reserved=_parse_optional_broker_decimal(acct.get("cash_reserved_for_orders")),
                in_pies=_parse_optional_broker_decimal(acct.get("cash_in_pies")),
                investments=parse_broker_decimal(
                    acct["investments_value"], field="investments_value"
                ),
                kind="raw",
            )
        if (
            "total_value_gbp" in payload
            and "cash_gbp" in payload
            and "investments_value_gbp" in payload
        ):
            return BrokerSnapshotEvidence(
                fetched_at=fetched,
                total=parse_broker_decimal(payload["total_value_gbp"], field="total_value_gbp"),
                available=parse_broker_decimal(payload["cash_gbp"], field="cash_gbp"),
                reserved=Decimal("0"),
                in_pies=Decimal("0"),
                investments=parse_broker_decimal(
                    payload["investments_value_gbp"], field="investments_value_gbp"
                ),
                kind="metrics",
            )
    except (KeyError, TypeError, ValueError):
        return None
    return None


def _cell_matches_snapshot_decimal(cell_dec: Decimal, snapshot_dec: Decimal) -> bool:
    if cell_dec == snapshot_dec:
        return True
    try:
        if parse_broker_decimal(f"{snapshot_dec:.8f}", field="quantized") == cell_dec:
            return True
        snapshot_float = float(snapshot_dec)
        if (
            math.isfinite(snapshot_float)
            and parse_broker_decimal(f"{snapshot_float:.8f}", field="quantized") == cell_dec
        ):
            return True
    except (ValueError, ArithmeticError):
        pass
    return False


def _row_matches_snapshot_decimals(
    observed_cash_dec: Decimal,
    observed_invested_dec: Decimal,
    observed_total_dec: Decimal,
    cash_dec: Decimal,
    invested_dec: Decimal,
    total_dec: Decimal,
) -> bool:
    return (
        _cell_matches_snapshot_decimal(observed_cash_dec, cash_dec)
        and _cell_matches_snapshot_decimal(observed_invested_dec, invested_dec)
        and _cell_matches_snapshot_decimal(observed_total_dec, total_dec)
    )


def _embedded_pie_cash(evidence: BrokerSnapshotEvidence) -> Decimal:
    gap = evidence.available + evidence.reserved + evidence.investments - evidence.total
    counted_separately = abs(gap + evidence.in_pies) < abs(gap)
    return Decimal("0") if evidence.in_pies <= 0 or counted_separately else evidence.in_pies


def _match_raw_evidence(
    evidence: BrokerSnapshotEvidence,
    *,
    observed_cash_dec: Decimal,
    observed_invested_dec: Decimal,
    observed_total_dec: Decimal,
    has_explicit_residual: bool,
    check: BrokerBalanceReconciliation,
) -> tuple[Decimal, Decimal, Decimal, Decimal] | None:
    core_cash = evidence.available + evidence.reserved
    pie_in_investments = _embedded_pie_cash(evidence)
    broker_counted_pies = evidence.in_pies > 0 and not pie_in_investments
    std_cash = core_cash + evidence.in_pies if broker_counted_pies else core_cash
    std_invested = evidence.investments
    reclass_cash = std_cash + pie_in_investments
    reclass_invested = evidence.investments - pie_in_investments

    if _row_matches_snapshot_decimals(
        observed_cash_dec,
        observed_invested_dec,
        observed_total_dec,
        std_cash,
        std_invested,
        evidence.total,
    ):
        matched_check = reconcile_broker_components(std_cash, std_invested, evidence.total)
        if matched_check.within_tolerance:
            return (std_cash, std_invested, evidence.total, matched_check.residual_gbp)

    if pie_in_investments > 0 and _row_matches_snapshot_decimals(
        observed_cash_dec,
        observed_invested_dec,
        observed_total_dec,
        reclass_cash,
        reclass_invested,
        evidence.total,
    ):
        matched_check = reconcile_broker_components(reclass_cash, reclass_invested, evidence.total)
        if matched_check.within_tolerance:
            return (reclass_cash, reclass_invested, evidence.total, matched_check.residual_gbp)

    if not has_explicit_residual:
        if evidence.in_pies > 0 and not broker_counted_pies:
            double_counted_cash = core_cash + evidence.in_pies
            if _row_matches_snapshot_decimals(
                observed_cash_dec,
                observed_invested_dec,
                observed_total_dec,
                double_counted_cash,
                evidence.investments,
                evidence.total,
            ) or (
                abs(check.residual_gbp) <= Decimal("0.00000002")
                and _row_matches_snapshot_decimals(
                    observed_cash_dec,
                    observed_invested_dec,
                    observed_total_dec,
                    double_counted_cash,
                    evidence.investments,
                    double_counted_cash + evidence.investments,
                )
            ):
                matched_check = reconcile_broker_components(
                    core_cash, evidence.investments, evidence.total
                )
                if matched_check.within_tolerance:
                    return (
                        core_cash,
                        evidence.investments,
                        evidence.total,
                        matched_check.residual_gbp,
                    )

        if abs(check.residual_gbp) <= Decimal("0.00000002"):
            candidate_pairs: list[tuple[Decimal, Decimal]] = [(std_cash, std_invested)]
            if pie_in_investments > 0:
                candidate_pairs.append((reclass_cash, reclass_invested))
            for cand_cash, cand_invested in candidate_pairs:
                if _row_matches_snapshot_decimals(
                    observed_cash_dec,
                    observed_invested_dec,
                    observed_total_dec,
                    cand_cash,
                    cand_invested,
                    cand_cash + cand_invested,
                ) or _row_matches_snapshot_decimals(
                    observed_cash_dec,
                    observed_invested_dec,
                    observed_total_dec,
                    evidence.total - cand_invested,
                    cand_invested,
                    evidence.total,
                ):
                    matched_check = reconcile_broker_components(
                        cand_cash, cand_invested, evidence.total
                    )
                    if matched_check.within_tolerance:
                        return (
                            cand_cash,
                            cand_invested,
                            evidence.total,
                            matched_check.residual_gbp,
                        )
    return None


def _match_metrics_evidence(
    evidence: BrokerSnapshotEvidence,
    *,
    observed_cash_dec: Decimal,
    observed_invested_dec: Decimal,
    observed_total_dec: Decimal,
    has_explicit_residual: bool,
    check: BrokerBalanceReconciliation,
) -> tuple[Decimal, Decimal, Decimal, Decimal] | None:
    if _row_matches_snapshot_decimals(
        observed_cash_dec,
        observed_invested_dec,
        observed_total_dec,
        evidence.available,
        evidence.investments,
        evidence.total,
    ):
        matched_check = reconcile_broker_components(
            evidence.available, evidence.investments, evidence.total
        )
        if matched_check.within_tolerance:
            return (
                evidence.available,
                evidence.investments,
                evidence.total,
                matched_check.residual_gbp,
            )

    if (
        not has_explicit_residual
        and abs(check.residual_gbp) <= Decimal("0.00000002")
        and _row_matches_snapshot_decimals(
            observed_cash_dec,
            observed_invested_dec,
            observed_total_dec,
            evidence.available,
            evidence.investments,
            evidence.available + evidence.investments,
        )
    ):
        matched_check = reconcile_broker_components(
            evidence.available, evidence.investments, evidence.total
        )
        if matched_check.within_tolerance:
            return (
                evidence.available,
                evidence.investments,
                evidence.total,
                matched_check.residual_gbp,
            )
    return None


def _collect_evidence_resolutions(
    candidates: Iterable[BrokerSnapshotEvidence | Mapping[str, Any]],
    *,
    observed_at: pd.Timestamp | None,
    observed_cash_dec: Decimal,
    observed_invested_dec: Decimal,
    observed_total_dec: Decimal,
    has_explicit_residual: bool,
    check: BrokerBalanceReconciliation,
) -> tuple[
    set[tuple[Decimal, Decimal, Decimal, Decimal]],
    set[tuple[Decimal, Decimal, Decimal, Decimal]],
]:
    if observed_at is None:
        return set(), set()
    raw_resolutions: set[tuple[Decimal, Decimal, Decimal, Decimal]] = set()
    metrics_resolutions: set[tuple[Decimal, Decimal, Decimal, Decimal]] = set()
    seen_evidence: set[BrokerSnapshotEvidence] = set()
    for raw_payload in candidates:
        evidence = (
            raw_payload
            if isinstance(raw_payload, BrokerSnapshotEvidence)
            else parse_broker_snapshot_evidence(raw_payload)
        )
        if evidence is None or evidence.fetched_at != observed_at:
            continue
        if evidence in seen_evidence:
            continue
        seen_evidence.add(evidence)
        if evidence.kind == "raw":
            matched = _match_raw_evidence(
                evidence,
                observed_cash_dec=observed_cash_dec,
                observed_invested_dec=observed_invested_dec,
                observed_total_dec=observed_total_dec,
                has_explicit_residual=has_explicit_residual,
                check=check,
            )
            if matched is not None:
                raw_resolutions.add(matched)
        else:
            matched = _match_metrics_evidence(
                evidence,
                observed_cash_dec=observed_cash_dec,
                observed_invested_dec=observed_invested_dec,
                observed_total_dec=observed_total_dec,
                has_explicit_residual=has_explicit_residual,
                check=check,
            )
            if matched is not None:
                metrics_resolutions.add(matched)
    return raw_resolutions, metrics_resolutions


@dataclass(frozen=True, slots=True)
class _ParsedPriorNativeRow:
    day: pd.Timestamp
    observed_at: pd.Timestamp | None
    observed_at_raw: str | None
    cash_dec: Decimal
    invested_dec: Decimal
    total_dec: Decimal
    has_explicit_residual: bool
    check: BrokerBalanceReconciliation


def _default_prior_native_resolution(
    item: _ParsedPriorNativeRow,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    if not item.check.within_tolerance:
        raise HistoricalNavError("previous broker valuation does not reconcile")
    return (
        item.cash_dec,
        item.invested_dec,
        item.total_dec,
        item.check.residual_gbp,
    )


def _is_tiered_observations(broker_observations: BrokerObservations | None) -> bool:
    return (
        broker_observations is not None
        and hasattr(broker_observations, "local_observations")
        and hasattr(broker_observations, "prepare_fallback")
        and hasattr(broker_observations, "fallback_raw_observations")
        and hasattr(broker_observations, "fallback_metrics_observations")
    )


def _resolve_prior_native_rows(
    parsed_rows: Sequence[_ParsedPriorNativeRow],
    broker_observations: BrokerObservations | None,
) -> list[tuple[Decimal, Decimal, Decimal, Decimal]]:
    resolved: list[tuple[Decimal, Decimal, Decimal, Decimal] | None] = [None] * len(parsed_rows)
    if _is_tiered_observations(broker_observations):
        lookup = broker_observations  # type: ignore[assignment]
        fallback_indices: list[int] = []
        local_raw_by_idx: dict[int, set[tuple[Decimal, Decimal, Decimal, Decimal]]] = {}
        for idx, item in enumerate(parsed_rows):
            if item.observed_at is None or (
                item.check.within_tolerance and item.has_explicit_residual
            ):
                resolved[idx] = _default_prior_native_resolution(item)
                continue
            local_raw, _ = _collect_evidence_resolutions(
                lookup.local_observations(item.day.date(), item.observed_at_raw),
                observed_at=item.observed_at,
                observed_cash_dec=item.cash_dec,
                observed_invested_dec=item.invested_dec,
                observed_total_dec=item.total_dec,
                has_explicit_residual=item.has_explicit_residual,
                check=item.check,
            )
            default_resolution = (
                (item.cash_dec, item.invested_dec, item.total_dec, item.check.residual_gbp)
                if item.check.within_tolerance
                else None
            )
            if len(local_raw) > 1:
                resolved[idx] = _default_prior_native_resolution(item)
            elif (
                len(local_raw) == 1
                and default_resolution is not None
                and next(iter(local_raw)) == default_resolution
            ):
                resolved[idx] = default_resolution
            else:
                local_raw_by_idx[idx] = local_raw
                fallback_indices.append(idx)

        if fallback_indices:
            lookup.prepare_fallback(
                frozenset(parsed_rows[idx].day.date() for idx in fallback_indices)
            )
            for idx in fallback_indices:
                item = parsed_rows[idx]
                fb_raw, _ = _collect_evidence_resolutions(
                    lookup.fallback_raw_observations(item.day.date(), item.observed_at_raw),
                    observed_at=item.observed_at,
                    observed_cash_dec=item.cash_dec,
                    observed_invested_dec=item.invested_dec,
                    observed_total_dec=item.total_dec,
                    has_explicit_residual=item.has_explicit_residual,
                    check=item.check,
                )
                merged_raw = local_raw_by_idx[idx] | fb_raw
                if merged_raw:
                    resolved[idx] = (
                        next(iter(merged_raw))
                        if len(merged_raw) == 1
                        else _default_prior_native_resolution(item)
                    )
                    continue
                _, fb_metrics = _collect_evidence_resolutions(
                    lookup.fallback_metrics_observations(item.day.date(), item.observed_at_raw),
                    observed_at=item.observed_at,
                    observed_cash_dec=item.cash_dec,
                    observed_invested_dec=item.invested_dec,
                    observed_total_dec=item.total_dec,
                    has_explicit_residual=item.has_explicit_residual,
                    check=item.check,
                )
                resolved[idx] = (
                    next(iter(fb_metrics))
                    if len(fb_metrics) == 1
                    else _default_prior_native_resolution(item)
                )
        return [entry for entry in resolved if entry is not None]

    for idx, item in enumerate(parsed_rows):
        needs_lookup = (
            broker_observations is not None
            and item.observed_at is not None
            and (not item.check.within_tolerance or not item.has_explicit_residual)
        )
        if needs_lookup:
            raw_candidates = (
                broker_observations(item.day.date(), item.observed_at_raw)
                if callable(broker_observations)
                else broker_observations
            )
            raw_res, metrics_res = _collect_evidence_resolutions(
                raw_candidates or (),
                observed_at=item.observed_at,
                observed_cash_dec=item.cash_dec,
                observed_invested_dec=item.invested_dec,
                observed_total_dec=item.total_dec,
                has_explicit_residual=item.has_explicit_residual,
                check=item.check,
            )
            if raw_res:
                if len(raw_res) == 1:
                    resolved[idx] = next(iter(raw_res))
                    continue
            elif len(metrics_res) == 1:
                resolved[idx] = next(iter(metrics_res))
                continue
        resolved[idx] = _default_prior_native_resolution(item)
    return [entry for entry in resolved if entry is not None]


class HistoricalListingCache:
    """Disposable Yahoo symbol hints, scoped to one workspace."""

    max_age_seconds = 7 * 24 * 3600

    def __init__(self, directory: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.directory = directory
        self.clock = clock

    def path(self, isin: str, currency: str, candidates: tuple[str, ...]) -> Path:
        key = json.dumps((isin, currency, candidates)).encode()
        return self.directory / (hashlib.sha256(key).hexdigest() + ".json")

    def get(self, path: Path) -> str | None:
        try:
            if path.is_symlink():
                return None
            cached = json.loads(path.read_bytes())
            if 0 <= self.clock() - cached["confirmed_at"] < self.max_age_seconds:
                symbol = cached["symbol"]
                return symbol if isinstance(symbol, str) else None
        except (OSError, KeyError, ValueError, TypeError):
            pass
        return None

    def discard(self, path: Path) -> None:
        with suppress(OSError):
            path.unlink(missing_ok=True)

    def put(self, path: Path, symbol: str) -> None:
        with suppress(OSError, ValueError):
            atomic_bytes(
                path,
                json.dumps({"symbol": symbol, "confirmed_at": self.clock()}).encode(),
            )


@dataclass(frozen=True)
class ReconstructionResult:
    """Serialized historical NAV and its auditable reconstruction metadata."""

    content: bytes
    observations: int
    first_date: str
    last_date: str
    symbols: dict[str, str]
    trade_only_symbols: list[str]
    terminal_value_gap_gbp: float | None
    terminal_cash_gap_gbp: float | None
    broker_anchor_cash_adjustment_gbp: float | None
    performance_eligible: bool
    valuation_timing_verified: bool
    cash_flows: AccountCashFlowHistory
    securities: AccountSecurityPnl
    terminal_broker_residual_gbp: float = 0.0
    positions_verified: bool = True
    has_unmapped_actions: bool = False
    fx_warning: str | None = None
    stale_prices: tuple[str, ...] = ()


@dataclass(frozen=True)
class SupplementalCashEvent:
    """One cash event present in the API sidecar but absent from the CSV."""

    timestamp: pd.Timestamp
    amount: float
    currency: str
    external_flow: bool
    withdrawal: bool = False


SettlementFX = tuple[float, pd.Timestamp | None, str]


@dataclass(frozen=True)
class LedgerEvent:
    """The same timestamped economics for daily and intraday valuation."""

    timestamp: pd.Timestamp
    identity: str | None
    quantity: float
    currency: str
    cash: float
    external: bool
    fill_side: Literal["buy", "sell"] | None = None
    fill_ticker: str | None = None
    settlement: SettlementFX | None = None
    withdrawal: bool = False
    unmapped: bool = False


def _balanced_split(legs: pd.DataFrame) -> bool:
    if set(legs["Action"].str.strip().str.lower()) != SPLIT_ACTIONS:
        return False
    first, second = legs.to_dict("records")
    for field in ("Currency (Total)", "Currency (Price / share)"):
        currency = normalized_currency(first.get(field))
        if not _identifier(currency) or currency != normalized_currency(second.get(field)):
            return False
    if first["TotalN"] <= 0 or first["TotalN"] != second["TotalN"]:
        return False
    for leg in (first, second):
        if not all(math.isfinite(leg[k]) and leg[k] > 0 for k in ("Shares", "PriceN")):
            return False
        if any(
            key != "Price / share"
            and _is_monetary_column(key)
            and pd.notna(value)
            and _has_nonzero_amount(value)
            for key, value in leg.items()
        ):
            return False
    return (first["Shares"] - second["Shares"]) * (first["PriceN"] - second["PriceN"]) < 0


def ledger_events(
    transactions: pd.DataFrame, supplemental: list[SupplementalCashEvent]
) -> list[LedgerEvent]:
    events = []
    splits: dict[tuple[pd.Timestamp, str], list[int]] = defaultdict(list)
    for index, row in enumerate(transactions.itertuples(index=False)):
        action = str(row.Action).strip().lower()
        amount = float(row.TotalN)
        if not math.isfinite(amount):
            raise HistoricalNavError("non-finite ledger cash amount")
        side = trade_side(action)
        split = action in SPLIT_ACTIONS
        if split and row.SecurityIdentity:
            splits[row.Time, row.SecurityIdentity].append(index)
        quantity = 0.0
        if pd.notna(row.Shares):
            if side == "buy" or action == "stock split open":
                quantity = float(row.Shares)
            elif side == "sell" or action == "stock split close":
                quantity = -float(row.Shares)
        cash = -amount if side == "buy" else 0.0 if split else amount
        events.append(
            LedgerEvent(
                timestamp=row.Time,
                identity=row.SecurityIdentity,
                quantity=quantity,
                currency=str(row.TotalCurrency),
                cash=cash,
                external=action in EXTERNAL_FLOW_ACTIONS,
                fill_side=side,
                unmapped=amount != 0 if split else side is None and action not in CASH_ACTIONS,
                fill_ticker=_identifier(row.Ticker) or None,
                settlement=getattr(row, "SettlementFX", None),
                withdrawal=action == "withdrawal" and cash < 0,
            )
        )
    for indices in splits.values():
        if len(indices) == 2 and _balanced_split(transactions.iloc[indices]):
            for index in indices:
                events[index] = replace(events[index], unmapped=False)
    events.extend(
        LedgerEvent(
            timestamp=event.timestamp,
            identity=None,
            quantity=0.0,
            currency=event.currency,
            cash=event.amount,
            external=event.external_flow,
            withdrawal=event.withdrawal,
        )
        for event in supplemental
    )
    return sorted(events, key=lambda event: event.timestamp)


def _snapshot_cash(mark: BrokerSnapshotEvidence) -> tuple[float, float] | None:
    embedded = _embedded_pie_cash(mark)
    cash = mark.available + mark.reserved + max(mark.in_pies, Decimal("0")) - embedded
    if not reconcile_broker_components(cash, mark.investments, mark.total).within_tolerance:
        return None
    return (
        float(mark.total - mark.investments + embedded),
        float(broker_balance_tolerance(mark.total)),
    )


def _cash_marks(lookup: Callable[[date, str | None], Iterable[BrokerSnapshotEvidence]]):
    cache: dict[date, list[tuple[pd.Timestamp, tuple[float, float]]]] = {}

    def marks(day: date) -> list[tuple[pd.Timestamp, tuple[float, float]]]:
        if day not in cache:
            readable = ((mark.fetched_at, _snapshot_cash(mark)) for mark in lookup(day, None))
            cache[day] = sorted(
                ((stamp, cash) for stamp, cash in readable if cash is not None), reverse=True
            )
        return cache[day]

    return marks


def _deduction_time(
    others: Sequence[LedgerEvent],
    marks: Callable[[date], list[tuple[pd.Timestamp, tuple[float, float]]]],
    amount: float,
    before: pd.Timestamp,
    *,
    needs_prior: bool = False,
) -> pd.Timestamp | None:
    times = [item.timestamp for item in others]
    sterling = list(
        accumulate((item.cash if item.currency == "GBP" else 0.0 for item in others), initial=0.0)
    )
    foreign = [
        list(
            accumulate(
                (item.cash if item.currency == code else 0.0 for item in others), initial=0.0
            )
        )
        for code in {item.currency for item in others} - {"GBP"}
    ]
    tolerance = CASH_RECONCILIATION_TOLERANCE_GBP + 1e-9
    deducted: pd.Timestamp | None = None
    held: pd.Timestamp | None = None
    first_drop_matches = True
    for age in range(PENDING_WITHDRAWAL_DAYS + 1):
        for stamp, (cash, rounding) in marks((before - pd.Timedelta(days=age)).date()):
            if stamp >= before:
                continue
            index = bisect_right(times, stamp)
            if any(abs(balances[index]) >= 0.005 for balances in foreign):
                continue
            gap = cash - sterling[index]
            if abs(gap) <= tolerance:
                held = stamp
                break
            matches = abs(gap - amount) <= rounding + 1e-9
            if abs(gap - amount) <= tolerance:
                deducted = stamp
            elif needs_prior and not matches:
                return None
            if abs(gap) > rounding + 1e-9:
                first_drop_matches = matches
        if held is not None:
            break
    if deducted is None or (needs_prior and held is None):
        return None
    if held is None:
        return deducted
    if not first_drop_matches:
        return None
    index = bisect_right(times, deducted)
    latest_entry = times[index - 1] if index else held
    return min(deducted, max(held + pd.Timedelta(seconds=1), latest_entry))


def _pending_outflow(
    events: Sequence[LedgerEvent],
    marks: Callable[[date], list[tuple[pd.Timestamp, float]]],
    account: Mapping[str, Any],
) -> LedgerEvent | None:
    try:
        broker_cash = parse_broker_decimal(account["cash_gbp"], field="cash_gbp")
        total = parse_broker_decimal(account["total_value_gbp"], field="total_value_gbp")
        observed = pd.Timestamp(str(account["fetched_at"])).tz_convert("UTC")
    except (KeyError, TypeError, ValueError):
        return None
    replayed = sum(
        (
            parse_broker_decimal(event.cash, field="ledger cash")
            for event in events
            if event.currency == "GBP"
        ),
        Decimal("0"),
    )
    gap = (broker_cash - replayed).quantize(Decimal("0.01"))
    if -gap <= broker_balance_tolerance(total):
        return None
    moment = _deduction_time(
        sorted(events, key=lambda event: event.timestamp),
        marks,
        float(gap),
        observed + pd.Timedelta(seconds=1),
        needs_prior=True,
    )
    if moment is None:
        return None
    return LedgerEvent(
        timestamp=moment,
        identity=None,
        quantity=0.0,
        currency="GBP",
        cash=float(gap),
        external=True,
    )


def date_withdrawals_by_broker_cash(
    events: Sequence[LedgerEvent],
    broker_observations: BrokerObservations | None,
    account: Mapping[str, Any] | None = None,
) -> list[LedgerEvent]:
    """Date each withdrawal by when the broker's cash dropped.

    Trading 212 deducts a withdrawal when it is requested and writes the ledger
    row when it is paid out, which can be days later. The ledger time alone books
    a loss on the first date and an equal gain on the second. A withdrawal moves
    only when a broker snapshot before its ledger row holds exactly the replayed
    sterling cash less that amount while no other currency holds cash. Otherwise
    it keeps the ledger time.

    Until the ledger row arrives, the account's cash sits below the replayed
    cash. When snapshots show that whole shortfall leaving in one step within
    the last ten days, it is booked as an outflow at that step, so returns are
    not suspended. The ledger row later replaces it at the same moment.
    """

    lookup = getattr(broker_observations, "local_observations", None)
    if lookup is None:
        return list(events)
    marks = _cash_marks(lookup)
    dated = sorted(events, key=lambda event: event.timestamp)
    waiting = [
        index for index, event in enumerate(dated) if event.withdrawal and event.currency == "GBP"
    ]
    moved = True
    while moved:
        moved = False
        for index in list(waiting):
            event = dated[index]
            others = sorted(
                (item for position, item in enumerate(dated) if position != index),
                key=lambda item: item.timestamp,
            )
            moment = _deduction_time(others, marks, event.cash, event.timestamp)
            if moment is not None:
                dated[index] = replace(event, timestamp=moment)
                waiting.remove(index)
                moved = True
    pending = _pending_outflow(dated, marks, account) if account is not None else None
    if pending is not None:
        dated.append(pending)
    return sorted(dated, key=lambda event: event.timestamp)


def _business_date(value: pd.Timestamp) -> pd.Timestamp:
    day = value.tz_convert("UTC").tz_localize(None).normalize()
    return pd.offsets.BDay().rollback(day)


def _identifier(value: object) -> str:
    if value is None or pd.isna(value):
        return ""
    text = str(value).strip().upper()
    return "" if text in {"", "NAN", "<NA>"} else text


def _identity(row: Mapping[str, Any]) -> str | None:
    isin = _identifier(row.get("ISIN"))
    ticker = _identifier(row.get("Ticker"))
    if isin:
        return f"isin:{isin}"
    return f"ticker:{ticker}" if ticker else None


def _position_identity(position: Mapping[str, Any]) -> str | None:
    isin = _identifier(position.get("isin"))
    ticker = _identifier(position.get("ticker"))
    if isin:
        return f"isin:{isin}"
    return f"ticker:{ticker}" if ticker else None


def _nominal_close(frame: pd.DataFrame) -> pd.Series:
    return _nominal_marks(frame)[0]


def _nominal_marks(frame: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    close = pd.to_numeric(frame["Close"], errors="coerce")
    close = close.where(np.isfinite(close) & (close > 0))
    splits = pd.to_numeric(
        frame.get("Stock Splits", pd.Series(0.0, index=frame.index)),
        errors="coerce",
    ).fillna(0.0)
    factors = splits.where(splits != 0, 1.0)
    future = factors.shift(-1, fill_value=1.0).iloc[::-1].cumprod().iloc[::-1]
    nominal = close * future
    nominal.index = pd.to_datetime(frame.index).tz_localize(None).normalize()
    observed = nominal[np.isfinite(nominal) & (nominal > 0)]
    missing_split = close.isna() & splits.gt(0)
    if not missing_split.any():
        return observed, observed
    carried = (close.ffill() * future).where(missing_split)
    carried.index = nominal.index
    carried = carried[np.isfinite(carried) & (carried > 0)]
    return observed, pd.concat([observed, carried]).sort_index()


def _trade_columns(transactions: pd.DataFrame) -> pd.DataFrame:
    result = transactions.copy()
    result["BusinessDate"] = result["Time"].map(_business_date)
    result["TradePrice"] = pd.to_numeric(result.get("Price / share"), errors="coerce")
    result.loc[result["Action"].map(trade_side).isna(), "TradePrice"] = np.nan
    result["TradeFX"] = pd.to_numeric(result.get("Exchange rate"), errors="coerce")
    result["TradeCurrency"] = (
        result.get("Currency (Price / share)", pd.Series("", index=result.index))
        .fillna("")
        .map(normalized_currency)
    )
    total_currency = result.get("Currency (Total)", pd.Series("GBP", index=result.index))
    fee_currency = result.get(
        "Currency (Currency conversion fee)",
        pd.Series("", index=result.index),
    )
    result["TotalCurrency"] = (
        total_currency.fillna(fee_currency).fillna("GBP").astype(str).str.strip().str.upper()
    )
    result.loc[result["TotalCurrency"].isin({"", "NAN", "<NA>"}), "TotalCurrency"] = "GBP"
    result["SecurityIdentity"] = result.apply(_identity, axis=1)
    return result


_MONETARY_SUFFIXES = frozenset(
    {"fee", "fees", "tax", "taxes", "duty", "charge", "charges", "amount"}
)
_MONETARY_EXACT = frozenset({"result", "price / share"})
_FULL_LEDGER_COLUMNS = frozenset({"Action", "Time (UTC)", "Ticker", "No. of shares", "Total"})


def _is_monetary_column(name: str) -> bool:
    clean = name.strip().lower()
    if clean in _MONETARY_EXACT:
        return True
    base = clean.split("(", 1)[0].strip()
    words = base.replace("_", " ").replace("-", " ").split()
    return bool(words) and words[-1] in _MONETARY_SUFFIXES


def _has_nonzero_amount(raw: object) -> bool:
    text = "" if raw is None else str(raw).strip()
    if not text:
        return False
    try:
        parsed = Decimal(text.replace(",", ""))
    except InvalidOperation:
        return True
    return not parsed.is_finite() or parsed != 0


def _check_cash_only_currencies(
    values: Iterable[object],
    extra_invalid: Iterable[str] = (),
    account_currency: str = "GBP",
) -> None:
    invalid = set(extra_invalid)
    for value in values:
        raw = "" if value is None else (value if isinstance(value, str) else repr(value))
        if raw != account_currency:
            invalid.add(raw if raw.strip() else "<empty>")
    if invalid:
        raise HistoricalNavError(
            f"cash-only historical NAV only supports {account_currency} account-currency "
            f"cash rows; found {', '.join(sorted(invalid))}",
            code="account.nav_cash_only_foreign_currency_unsupported",
        )


def validate_cash_only_csv_currencies(
    export_paths: Path | Iterable[Path],
    *,
    account_currency: str = "GBP",
    force: bool = False,
) -> bool:
    paths = (
        (Path(export_paths),)
        if isinstance(export_paths, (Path, str))
        else tuple(Path(path) for path in export_paths)
    )
    values: list[object] = []
    extra: set[str] = set()
    row_count = 0
    try:
        for path in paths:
            with path.open(newline="", encoding="utf-8-sig") as handle:
                reader = csv.DictReader(handle)
                fields = set(reader.fieldnames or ())
                if not force and not (
                    fields >= _FULL_LEDGER_COLUMNS or fields >= CASH_EXPORT_COLUMNS
                ):
                    return False
                ccy_cols = {
                    c: c[10:-1]
                    for c in fields
                    if c.startswith("Currency (") and c.endswith(")") and c != "Currency (Total)"
                }
                unpaired = [
                    c
                    for c in fields - {"Total", "Currency (Total)"} - set(ccy_cols)
                    if f"Currency ({c})" not in ccy_cols and _is_monetary_column(c)
                ]
                for row in reader:
                    if None in row or any(value is None for value in row.values()):
                        if not force:
                            return False
                        continue
                    row_count += 1
                    if not force and (
                        _identifier(row.get("ISIN"))
                        or _identifier(row.get("Ticker"))
                        or str(row.get("Action") or "").strip().lower() not in CASH_ONLY_ACTIONS
                    ):
                        return False
                    if "Currency (Total)" in fields:
                        values.append(row.get("Currency (Total)"))
                    else:
                        extra.add("<missing Currency (Total)>")
                    values.extend(
                        row.get(ccy_col)
                        for ccy_col, target in ccy_cols.items()
                        if target in fields and _has_nonzero_amount(row.get(target))
                    )
                    if any(_has_nonzero_amount(row.get(col)) for col in unpaired):
                        extra.add("<empty>")
    except (OSError, UnicodeError, csv.Error) as exc:
        if force:
            raise HistoricalNavError(f"broker export is unreadable: {exc}") from exc
        return False
    if row_count == 0 and not force:
        return False
    _check_cash_only_currencies(values, extra, account_currency)
    return True


def _supplemental_cash_events(
    path: Path | None,
    transactions: pd.DataFrame,
    *,
    required_currency: str | None = None,
) -> list[SupplementalCashEvent]:
    """Load API cash events genuinely absent from the CSV export.

    The generated CSV omits both legs of wallet currency conversions while the
    cash endpoint exposes them as a same-timestamp DEPOSIT/WITHDRAW pair.  Those
    legs change native wallet balances but are *not* external capital flows.
    Other deposits, withdrawals and account transfers remain external flows.
    Events already present in the CSV are reconciled by immutable reference or,
    for legacy exports, by date/currency/amount before anything is replayed.
    """

    if path is None:
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HistoricalNavError("cash transaction sidecar is invalid") from exc
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise HistoricalNavError("cash transaction sidecar has no items")
    if required_currency is not None:
        raw_values = [item.get("currency") for item in items if isinstance(item, dict)]
        extra = {"<invalid>"} if len(raw_values) != len(items) else set()
        raw_by_ref = payload.get("reference_currencies")
        if isinstance(raw_by_ref, dict) and all(isinstance(v, list) for v in raw_by_ref.values()):
            raw_values.extend(v for vals in raw_by_ref.values() for v in vals)
        elif raw_by_ref is not None:
            extra.add("<invalid>")
        _check_cash_only_currencies(raw_values, extra, required_currency)
    api_events: dict[int, dict[str, Any]] = {}
    by_reference: dict[str, list[int]] = defaultdict(list)
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        event_type = str(item.get("type") or "").strip().upper()
        if event_type not in {
            "DEPOSIT",
            "FEE",
            "INTEREST_ON_FREE_CASH",
            "TRANSFER",
            "WITHDRAW",
        }:
            continue
        try:
            timestamp = pd.Timestamp(str(item["dateTime"]))
            amount = float(item["amount"])
        except (KeyError, TypeError, ValueError) as exc:
            raise HistoricalNavError("wallet cash event has invalid date or amount") from exc
        currency = _identifier(item.get("currency"))
        if not currency:
            raise HistoricalNavError("wallet cash event has no currency")
        api_events[index] = {
            "type": event_type,
            "timestamp": timestamp,
            "amount": amount,
            "currency": currency,
        }
        if reference := _identifier(item.get("reference")):
            by_reference[reference].append(index)

    by_second: dict[tuple[pd.Timestamp, str, int, bool], list[pd.Timestamp]] = defaultdict(list)
    for row in transactions.itertuples(index=False):
        if matches := by_reference.get(_identifier(getattr(row, "ID", None))):
            del api_events[matches.pop()]
            continue
        external = str(row.Action).strip().lower() in EXTERNAL_FLOW_ACTIONS
        signature = (
            row.Time.floor("s"),
            str(row.TotalCurrency),
            round(float(row.TotalN) * 100),
            external,
        )
        by_second[signature].append(row.BusinessDate)

    wallet_legs: dict[pd.Timestamp, list[int]] = defaultdict(list)
    for index, event in api_events.items():
        if event["type"] in {"DEPOSIT", "WITHDRAW"}:
            wallet_legs[event["timestamp"]].append(index)

    conversion_legs: set[int] = set()
    for legs in wallet_legs.values():
        if len(legs) == 2:
            left, right = (api_events[index] for index in legs)
            if left["type"] != right["type"] and left["currency"] != right["currency"]:
                conversion_legs.update(legs)

    for index in list(api_events):
        if index in conversion_legs:
            continue
        event = api_events[index]
        signature = (
            event["timestamp"].floor("s"),
            event["currency"],
            round(event["amount"] * 100),
            event["type"] in EXTERNAL_CASH_TYPES,
        )
        if rows := by_second.get(signature):
            rows.pop()
            del api_events[index]

    by_day = Counter(
        (day, currency, pennies)
        for (_, currency, pennies, external), days in by_second.items()
        if external
        for day in days
    )
    result: list[SupplementalCashEvent] = []
    for index, event in api_events.items():
        is_external = event["type"] in EXTERNAL_CASH_TYPES and index not in conversion_legs
        if is_external:
            key = (
                _business_date(event["timestamp"]),
                event["currency"],
                round(event["amount"] * 100),
            )
            if by_day[key]:
                by_day[key] -= 1
                continue
        result.append(
            SupplementalCashEvent(
                timestamp=event["timestamp"],
                amount=event["amount"],
                currency=event["currency"],
                external_flow=is_external,
                withdrawal=is_external and event["type"] == "WITHDRAW" and event["amount"] < 0,
            )
        )
    return result


def _current_position_map(positions: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for position in positions:
        identity = _position_identity(position)
        if identity:
            result[identity] = position
    return result


def _security_labels(transactions: pd.DataFrame) -> dict[str, tuple[str, str]]:
    result: dict[str, tuple[str, str]] = {}
    for identity, rows in transactions.dropna(subset=["SecurityIdentity"]).groupby(
        "SecurityIdentity"
    ):
        tickers = [ticker for value in rows["Ticker"] if (ticker := _identifier(value))]
        names = rows["Name"].dropna() if "Name" in rows else []
        ticker = tickers[-1] if tickers else str(identity).partition(":")[2]
        result[str(identity)] = (ticker, str(list(names)[-1]) if len(names) else ticker)
    return result


def _candidate_symbols(
    ticker: str,
    currency: str,
    *,
    isin: str | None = None,
) -> tuple[str, ...]:
    candidates = list(historical_listing_symbols(isin))
    alias = YAHOO_SYMBOL_ALIASES.get(ticker)
    if alias:
        candidates.append(alias)
    venue_suffixes = {
        ".L",
        *(suffix for suffixes in YAHOO_VENUE_SUFFIXES_BY_CURRENCY.values() for suffix in suffixes),
    }
    if any(ticker.endswith(suffix) for suffix in venue_suffixes):
        candidates.append(ticker)
        return tuple(dict.fromkeys(item for item in candidates if item))
    if currency in {"GBP", "GBX"}:
        candidates.extend([f"{ticker}.L", ticker])
    else:
        candidates.append(ticker)
        candidates.extend(
            f"{ticker}{suffix}" for suffix in YAHOO_VENUE_SUFFIXES_BY_CURRENCY.get(currency, ())
        )
        candidates.append(f"{ticker}.L")
    return tuple(dict.fromkeys(item for item in candidates if item))


def _candidate_symbols_from_ledger(
    ticker: str,
    currency: str,
    *,
    isin: str | None,
    rows: pd.DataFrame,
) -> tuple[str, ...]:
    """Return provider candidates from the live ticker and verified ledger history.

    Broker position endpoints can retain an obsolete display ticker after an
    exchange rename while later transaction exports already use the current
    ticker. Every resulting provider symbol is still accepted only after the
    normal broker-trade price reconciliation.
    """

    ledger_tickers = [ticker]
    ledger_tickers.extend(
        _identifier(value) for value in rows.get("Ticker", pd.Series(dtype=object))
    )
    candidates = [
        symbol
        for ledger_ticker in dict.fromkeys(item for item in ledger_tickers if item)
        for symbol in _candidate_symbols(ledger_ticker, currency, isin=isin)
    ]
    return tuple(dict.fromkeys(candidates))


def _observed_trade_gbp(rows: pd.DataFrame) -> pd.Series:
    shares = pd.to_numeric(rows["Shares"], errors="coerce").abs()
    per_share = pd.to_numeric(rows["TotalN"], errors="coerce").abs() / shares
    if "SettlementFX" in rows:
        return per_share / rows["SettlementFX"].map(lambda fx: fx[0] if fx else 1.0).astype(float)
    return per_share.where(rows["TotalCurrency"].eq("GBP"))


def _fx_closes(frame: pd.DataFrame) -> pd.Series:
    if frame.empty or "Close" not in frame:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    rates = pd.to_numeric(frame["Close"], errors="coerce")
    rates.index = pd.to_datetime(rates.index).tz_localize(None).normalize()
    rates = rates[(rates > 0) & np.isfinite(rates)].sort_index()
    return rates[~rates.index.duplicated(keep="last")]


def _daily_rates(rates: pd.Series, days: pd.DatetimeIndex) -> pd.Series:
    return rates.reindex(days, method="ffill", tolerance=MAX_FX_AGE)


def _event_rate(rates: pd.Series, timestamp: pd.Timestamp) -> SettlementFX:
    day = timestamp.tz_convert("UTC").tz_localize(None).normalize()
    index = rates.index.searchsorted(day) - 1
    if index < 0:
        return np.nan, None, "event"
    quote_day = rates.index[index]
    rate = float(rates.iloc[index]) if day - quote_day <= MAX_FX_AGE else np.nan
    return rate, quote_day, "event"


def _settlement_fx(transactions: pd.DataFrame, quotes: Mapping[str, pd.Series]) -> None:
    transactions["SettlementFX"] = None
    for i, row in transactions.loc[transactions["TotalCurrency"] != "GBP"].iterrows():
        code = row["TotalCurrency"]
        broker_rate = _broker_gbp_rate(row, code)
        if broker_rate:
            fx = float(broker_rate), row["Time"], "broker"
        elif code in quotes:
            fx = _event_rate(quotes[code], row["Time"])
        else:
            fx = np.nan, None, "event"
        transactions.at[i, "SettlementFX"] = fx


def _cash_fx_series(
    currencies: set[str],
    start_day: pd.Timestamp,
    end_day: pd.Timestamp,
    history_loader: HistoryLoader,
) -> dict[str, pd.Series]:
    result = {}
    for currency in ["USD", *sorted(currencies - {"GBP", "USD"})]:
        if currency == "GBX":
            raise HistoricalNavError("GBX is not a valid wallet cash currency")
        symbol = f"GBP{currency}=X"
        try:
            frame = history_loader(
                symbol,
                (start_day - pd.Timedelta(days=14)).date(),
                end_day.date(),
            )
        except Exception as exc:
            if _is_control_or_queue_error(exc) or isinstance(exc, HistoricalNavError):
                raise
            raise HistoricalNavError(f"GBP{currency} history is unavailable") from exc
        rates = _fx_closes(frame)
        result[currency] = rates[rates.index < end_day]
        if result[currency].empty and (frame.empty or currency in currencies or not rates.empty):
            raise HistoricalNavError(f"GBP{currency} history is unavailable")
    return result


def _event_weight(
    timestamp: pd.Timestamp, interval_start: pd.Timestamp, interval_end: pd.Timestamp
) -> float:
    duration = (interval_end - interval_start).total_seconds()
    if duration <= 0:
        return 0.0
    return max(0.0, min(1.0, (interval_end - timestamp).total_seconds() / duration))


def _resolve_price_series(
    *,
    ticker: str,
    currency: str,
    isin: str | None = None,
    rows: pd.DataFrame,
    start: date,
    end: date,
    gbpusd: pd.Series,
    cash_fx: pd.DataFrame,
    history_loader: HistoryLoader,
    allow_trade_only: bool,
    price_end_day: pd.Timestamp | None = None,
    required_close: pd.Timestamp | None = None,
    listing_cache: HistoricalListingCache | None = None,
) -> tuple[str, pd.Series, date | None]:
    trades = rows[rows["TradePrice"].notna() & rows["Action"].map(trade_side).notna()].copy()
    observed = _observed_trade_gbp(trades)
    failures: list[str] = []
    last_closes: dict[str, date] = {}
    native_fills = "TradeCurrency" in trades and trades["TradeCurrency"].eq(currency).all()

    def evaluate(symbol: str) -> tuple[float, str, pd.Series, bool] | None:
        try:
            observed_closes, nominal = _nominal_marks(history_loader(symbol, start, end))
            if price_end_day is not None:
                observed_closes = observed_closes.loc[:price_end_day]
                nominal = nominal.loc[:price_end_day]
        except Exception as exc:
            if _is_control_or_queue_error(exc):
                raise
            failures.append(f"{symbol}: {type(exc).__name__}")
            return None
        if required_close is not None and required_close not in observed_closes.index:
            failures.append(f"{symbol}: no close on {required_close.date()}")
            return None
        if observed_closes.empty:
            failures.append(f"{symbol}: empty")
            return None
        available = observed_closes.index[observed_closes.index <= pd.Timestamp(end)]
        if not available.empty:
            last_closes[symbol] = available.max().date()
        quote_modes = {"GBP": nominal, "GBX": nominal / 100.0}
        for code in sorted(set(cash_fx.columns) | {"USD"}):
            if code != "GBP":
                rate = cash_fx.get(code, gbpusd)
                quote_modes[code] = nominal.reindex(rate.index, method="ffill") / rate
        best = None
        for mode, converted in quote_modes.items():
            confirmed = False
            native = native_fills and mode == currency
            left = (trades["TradePrice"] if native else observed).to_numpy(dtype=float)
            comparable = np.isfinite(left) & (left > 0)
            if not comparable.any():
                score = 0.0 if mode == currency else 1.0
            else:
                candidate = nominal if native else converted
                right = candidate.reindex(trades["BusinessDate"], method="ffill").to_numpy(
                    dtype=float
                )
                valid = comparable & np.isfinite(right) & (right > 0)
                if not valid.any():
                    continue
                score = float(np.median(np.abs(np.log(left[valid] / right[valid]))))
                confirmed = (
                    valid.sum() == comparable.sum()
                    and observed_closes.index.max() >= trades.loc[valid, "BusinessDate"].max()
                    and score <= math.log(1.10)
                )
            if native and confirmed:
                return score, symbol, converted.rename(mode), True
            if best is None or score < best[0] or (score == best[0] and mode == currency):
                best = (score, symbol, converted.rename(mode), confirmed)
        return best

    candidates = _candidate_symbols_from_ledger(ticker, currency, isin=isin, rows=rows)
    cache_path = None
    cached_symbol = None
    cached = None
    if listing_cache is not None and isin and len(candidates) > 1:
        cache_path = listing_cache.path(isin, currency, candidates)
        cached_symbol = listing_cache.get(cache_path)
        if cached_symbol in candidates:
            cached = evaluate(cached_symbol)
            if cached is None or not cached[3]:
                listing_cache.discard(cache_path)
    if cached is not None and cached[3]:
        best = cached
    else:
        results = (cached if symbol == cached_symbol else evaluate(symbol) for symbol in candidates)
        best = min(
            (result for result in results if result is not None), key=lambda r: r[0], default=None
        )
    if best is None:
        observed_by_day = observed.groupby(trades["BusinessDate"]).median().dropna()
        if observed_by_day.empty or not allow_trade_only:
            raise HistoricalNavError(f"{ticker}: no usable market history ({'; '.join(failures)})")
        return f"broker-trades:{ticker}", observed_by_day, None
    score, symbol, series, confirmed = best
    if score > math.log(1.35):
        observed_by_day = observed.groupby(trades["BusinessDate"]).median().dropna()
        if allow_trade_only and not observed_by_day.empty:
            return f"broker-trades:{ticker}", observed_by_day, None
        raise HistoricalNavError(
            f"{ticker}: market history does not reconcile to broker trade prices"
        )
    if (
        confirmed
        and symbol != cached_symbol
        and listing_cache is not None
        and cache_path is not None
    ):
        listing_cache.put(cache_path, symbol)
    observed_by_day = observed.groupby(trades["BusinessDate"]).median().dropna()
    series = series.reindex(series.index.union(observed_by_day.index)).sort_index()
    series.loc[observed_by_day.index] = series.loc[observed_by_day.index].fillna(observed_by_day)
    return symbol, series, last_closes.get(symbol)


def reconstruct_historical_nav(
    *,
    export_path,
    account: Mapping[str, Any],
    history_loader: HistoryLoader = daily_history,
    cash_transactions_path: Path | None = None,
    previous_nav: bytes | None = None,
    listing_cache: HistoricalListingCache | None = None,
    broker_observations: BrokerObservations | None = None,
) -> ReconstructionResult:
    """Replay one verified account ledger into a broker-anchored daily NAV.

    The broker sync has already proved that the consolidated ledger explains
    every current position.  This function repeats that terminal quantity
    check and refuses to publish partial history, missing held prices, or an
    implausible reconstructed cash balance.
    """

    positions = list(account.get("positions") or [])
    validated_cash_only = (not positions) and validate_cash_only_csv_currencies(export_path)
    try:
        transactions = _trade_columns(load_transactions([export_path]))
    except HistoricalNavError:
        raise
    except (OSError, UnicodeError, csv.Error, ValueError, KeyError, TypeError) as exc:
        raise HistoricalNavError(f"broker export is unreadable: {exc}") from exc
    if transactions.empty:
        raise HistoricalNavError("broker export contains no transactions")
    current_positions = _current_position_map(positions)
    identities = sorted(item for item in transactions["SecurityIdentity"].dropna().unique())
    actions = transactions["Action"].fillna("").astype(str).str.strip().str.lower()
    is_trade = actions.map(trade_side).notna()
    cash_rows = actions.isin(CASH_ONLY_ACTIONS) | (
        ~actions.isin(CASH_ACTIONS | SPLIT_ACTIONS)
        & ~is_trade
        & transactions["Shares"].isna()
        & transactions["PriceN"].isna()
    )
    is_cash_only = not identities and not positions and bool(cash_rows.all())
    if not identities and not is_cash_only:
        raise HistoricalNavError("broker export contains no security identities")

    if is_cash_only and not validated_cash_only:
        validate_cash_only_csv_currencies(export_path, force=True)
    supplemental_events = _supplemental_cash_events(
        cash_transactions_path, transactions, required_currency="GBP" if is_cash_only else None
    )
    start_day = min(
        [transactions["BusinessDate"].min()]
        + [_business_date(event.timestamp) for event in supplemental_events]
    )
    fetched_at = pd.Timestamp(str(account["fetched_at"]).replace("Z", "+00:00"))
    if fetched_at.tzinfo is None:
        raise HistoricalNavError("broker observation time must include its time zone")
    fetched_at = fetched_at.tz_convert("UTC")
    end_day = fetched_at.tz_localize(None).normalize()
    try:
        prior_native_rows = (
            [
                row
                for row in csv.DictReader(io.StringIO(previous_nav.decode("utf-8-sig")))
                if row.get("ValuationSource") == "broker_native"
            ]
            if previous_nav is not None
            else []
        )
        observed_days = [end_day] + [
            pd.Timestamp(row["Date"])
            for row in prior_native_rows
            if start_day <= pd.Timestamp(row["Date"]) <= end_day
        ]
    except (UnicodeError, csv.Error, KeyError, TypeError, ValueError) as exc:
        raise HistoricalNavError(f"previous broker valuation is invalid: {exc}") from exc
    days = (
        pd.bdate_range(start_day, end_day)
        .union(pd.DatetimeIndex(observed_days).unique())
        .sort_values()
    )
    single_valuation = len(days) == 1

    valuation_times = [
        day.tz_localize("UTC") + pd.Timedelta(days=1) - pd.Timedelta(nanoseconds=1) for day in days
    ]
    native_observation_times = {end_day: fetched_at}
    unknown_native_days: set[pd.Timestamp] = set()
    for row in prior_native_rows:
        day = pd.Timestamp(row["Date"])
        if day not in days or day >= end_day:
            continue
        if not row.get("ObservedAt"):
            unknown_native_days.add(day)
            continue
        try:
            observed = pd.Timestamp(row["ObservedAt"])
            if observed.tzinfo is None:
                raise ValueError("observation time must include its time zone")
            observed = observed.tz_convert("UTC")
            if observed.tz_localize(None).normalize() != day:
                raise ValueError("observation time must match its valuation date")
        except ValueError as exc:
            raise HistoricalNavError("previous broker observation time is invalid") from exc
        native_observation_times[day] = observed
    for day, observed in native_observation_times.items():
        valuation_times[days.get_loc(day)] = observed

    wallet_currencies = set(transactions["TotalCurrency"].dropna().astype(str))
    wallet_currencies.update(event.currency for event in supplemental_events)
    valuation_currencies = set(wallet_currencies)
    quotes = {}
    if not is_cash_only:
        fills = transactions[is_trade]
        valuation_currencies.update(
            value
            for value in fills["TradeCurrency"].dropna().astype(str)
            if value and value != "GBX"
        )
        if (fills["TradeCurrency"].eq("") & fills["TradePrice"].notna()).any():
            valuation_currencies.add("USD")
        quotes = _cash_fx_series(valuation_currencies, start_day, end_day, history_loader)
    cash_fx = pd.DataFrame({"GBP": 1.0}, index=days)
    for code, rates in quotes.items():
        cash_fx[code] = _daily_rates(rates, days)
    gbpusd = cash_fx.get("USD", pd.Series(dtype=float))
    _settlement_fx(transactions, quotes)

    events = ledger_events(transactions, supplemental_events)
    if any(event.timestamp > fetched_at for event in events):
        raise HistoricalNavError("broker ledger includes events after the account observation")
    events = date_withdrawals_by_broker_cash(events, broker_observations, account)
    event_indices = [bisect_left(valuation_times, event.timestamp) for event in events]
    if any(index == len(days) for index in event_indices):
        raise HistoricalNavError("ledger event falls outside the reconstructed observations")
    valuation_timing_verified = not any(
        event.external
        and event.timestamp.tz_convert("UTC").tz_localize(None).normalize() in unknown_native_days
        for event in events
    )
    quantity_delta = pd.DataFrame(0.0, index=days, columns=identities)
    for event, index in zip(events, event_indices, strict=True):
        if event.identity and event.quantity:
            quantity_delta.loc[days[index], event.identity] += event.quantity
    quantities = quantity_delta.cumsum().mask(lambda frame: frame.abs() < 1e-7, 0.0)

    for identity, position in current_positions.items():
        actual = float(position.get("quantity") or 0.0)
        reconstructed = float(quantities.get(identity, pd.Series([0.0])).iloc[-1])
        if not math.isclose(actual, reconstructed, abs_tol=1e-6):
            raise HistoricalNavError(
                f"{identity}: terminal quantity {reconstructed} does not match broker {actual}"
            )

    price_gbp = pd.DataFrame(index=days, columns=identities, dtype=float)
    fx_usage = pd.DataFrame(False, index=days, columns=list(quotes))
    symbols: dict[str, str] = {}
    stale_prices: list[str] = []
    trade_only_symbols: list[str] = []
    for identity in identities:
        rows = transactions[transactions["SecurityIdentity"].eq(identity)]
        position = current_positions.get(identity, {})
        held_days = quantities.index[quantities[identity].abs() > 1e-7]
        price_end_day = None
        security_fills = rows.loc[is_trade]
        if identity not in current_positions:
            if held_days.empty and security_fills.empty:
                continue
            trade_days = security_fills["BusinessDate"].dropna()
            observed_end_days = [
                value
                for value in (
                    held_days.max() if not held_days.empty else None,
                    trade_days.max() if not trade_days.empty else None,
                )
                if value is not None
            ]
            if observed_end_days:
                price_end_day = max(observed_end_days)
        ticker = str(position.get("ticker") or rows["Ticker"].dropna().iloc[-1]).strip().upper()
        currency_values = security_fills["TradeCurrency"].replace("", pd.NA).dropna()
        currency = str(
            position.get("price_currency")
            or (currency_values.iloc[-1] if not currency_values.empty else "USD")
        ).upper()
        symbol, series, last_close = _resolve_price_series(
            ticker=ticker,
            currency=currency,
            isin=identity.removeprefix("isin:") if identity.startswith("isin:") else None,
            rows=rows,
            start=(start_day - pd.Timedelta(days=14)).date(),
            end=end_day.date(),
            price_end_day=price_end_day,
            gbpusd=gbpusd,
            cash_fx=cash_fx,
            history_loader=history_loader,
            allow_trade_only=identity not in current_positions,
            required_close=end_day if single_valuation and not held_days.empty else None,
            listing_cache=None if single_valuation else listing_cache,
        )
        if symbol.startswith("broker-trades:"):
            trade_observations = pd.DatetimeIndex(series.dropna().index).normalize()
            unpriced_held_days = held_days.difference(trade_observations)
            if not unpriced_held_days.empty:
                raise HistoricalNavError(
                    f"{ticker}: no market history; broker trades cover only "
                    f"{len(held_days) - len(unpriced_held_days)}/{len(held_days)} held dates"
                )
        aligned = series.reindex(days).ffill()
        active = quantities[identity].abs() > 1e-7
        if series.name in quotes:
            fx_usage[series.name] |= active
            aligned = aligned.where(cash_fx[series.name].notna())
            active &= cash_fx[series.name].notna()
        missing = active & aligned.isna()
        if missing.any():
            raise HistoricalNavError(f"{ticker}: missing prices on {int(missing.sum())} held dates")
        if (
            identity in current_positions
            and active.iloc[-1]
            and last_close is not None
            and (end_day.date() - last_close).days > 7
        ):
            stale_prices.append(f"stale_price:{ticker}:{last_close}")
        price_gbp[identity] = aligned
        symbols[identity] = symbol
        if symbol.startswith("broker-trades:"):
            trade_only_symbols.append(ticker)

    cash_delta = pd.DataFrame(0.0, index=days, columns=sorted(wallet_currencies))
    external_flow = pd.Series(0.0, index=days)
    weighted_flow = pd.Series(0.0, index=days)
    flow_events: list[AccountCashFlow] = []
    evidence: dict[pd.Timestamp, list[str]] = {day: [] for day in days}
    fx_gaps: dict[pd.Timestamp, str] = {}
    unmapped_indices: set[int] = set()

    def record(day: pd.Timestamp, code: str, fx: SettlementFX, when: date) -> None:
        rate, quote_day, source = fx
        status = (
            "available" if math.isfinite(rate) else "missing" if pd.isna(quote_day) else "stale"
        )
        stamp = "none" if quote_day is None or pd.isna(quote_day) else quote_day.date().isoformat()
        message = f"{when} {code} FX {status} {source} quote={stamp} max_age={MAX_FX_AGE.days}d"
        if status != "available":
            fx_gaps.setdefault(day, message)
        evidence[day].append(message)

    for event, index in zip(events, event_indices, strict=True):
        valuation_day = days[index]
        cash_delta.loc[valuation_day, event.currency] += event.cash
        if event.unmapped:
            unmapped_indices.add(index)
            external_flow.loc[valuation_day] = weighted_flow.loc[valuation_day] = np.nan
        rate = 1.0
        if event.currency != "GBP" and event.cash and (event.external or event.fill_side):
            fx = event.settlement or _event_rate(quotes[event.currency], event.timestamp)
            record(valuation_day, event.currency, fx, event.timestamp.tz_convert("UTC").date())
            rate = fx[0]
        if event.external:
            if not math.isfinite(rate):
                external_flow.loc[valuation_day] = weighted_flow.loc[valuation_day] = np.nan
                continue
            amount_gbp = event.cash / rate
            flow_events.append(
                AccountCashFlow(
                    occurred_at=event.timestamp.to_pydatetime(),
                    accounting_date=valuation_day.date(),
                    amount_gbp=amount_gbp,
                )
            )
            interval_start = valuation_times[index - 1] if index else days[0].tz_localize("UTC")
            external_flow.loc[valuation_day] += amount_gbp
            weighted_flow.loc[valuation_day] += amount_gbp * _event_weight(
                event.timestamp,
                interval_start,
                valuation_times[index],
            )
    native_cash = cash_delta.cumsum()
    native_cash = native_cash.mask(
        (native_cash.abs() < 1e-9) & cash_fx[native_cash.columns].isna(), 0.0
    )
    cash = (
        (native_cash / cash_fx[native_cash.columns])
        .where(native_cash != 0, 0.0)
        .sum(axis=1, skipna=False)
    )
    security_values = (quantities * price_gbp).where(quantities != 0, 0.0)
    market_value = security_values.sum(axis=1, skipna=False)
    for code, rates in quotes.items():
        used = fx_usage[code] & ~days.isin(observed_days)
        if single_valuation:
            used |= fx_usage[code] & cash_fx[code].isna()
        if code in native_cash:
            used |= (native_cash[code] != 0) & (~days.isin(observed_days) | (days == end_day))
        for day in days[used]:
            fx = cash_fx.at[day, code], rates.index.asof(day), "valuation"
            record(day, code, fx, day.date())
    if single_valuation and fx_gaps:
        raise HistoricalNavError(fx_gaps[end_day])
    modeled_nav = cash + market_value
    has_cash = account.get("cash_gbp") is not None
    has_invested = account.get("investments_value_gbp") is not None
    try:
        broker_cash_dec = (
            parse_broker_decimal(account["cash_gbp"], field="cash_gbp")
            if has_cash
            else Decimal("0")
        )
        broker_invested_dec = (
            parse_broker_decimal(account["investments_value_gbp"], field="investments_value_gbp")
            if has_invested
            else Decimal("0")
        )
        broker_total_dec = parse_broker_decimal(
            account["total_value_gbp"],
            field="total_value_gbp",
        )
    except (KeyError, ValueError) as exc:
        raise HistoricalNavError(f"terminal broker valuation is invalid: {exc}") from exc
    if has_cash and has_invested:
        terminal_balance = reconcile_broker_components(
            broker_cash_dec,
            broker_invested_dec,
            broker_total_dec,
        )
        if not terminal_balance.within_tolerance:
            raise HistoricalNavError(
                "terminal broker valuation does not reconcile: "
                f"delta={terminal_balance.delta_gbp}; "
                f"tolerance={terminal_balance.tolerance_gbp}"
            )
        terminal_residual_dec = terminal_balance.residual_gbp
        cash_tolerance_dec = terminal_balance.tolerance_gbp
    else:
        terminal_residual_dec = Decimal("0")
        cash_tolerance_dec = broker_balance_tolerance(broker_total_dec)

    broker_cash = float(broker_cash_dec)
    broker_invested = float(broker_invested_dec)
    broker_total = float(broker_total_dec)
    value_gap = broker_total - float(modeled_nav.iloc[-1])

    if wallet_currencies == {"GBP"}:
        modeled_cash_dec = sum(
            (parse_broker_decimal(event.cash, field="ledger cash") for event in events),
            Decimal("0"),
        )
        cash_gap_dec = broker_cash_dec - modeled_cash_dec
        cash_verified = abs(cash_gap_dec) <= cash_tolerance_dec
        cash_gap = float(cash_gap_dec)
    else:
        cash_gap = broker_cash - float(cash.iloc[-1])
        cash_verified = abs(cash_gap) <= float(cash_tolerance_dec) + 1e-12
    positions_verified = not unsourced_positions(transactions)
    prior_eligible = (
        positions_verified and valuation_timing_verified and (cash_verified or pd.isna(cash_gap))
    )
    performance_eligible = prior_eligible and cash_verified and not fx_gaps and not unmapped_indices
    cash.iloc[-1] = broker_cash
    market_value.iloc[-1] = broker_invested
    native_days = {days[-1]}
    native_decimals: dict[pd.Timestamp, tuple[Decimal, Decimal, Decimal, Decimal]] = {
        days[-1]: (
            broker_cash_dec,
            broker_invested_dec,
            broker_total_dec,
            terminal_residual_dec,
        )
    }
    if prior_native_rows:
        parsed_prior_rows: list[_ParsedPriorNativeRow] = []
        for row in prior_native_rows:
            day = pd.Timestamp(row["Date"])
            if day not in days or day >= days[-1]:
                continue
            try:
                observed_cash_dec = parse_broker_decimal(row["CashGBP"], field="CashGBP")
                observed_invested_dec = parse_broker_decimal(
                    row["MarketValueGBP"], field="MarketValueGBP"
                )
                observed_total_dec = parse_broker_decimal(
                    row["SyntheticNAVGBP"], field="SyntheticNAVGBP"
                )
            except (KeyError, ValueError) as exc:
                raise HistoricalNavError("previous broker valuation is not finite") from exc
            parsed_prior_rows.append(
                _ParsedPriorNativeRow(
                    day=day,
                    observed_at=native_observation_times.get(day),
                    observed_at_raw=row.get("ObservedAt"),
                    cash_dec=observed_cash_dec,
                    invested_dec=observed_invested_dec,
                    total_dec=observed_total_dec,
                    has_explicit_residual=bool(str(row.get("BrokerResidualGBP") or "").strip()),
                    check=reconcile_broker_components(
                        observed_cash_dec,
                        observed_invested_dec,
                        observed_total_dec,
                    ),
                )
            )
        resolved_prior_rows = _resolve_prior_native_rows(parsed_prior_rows, broker_observations)
        for item, (row_cash_dec, row_invested_dec, row_total_dec, row_residual_dec) in zip(
            parsed_prior_rows, resolved_prior_rows, strict=True
        ):
            cash.loc[item.day] = float(row_cash_dec)
            market_value.loc[item.day] = float(row_invested_dec)
            native_decimals[item.day] = (
                row_cash_dec,
                row_invested_dec,
                row_total_dec,
                row_residual_dec,
            )
            native_days.add(item.day)
    nav = cash + market_value
    for day, (_, _, total_dec, _) in native_decimals.items():
        nav.loc[day] = float(total_dec)

    returns = pd.Series(np.nan, index=days, dtype=float)
    wealth = pd.Series(np.nan, index=days, dtype=float)
    wealth_level = 1.0
    peak = 1.0
    drawdown = pd.Series(0.0, index=days, dtype=float)
    first_gap = min(fx_gaps, default=None)
    first_unmapped = min(unmapped_indices, default=len(days))
    for index in range(1, len(days)) if prior_eligible else ():
        if first_gap is not None and days[index] >= first_gap:
            break
        if index in unmapped_indices:
            continue
        prior = float(nav.iloc[index - 1])
        denominator = prior + float(weighted_flow.iloc[index])
        if prior <= 0 or denominator <= 0:
            continue
        value = (float(nav.iloc[index]) - prior - float(external_flow.iloc[index])) / denominator
        returns.iloc[index] = value
        if index >= first_unmapped:
            continue
        wealth_level *= 1.0 + value
        wealth.iloc[index] = wealth_level
        peak = max(peak, wealth_level)
        drawdown.iloc[index] = wealth_level / peak - 1.0

    rows: list[dict[str, str]] = []

    def money(amount: float) -> str:
        return f"{amount:.8f}" if math.isfinite(amount) else ""

    for index, day in enumerate(days):
        fx_suspended = first_gap is not None and day >= first_gap
        source = "broker_native" if day in native_days else "synthetic_reconstruction"
        if day in native_decimals:
            cash_dec, invested_dec, total_dec, residual_dec = native_decimals[day]
            cash_text = format_broker_decimal(cash_dec)
            invested_text = format_broker_decimal(invested_dec)
            nav_text = format_broker_decimal(total_dec)
            residual_text = format_broker_decimal(residual_dec)
        else:
            cash_text = money(cash.iloc[index])
            invested_text = money(market_value.iloc[index])
            nav_text = money(nav.iloc[index])
            residual_text = "0.00000000"
        rows.append(
            {
                "Date": day.date().isoformat(),
                "CashGBP": cash_text,
                "MarketValueGBP": invested_text,
                "SyntheticNAVGBP": nav_text,
                "BrokerResidualGBP": residual_text,
                "ExternalFlowGBP": money(external_flow.iloc[index]),
                "WeightedExternalFlowGBP": money(weighted_flow.iloc[index]),
                "DailyReturn": (
                    f"{returns.iloc[index]:.12f}" if pd.notna(returns.iloc[index]) else ""
                ),
                "TWRWealth": (f"{wealth.iloc[index]:.12f}" if pd.notna(wealth.iloc[index]) else ""),
                "Drawdown": (
                    f"{drawdown.iloc[index]:.12f}"
                    if not fx_suspended and prior_eligible and index < first_unmapped
                    else ""
                ),
                "ValuationSource": source,
                "ObservedAt": (
                    native_observation_times[day].isoformat()
                    if day in native_observation_times
                    else ""
                ),
                "FxEvidence": " | ".join(dict.fromkeys(evidence[day])),
                "PerformanceStatus": (
                    UNSOURCED_POSITION
                    if not positions_verified
                    else "unavailable_fx"
                    if fx_suspended
                    else "missing_dated_cash_events"
                    if not prior_eligible and not cash_verified
                    else "unverified_broker_observation_time"
                    if not valuation_timing_verified
                    else UNMAPPED_ACTION
                    if index in unmapped_indices
                    else "eligible"
                ),
            }
        )
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=list(rows[0]), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return ReconstructionResult(
        content=output.getvalue().encode(),
        observations=len(rows),
        first_date=rows[0]["Date"],
        last_date=rows[-1]["Date"],
        symbols=symbols,
        trade_only_symbols=sorted(trade_only_symbols),
        terminal_value_gap_gbp=value_gap if math.isfinite(value_gap) else None,
        terminal_cash_gap_gbp=cash_gap if math.isfinite(cash_gap) else None,
        broker_anchor_cash_adjustment_gbp=cash_gap if math.isfinite(cash_gap) else None,
        performance_eligible=performance_eligible,
        positions_verified=positions_verified,
        valuation_timing_verified=valuation_timing_verified,
        cash_flows=AccountCashFlowHistory(
            covered_from=events[0].timestamp.to_pydatetime(),
            covered_until=pd.Timestamp(account["fetched_at"]).to_pydatetime(),
            verified=performance_eligible,
            events=flow_events,
        ),
        terminal_broker_residual_gbp=float(terminal_residual_dec),
        has_unmapped_actions=bool(unmapped_indices),
        fx_warning=fx_gaps.get(first_gap),
        stale_prices=tuple(stale_prices),
        securities=security_pnl(
            values=security_values,
            events=events,
            event_indices=event_indices,
            cash_fx=cash_fx,
            positions=current_positions,
            labels=_security_labels(transactions),
            as_of=pd.Timestamp(account["fetched_at"]).to_pydatetime(),
        )
        if positions_verified
        else AccountSecurityPnl(as_of=pd.Timestamp(account["fetched_at"]).to_pydatetime()),
    )


__all__ = [
    "HistoricalNavError",
    "ReconstructionResult",
    "reconstruct_historical_nav",
]
