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
from bisect import bisect_left
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Protocol

import numpy as np
import pandas as pd
import yfinance as yf

from trading_max.analytics.cash_flow_history import AccountCashFlow, AccountCashFlowHistory
from trading_max.analytics.ledger import is_buy, is_sell, load_transactions
from trading_max.domain.broker_balance import (
    BROKER_BALANCE_RELATIVE_TOLERANCE,
    BROKER_BALANCE_TOLERANCE_GBP,
    BrokerBalanceReconciliation,
    broker_balance_tolerance,
    format_broker_decimal,
    parse_broker_decimal,
    reconcile_broker_components,
)
from trading_max.infrastructure.durable_files import atomic_bytes
from trading_max.reference.historical_listings import historical_listing_symbols

EXTERNAL_FLOW_ACTIONS = frozenset({"deposit", "withdrawal", "card debit", "spending cashback"})
CASH_INCOME_ACTIONS = frozenset({"dividend (dividend)", "interest on cash", "lending interest"})
CASH_ADJUSTMENT_ACTIONS = frozenset({"adr fee", "currency conversion", "dividend adjustment"})
CASH_RECONCILIATION_TOLERANCE_GBP = float(BROKER_BALANCE_TOLERANCE_GBP)
CASH_RECONCILIATION_RELATIVE_TOLERANCE = float(BROKER_BALANCE_RELATIVE_TOLERANCE)

# Trading 212 and Yahoo occasionally use different provider symbols.  This is
# an adapter crosswalk, not a security taxonomy; ordinary LSE symbols are
# discovered through the ``.L`` candidate below.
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

# Yahoo symbols encode the listing venue while Trading 212 exports only the
# broker ticker and quote currency.  These are provider-adapter suffixes, not
# security identities: every candidate is still reconciled against the
# broker's own GBP-equivalent trade prices before it can be selected.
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
    gap_without_pies = abs(core_cash + evidence.investments - evidence.total)
    gap_with_pies = abs(core_cash + evidence.in_pies + evidence.investments - evidence.total)
    broker_counted_pies = evidence.in_pies > 0 and gap_with_pies < gap_without_pies
    std_cash = core_cash + evidence.in_pies if broker_counted_pies else core_cash
    std_invested = evidence.investments
    pie_in_investments = (
        evidence.in_pies if (evidence.in_pies > 0 and not broker_counted_pies) else Decimal("0")
    )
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
            # Proven 1.31.1 row: CashGBP added inPies while totalValue omitted it
            # (including if v1.31.1 reconstruction also overwrote SyntheticNAVGBP = cash + invested).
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

        # Known nav-v6 lossy writes (both left zero CSV residual up to 8dp rounding):
        # (a) terminal reconstruction overwrote SyntheticNAVGBP = cash + invested;
        # (b) historical replay rewrote CashGBP = total - invested.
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

    # Restore nav-v6 terminal total overwrite (SyntheticNAVGBP = cash + invested)
    # when only derived account metrics survive. Do not rewrite CashGBP from
    # metrics alone because legacy 1.31.1 metrics can double-count pie cash.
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
            # Legacy rows without ObservedAt lack a unique observation key and
            # must never be altered by date-only matching.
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
                # Peer raw originals already conflict on disk; adding archive
                # originals cannot resolve the conflict and raw ambiguity never
                # falls back to derived metrics.
                resolved[idx] = _default_prior_native_resolution(item)
            elif (
                len(local_raw) == 1
                and default_resolution is not None
                and next(iter(local_raw)) == default_resolution
            ):
                # Local raw confirms the retained row unchanged. Whether the
                # archive agrees or conflicts, the merged outcome is identical
                # to default_resolution.
                resolved[idx] = default_resolution
            else:
                # Either no local raw matched or a local raw proposes changing
                # the retained amounts / validating an out-of-tolerance row:
                # combine with peer raw originals from the archive before deciding.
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
        # ISIN prevents same-ticker cross-listing collisions. Changes to aliases,
        # broker ticker, quote currency or the historical candidate list miss the cache.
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
    terminal_value_gap_gbp: float
    terminal_cash_gap_gbp: float
    broker_anchor_cash_adjustment_gbp: float
    performance_eligible: bool
    valuation_timing_verified: bool
    cash_flows: AccountCashFlowHistory
    terminal_broker_residual_gbp: float = 0.0


