"""Shared Decimal reconciliation for broker snapshots and NAV histories."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

BROKER_BALANCE_TOLERANCE_GBP = Decimal("0.02")
BROKER_BALANCE_RELATIVE_TOLERANCE = Decimal("0.0005")


@dataclass(frozen=True, slots=True)
class BrokerBalanceReconciliation:
    """Exact Decimal comparison between component values and a broker total."""

    components_gbp: Decimal
    total_gbp: Decimal
    delta_gbp: Decimal
    residual_gbp: Decimal
    tolerance_gbp: Decimal
    within_tolerance: bool


def parse_broker_decimal(value: object, *, field: str = "value") -> Decimal:
    """Parse one finite Decimal from a broker payload, CSV cell, or Python number."""

    if isinstance(value, bool):
        raise ValueError(f"invalid numeric {field}: {value!r}")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"non-finite {field}: {value!r}")
        result = Decimal(str(value))
    else:
        text = str(value if value is not None else "").strip().replace(",", "")
        if not text:
            raise ValueError(f"missing numeric {field}")
        try:
            result = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"invalid numeric {field}: {value!r}") from exc
    if not result.is_finite():
        raise ValueError(f"non-finite {field}: {value!r}")
    return Decimal("0") if result == 0 else result


def format_broker_decimal(value: Decimal, *, min_decimals: int = 8) -> str:
    """Format a finite Decimal without losing precision while padding to min_decimals."""

    if not value.is_finite():
        raise ValueError(f"non-finite broker Decimal: {value!r}")
    if value == 0:
        return f"0.{'0' * min_decimals}" if min_decimals > 0 else "0"
    text = f"{value:f}"
    if "." not in text:
        return f"{text}.{'0' * min_decimals}" if min_decimals > 0 else text
    whole, frac = text.split(".", 1)
    if len(frac) < min_decimals:
        return f"{whole}.{frac.ljust(min_decimals, '0')}"
    trimmed = frac.rstrip("0")
    if len(trimmed) < min_decimals:
        trimmed = frac[:min_decimals]
    return f"{whole}.{trimmed}" if trimmed else whole


def broker_balance_tolerance(basis: object) -> Decimal:
    """Return max(GBP 0.02, |basis| * 0.05%) using exact Decimal arithmetic."""

    basis_dec = parse_broker_decimal(basis, field="tolerance basis")
    return max(
        BROKER_BALANCE_TOLERANCE_GBP,
        abs(basis_dec) * BROKER_BALANCE_RELATIVE_TOLERANCE,
    )


def reconcile_broker_balance(
    components: object,
    total: object,
    *,
    tolerance_basis: object | None = None,
) -> BrokerBalanceReconciliation:
    """Validate a component total against a reported broker total in Decimal."""

    components_dec = parse_broker_decimal(components, field="components")
    total_dec = parse_broker_decimal(total, field="total")
    basis_dec = (
        parse_broker_decimal(tolerance_basis, field="tolerance basis")
        if tolerance_basis is not None
        else total_dec
    )
    tolerance = broker_balance_tolerance(basis_dec)
    delta = components_dec - total_dec
    residual = total_dec - components_dec
    return BrokerBalanceReconciliation(
        components_gbp=components_dec,
        total_gbp=total_dec,
        delta_gbp=Decimal("0") if delta == 0 else delta,
        residual_gbp=Decimal("0") if residual == 0 else residual,
        tolerance_gbp=tolerance,
        within_tolerance=abs(delta) <= tolerance,
    )


def reconcile_broker_components(
    cash: object,
    invested: object,
    total: object,
) -> BrokerBalanceReconciliation:
    """Validate cash plus invested against the reported broker total in Decimal."""

    cash_dec = parse_broker_decimal(cash, field="cash")
    invested_dec = parse_broker_decimal(invested, field="invested")
    return reconcile_broker_balance(cash_dec + invested_dec, total)


__all__ = [
    "BROKER_BALANCE_RELATIVE_TOLERANCE",
    "BROKER_BALANCE_TOLERANCE_GBP",
    "BrokerBalanceReconciliation",
    "broker_balance_tolerance",
    "format_broker_decimal",
    "parse_broker_decimal",
    "reconcile_broker_balance",
    "reconcile_broker_components",
]