@dataclass(frozen=True)
class SupplementalCashEvent:
    """One cash event present in the API sidecar but absent from the CSV."""

    timestamp: pd.Timestamp
    amount: float
    currency: str
    external_flow: bool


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


def ledger_events(
    transactions: pd.DataFrame, supplemental: list[SupplementalCashEvent]
) -> list[LedgerEvent]:
    events = []
    for row in transactions.itertuples(index=False):
        action = str(row.Action).strip().lower()
        amount = float(row.TotalN)
        if not math.isfinite(amount):
            raise HistoricalNavError("non-finite ledger cash amount")
        quantity = 0.0
        if pd.notna(row.Shares):
            if "buy" in action or action == "stock split open":
                quantity = float(row.Shares)
            elif "sell" in action or action == "stock split close":
                quantity = -float(row.Shares)
            elif abs(amount) > 1e-9 and action not in (
                EXTERNAL_FLOW_ACTIONS | CASH_INCOME_ACTIONS | CASH_ADJUSTMENT_ACTIONS
            ):
                raise HistoricalNavError(f"unsupported security action: {row.Action}")
        cash = (
            -amount
            if "buy" in action
            else (0.0 if action in {"stock split open", "stock split close"} else amount)
        )
        events.append(
            LedgerEvent(
                timestamp=row.Time,
                identity=row.SecurityIdentity,
                quantity=quantity,
                currency=str(row.TotalCurrency),
                cash=cash,
                external=action in EXTERNAL_FLOW_ACTIONS,
                fill_side="buy" if is_buy(action) else "sell" if is_sell(action) else None,
                fill_ticker=_identifier(row.Ticker) or None,
            )
        )
    events.extend(
        LedgerEvent(
            timestamp=event.timestamp,
            identity=None,
            quantity=0.0,
            currency=event.currency,
            cash=event.amount,
            external=event.external_flow,
        )
        for event in supplemental
    )
    return sorted(events, key=lambda event: event.timestamp)


def _default_history(symbol: str, start: date, end: date) -> pd.DataFrame:
    raw = yf.download(
        symbol,
        start=start.isoformat(),
        end=(end + timedelta(days=1)).isoformat(),
        auto_adjust=False,
        actions=True,
        progress=False,
        threads=False,
    )
    if isinstance(raw.columns, pd.MultiIndex):
        if symbol in raw.columns.get_level_values(0):
            raw = raw[symbol]
        elif symbol in raw.columns.get_level_values(1):
            raw = raw.xs(symbol, axis=1, level=1)
    return raw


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
    close = pd.to_numeric(frame.get("Close"), errors="coerce").dropna()
    if close.empty:
        return close
    splits = pd.to_numeric(
        frame.get("Stock Splits", pd.Series(0.0, index=frame.index)),
        errors="coerce",
    ).fillna(0.0)
    factors = splits.where(splits != 0, 1.0)
    future = factors.shift(-1, fill_value=1.0).iloc[::-1].cumprod().iloc[::-1]
    close.index = pd.to_datetime(close.index).tz_localize(None).normalize()
    future.index = pd.to_datetime(future.index).tz_localize(None).normalize()
    return close * future.reindex(close.index, fill_value=1.0)


def _trade_columns(transactions: pd.DataFrame) -> pd.DataFrame:
    result = transactions.copy()
    result["BusinessDate"] = result["Time"].map(_business_date)
    result["TradePrice"] = pd.to_numeric(result.get("Price / share"), errors="coerce")
    result["TradeFX"] = pd.to_numeric(result.get("Exchange rate"), errors="coerce")
    result["TradeCurrency"] = (
        result.get("Currency (Price / share)", pd.Series("", index=result.index))
        .fillna("")
        .astype(str)
        .str.upper()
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


def _supplemental_cash_events(
    path: Path | None,
    transactions: pd.DataFrame,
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
    exported_references = {
        _identifier(value)
        for value in transactions.get("ID", pd.Series(dtype=object))
        if _identifier(value)
    }
    api_events: list[dict[str, Any]] = []
    for item in items:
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
        api_events.append(
            {
                "type": event_type,
                "timestamp": timestamp,
                "amount": amount,
                "currency": currency,
                "reference": _identifier(item.get("reference")),
            }
        )

    conversion_timestamps: set[pd.Timestamp] = set()
    for timestamp, group in pd.DataFrame(api_events).groupby("timestamp") if api_events else ():
        types = set(group["type"])
        currencies = set(group["currency"])
        if {"DEPOSIT", "WITHDRAW"}.issubset(types) and len(currencies) > 1:
            conversion_timestamps.add(timestamp)

    # API conversion fees have a different reference from the corresponding
    # CSV row, so reference matching alone is insufficient.  Match immutable
    # economics at one-second precision as a second reconciliation key.
    exported_signatures: list[tuple[pd.Timestamp, str, int]] = []
    for row in transactions.itertuples(index=False):
        exported_signatures.append(
            (
                row.Time.floor("s"),
                str(row.TotalCurrency),
                round(float(row.TotalN) * 100),
            )
        )

    unmatched: list[dict[str, Any]] = []
    available_signatures = list(exported_signatures)
    for event in api_events:
        if event["reference"] and event["reference"] in exported_references:
            continue
        signature = (
            event["timestamp"].floor("s"),
            event["currency"],
            round(event["amount"] * 100),
        )
        try:
            available_signatures.remove(signature)
        except ValueError:
            unmatched.append(event)

    # Older reports can carry a different reference for the same transfer.
    # Reconcile remaining standalone external flows by business day, currency
    # and penny amount; conversion groups are intentionally excluded.
    exported_by_day: dict[tuple[pd.Timestamp, str], list[int]] = {}
    for row in transactions.itertuples(index=False):
        if str(row.Action).strip().lower() not in EXTERNAL_FLOW_ACTIONS:
            continue
        key = (row.BusinessDate, str(row.TotalCurrency))
        exported_by_day.setdefault(key, []).append(round(float(row.TotalN) * 100))

    result: list[SupplementalCashEvent] = []
    available_by_day = {key: list(values) for key, values in exported_by_day.items()}
    for event in unmatched:
        is_conversion = event["timestamp"] in conversion_timestamps
        is_external = event["type"] in {"DEPOSIT", "TRANSFER", "WITHDRAW"} and not is_conversion
        if is_external:
            key = (_business_date(event["timestamp"]), event["currency"])
            pennies = round(event["amount"] * 100)
            try:
                available_by_day.setdefault(key, []).remove(pennies)
            except ValueError:
                pass
            else:
                continue
        result.append(
            SupplementalCashEvent(
                timestamp=event["timestamp"],
                amount=event["amount"],
                currency=event["currency"],
                external_flow=is_external,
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
        # The quote currency does not identify the listing venue.  London has
        # many USD-denominated ETPs (for example GOO3), whose broker trades are
        # reported in USD while Yahoo publishes the instrument as ``*.L``.
        # Trying only the bare ticker makes a closed position fall back to
        # sparse transaction prices and incorrectly attributes several days
        # of P&L to the next trade date.  Candidate acceptance remains guarded
        # by reconciliation against the broker's observed GBP trade prices.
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


def _observed_trade_gbp(rows: pd.DataFrame, cash_fx: pd.DataFrame) -> pd.Series:
    """Return broker-observed per-share prices in GBP.

    ``Exchange rate`` is the quote-to-settlement rate, not necessarily a GBP
    rate.  A USD security bought from a USD wallet legitimately reports 1.0;
    treating that as USD/GBP makes a US$345 share look like a £345 share.  The
    settlement total and its explicit currency are therefore the authoritative
    observation, converted with that day's wallet FX series.
    """

    values = pd.Series(np.nan, index=rows.index, dtype=float)
    shares = pd.to_numeric(rows["Shares"], errors="coerce").abs()
    per_share = pd.to_numeric(rows["TotalN"], errors="coerce").abs() / shares
    for index, row in rows.iterrows():
        currency = str(row["TotalCurrency"])
        business_day = row["BusinessDate"]
        if currency not in cash_fx or business_day not in cash_fx.index:
            continue
        factor = float(cash_fx.loc[business_day, currency])
        if factor > 0 and pd.notna(per_share.loc[index]):
            values.loc[index] = float(per_share.loc[index]) / factor
    return values


def _cash_fx_series(
    *,
    currencies: set[str],
    days: pd.DatetimeIndex,
    start_day: pd.Timestamp,
    end_day: pd.Timestamp,
    gbpusd: pd.Series,
    history_loader: HistoryLoader,
) -> pd.DataFrame:
    """Return foreign-currency units per GBP for every wallet currency."""

    result = pd.DataFrame(index=days, dtype=float)
    for currency in sorted(currencies):
        if currency == "GBP":
            result[currency] = 1.0
            continue
        if currency == "USD":
            result[currency] = gbpusd
            continue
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
            if _is_control_or_queue_error(exc):
                raise
            raise HistoricalNavError(f"{symbol} history is unavailable") from exc
        series = _nominal_close(frame).reindex(days).ffill().bfill()
        if series.isna().any() or (series <= 0).any():
            raise HistoricalNavError(f"{symbol} history is unavailable")
        result[currency] = series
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
    listing_cache: HistoricalListingCache | None = None,
) -> tuple[str, pd.Series]:
    trades = rows[
        rows["TradePrice"].notna()
        & rows["Action"].astype(str).str.contains("buy|sell", case=False, regex=True)
    ].copy()
    observed = _observed_trade_gbp(trades, cash_fx)
    failures: list[str] = []
    left = observed.to_numpy(dtype=float)
    comparable = np.isfinite(left) & (left > 0)

    def evaluate(symbol: str) -> tuple[float, str, pd.Series, bool] | None:
        try:
            nominal = _nominal_close(history_loader(symbol, start, end))
        except Exception as exc:
            if _is_control_or_queue_error(exc):
                raise
            failures.append(f"{symbol}: {type(exc).__name__}")
            return None
        if nominal.empty:
            failures.append(f"{symbol}: empty")
            return None
        quote_modes: dict[str, pd.Series] = {
            "GBP": nominal,
            "GBX": nominal / 100.0,
        }
        for quote_currency in cash_fx.columns:
            if quote_currency == "GBP":
                continue
            rate = cash_fx[quote_currency].reindex(nominal.index).ffill().bfill()
            if rate.notna().all() and (rate > 0).all():
                quote_modes[quote_currency] = nominal / rate
        # GBP/USD also covers USD quotes when there is no USD wallet.
        quote_modes.setdefault(
            "USD",
            nominal / gbpusd.reindex(nominal.index).ffill().bfill(),
        )
        best = None
        for mode, converted in quote_modes.items():
            confirmed = False
            if trades.empty or observed.dropna().empty:
                score = 0.0 if mode == currency else 1.0
            else:
                candidate_prices = converted.reindex(trades["BusinessDate"], method="ffill")
                right = candidate_prices.to_numpy(dtype=float)
                valid = comparable & np.isfinite(right) & (right > 0)
                if not valid.any():
                    continue
                score = float(np.median(np.abs(np.log(left[valid] / right[valid]))))
                # Skipping fresh discovery requires all comparable trades to
                # be covered and a stronger price match than initial selection.
                confirmed = (
                    valid.sum() == comparable.sum()
                    and converted.index.max() >= trades.loc[valid, "BusinessDate"].max()
                    and score <= math.log(1.10)
                )
            if best is None or score < best[0]:
                best = (score, symbol, converted, confirmed)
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
        # Retain the original comparison order (including ties) on a miss.
        results = (cached if symbol == cached_symbol else evaluate(symbol) for symbol in candidates)
        best = min(
            (result for result in results if result is not None), key=lambda r: r[0], default=None
        )
    if best is None:
        observed_by_day = observed.groupby(trades["BusinessDate"]).median().dropna()
        if observed_by_day.empty or not allow_trade_only:
            raise HistoricalNavError(f"{ticker}: no usable market history ({'; '.join(failures)})")
        # Some GDRs and short-lived ETPs have no Yahoo-compatible listing and
        # cannot safely be substituted with the underlying security. Carry the
        # broker's own transaction prices between trades instead. This keeps
        # realized economics without inventing an ADR/NAV conversion.
        return f"broker-trades:{ticker}", observed_by_day
    score, symbol, series, confirmed = best
    if score > math.log(1.35):
        observed_by_day = observed.groupby(trades["BusinessDate"]).median().dropna()
        if allow_trade_only and not observed_by_day.empty:
            return f"broker-trades:{ticker}", observed_by_day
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
    return symbol, series


def reconstruct_historical_nav(
    *,
    export_path,
    account: Mapping[str, Any],
    history_loader: HistoryLoader = _default_history,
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

    try:
        transactions = _trade_columns(load_transactions([export_path]))
    except HistoricalNavError:
        raise
    except (OSError, UnicodeError, csv.Error, ValueError, KeyError, TypeError) as exc:
        raise HistoricalNavError(f"broker export is unreadable: {exc}") from exc
    if transactions.empty:
        raise HistoricalNavError("broker export contains no transactions")
    positions = list(account.get("positions") or [])
    current_positions = _current_position_map(positions)
    identities = sorted(item for item in transactions["SecurityIdentity"].dropna().unique())
    if not identities:
        raise HistoricalNavError("broker export contains no security identities")

    supplemental_events = _supplemental_cash_events(cash_transactions_path, transactions)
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
    # Market reconstruction uses business dates. Broker observations can also
    # arrive on weekends and retain their real dates and values in this grid.
    days = (
        pd.bdate_range(start_day, end_day)
        .union(pd.DatetimeIndex(observed_days).unique())
        .sort_values()
    )
    if len(days) < 2:
        raise HistoricalNavError("broker ledger does not span two valuation dates")

    # Reconstructed daily rows include that UTC date's ledger events. Native
    # marks instead end at their actual observation time, which may precede a
    # later deposit, withdrawal, or trade on the same date.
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

    try:
        fx_frame = history_loader(
            "GBPUSD=X",
            (start_day - pd.Timedelta(days=14)).date(),
            end_day.date(),
        )
    except HistoricalNavError:
        raise
    except Exception as exc:
        if _is_control_or_queue_error(exc):
            raise
        raise HistoricalNavError("GBPUSD history is unavailable") from exc
    gbpusd = _nominal_close(fx_frame).reindex(days).ffill().bfill()
    if gbpusd.isna().any():
        raise HistoricalNavError("GBPUSD history is unavailable")

    wallet_currencies = set(transactions["TotalCurrency"].dropna().astype(str))
    wallet_currencies.update(event.currency for event in supplemental_events)
    valuation_currencies = set(wallet_currencies)
    valuation_currencies.update(
        value
        for value in transactions["TradeCurrency"].dropna().astype(str)
        if value and value != "GBX"
    )
    cash_fx = _cash_fx_series(
        currencies=valuation_currencies,
        days=days,
        start_day=start_day,
        end_day=end_day,
        gbpusd=gbpusd,
        history_loader=history_loader,
    )

    events = ledger_events(transactions, supplemental_events)
    if any(event.timestamp > fetched_at for event in events):
        raise HistoricalNavError("broker ledger includes events after the account observation")
    event_indices = [bisect_left(valuation_times, event.timestamp) for event in events]
    if any(index == len(days) for index in event_indices):
        raise HistoricalNavError("ledger event falls outside the reconstructed observations")
    # Legacy native rows have only a date. Same-date external flows cannot be
    # placed before or after such a mark without inventing an observation time.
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
    symbols: dict[str, str] = {}
    trade_only_symbols: list[str] = []
    for identity in identities:
        rows = transactions[transactions["SecurityIdentity"].eq(identity)]
        position = current_positions.get(identity, {})
        held_days = quantities.index[quantities[identity].abs() > 1e-7]
        price_end_day = end_day
        if identity not in current_positions:
            trade_days = rows.loc[
                rows["Action"].astype(str).str.contains("buy|sell", case=False, regex=True),
                "BusinessDate",
            ].dropna()
            observed_end_days = [
                value
                for value in (
                    held_days.max() if not held_days.empty else None,
                    trade_days.max() if not trade_days.empty else None,
                )
                if value is not None
            ]
            if observed_end_days:
                # A later corporate action must not change the price basis of
                # a position that was already closed. Market data after the
                # final held/traded day is unnecessary because quantity is 0.
                price_end_day = max(observed_end_days)
        ticker = str(position.get("ticker") or rows["Ticker"].dropna().iloc[-1]).strip().upper()
        currency_values = rows["TradeCurrency"].replace("", pd.NA).dropna()
        currency = str(
            position.get("price_currency")
            or (currency_values.iloc[-1] if not currency_values.empty else "USD")
        ).upper()
        symbol, series = _resolve_price_series(
            ticker=ticker,
            currency=currency,
            isin=identity.removeprefix("isin:") if identity.startswith("isin:") else None,
            rows=rows,
            start=(start_day - pd.Timedelta(days=14)).date(),
            end=price_end_day.date(),
            gbpusd=gbpusd,
            cash_fx=cash_fx,
            history_loader=history_loader,
            allow_trade_only=identity not in current_positions,
            listing_cache=listing_cache,
        )
        if (
            identity not in current_positions
            and price_end_day < end_day
            and symbol.startswith("broker-trades:")
        ):
            # Some providers back-adjust historical closes for a later
            # forward split but expose the split factor only when the request
            # reaches that corporate-action date. Retry the full window only
            # after the closed-position window failed, and accept it only if
            # broker-price reconciliation recovers a real market series.
            full_symbol, full_series = _resolve_price_series(
                ticker=ticker,
                currency=currency,
                isin=identity.removeprefix("isin:") if identity.startswith("isin:") else None,
                rows=rows,
                start=(start_day - pd.Timedelta(days=14)).date(),
                end=end_day.date(),
                gbpusd=gbpusd,
                cash_fx=cash_fx,
                history_loader=history_loader,
                allow_trade_only=True,
                listing_cache=listing_cache,
            )
            if not full_symbol.startswith("broker-trades:"):
                symbol, series = full_symbol, full_series
        if symbol.startswith("broker-trades:"):
            observed_days = pd.DatetimeIndex(series.dropna().index).normalize()
            unpriced_held_days = held_days.difference(observed_days)
            if not unpriced_held_days.empty:
                raise HistoricalNavError(
                    f"{ticker}: no market history; broker trades cover only "
                    f"{len(held_days) - len(unpriced_held_days)}/{len(held_days)} held dates"
                )
        aligned = series.reindex(days).ffill()
        missing = (quantities[identity].abs() > 1e-7) & aligned.isna()
        if missing.any():
            raise HistoricalNavError(f"{ticker}: missing prices on {int(missing.sum())} held dates")
        price_gbp[identity] = aligned
        symbols[identity] = symbol
        if symbol.startswith("broker-trades:"):
            trade_only_symbols.append(ticker)

    cash_delta = pd.DataFrame(0.0, index=days, columns=sorted(wallet_currencies))
    external_flow = pd.Series(0.0, index=days)
    weighted_flow = pd.Series(0.0, index=days)
    flow_events: list[AccountCashFlow] = []
    for event, index in zip(events, event_indices, strict=True):
        valuation_day = days[index]
        cash_delta.loc[valuation_day, event.currency] += event.cash
        if event.external:
            # The flow's conversion rate belongs to the event date, even when
            # the next available valuation is several calendar days later.
            fx_day = days[
                days.searchsorted(
                    event.timestamp.tz_convert("UTC").tz_localize(None).normalize(), side="right"
                )
                - 1
            ]
            amount_gbp = event.cash / float(cash_fx.loc[fx_day, event.currency])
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
    cash = (native_cash / cash_fx).sum(axis=1)
    market_value = (quantities * price_gbp).sum(axis=1)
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

    # Never spread an unexplained residual over history: doing so can create
    # negative NAVs and fabricated returns.  Small broker-vs-close FX and
    # rounding differences use the same 0.05% reconciliation policy as the
    # account snapshot; materially missing dated events still fail closed.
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
    performance_eligible = cash_verified and valuation_timing_verified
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
        # Replay missing market dates without rewriting actual broker marks.
        # Cash flows still come from the current reconciled ledger, and the
        # derived return chain below is recomputed around these observations.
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
    for index in range(1, len(days)) if performance_eligible else ():
        prior = float(nav.iloc[index - 1])
        denominator = prior + float(weighted_flow.iloc[index])
        if prior <= 0 or denominator <= 0:
            continue
        value = (float(nav.iloc[index]) - prior - float(external_flow.iloc[index])) / denominator
        returns.iloc[index] = value
        wealth_level *= 1.0 + value
        wealth.iloc[index] = wealth_level
        peak = max(peak, wealth_level)
        drawdown.iloc[index] = wealth_level / peak - 1.0

    rows: list[dict[str, str]] = []
    for index, day in enumerate(days):
        source = "broker_native" if day in native_days else "synthetic_reconstruction"
        if day in native_decimals:
            cash_dec, invested_dec, total_dec, residual_dec = native_decimals[day]
            cash_text = format_broker_decimal(cash_dec)
            invested_text = format_broker_decimal(invested_dec)
            nav_text = format_broker_decimal(total_dec)
            residual_text = format_broker_decimal(residual_dec)
        else:
            cash_text = f"{cash.iloc[index]:.8f}"
            invested_text = f"{market_value.iloc[index]:.8f}"
            nav_text = f"{nav.iloc[index]:.8f}"
            residual_text = "0.00000000"
        rows.append(
            {
                "Date": day.date().isoformat(),
                "CashGBP": cash_text,
                "MarketValueGBP": invested_text,
                "SyntheticNAVGBP": nav_text,
                "BrokerResidualGBP": residual_text,
                "ExternalFlowGBP": f"{external_flow.iloc[index]:.8f}",
                "WeightedExternalFlowGBP": f"{weighted_flow.iloc[index]:.8f}",
                "DailyReturn": (
                    f"{returns.iloc[index]:.12f}" if pd.notna(returns.iloc[index]) else ""
                ),
                "TWRWealth": (f"{wealth.iloc[index]:.12f}" if pd.notna(wealth.iloc[index]) else ""),
                "Drawdown": (f"{drawdown.iloc[index]:.12f}" if performance_eligible else ""),
                "ValuationSource": source,
                "ObservedAt": (
                    native_observation_times[day].isoformat()
                    if day in native_observation_times
                    else ""
                ),
                "PerformanceStatus": (
                    "missing_dated_cash_events"
                    if not cash_verified
                    else "unverified_broker_observation_time"
                    if not valuation_timing_verified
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
        terminal_value_gap_gbp=value_gap,
        terminal_cash_gap_gbp=cash_gap,
        broker_anchor_cash_adjustment_gbp=cash_gap,
        performance_eligible=performance_eligible,
        valuation_timing_verified=valuation_timing_verified,
        cash_flows=AccountCashFlowHistory(
            covered_from=events[0].timestamp.to_pydatetime(),
            covered_until=pd.Timestamp(account["fetched_at"]).to_pydatetime(),
            verified=performance_eligible,
            events=flow_events,
        ),
        terminal_broker_residual_gbp=float(terminal_residual_dec),
    )


__all__ = [
    "HistoricalNavError",
    "ReconstructionResult",
    "reconstruct_historical_nav",
]
