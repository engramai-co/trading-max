"""Typed diluted-cost calculations for open campaigns."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from trading_max.domain import DomainModel

if TYPE_CHECKING:
    from .ledger import Campaign


class DilutedCostMetrics(DomainModel):
    """Cash-recovery basis of one currently open campaign, in GBP."""

    diluted_cost_gbp: Decimal
    diluted_cost_per_share_gbp: Decimal | None
    net_buy_cash_out_gbp: Decimal
    recovered_cash_gbp: Decimal
    capital_recovery_ratio: Decimal | None


def calculate_diluted_cost(
    campaign: Campaign,
    remaining_shares: Decimal | int | float | str,
) -> DilutedCostMetrics:
    """Calculate negative-capable diluted cost without float accumulation."""

    if not campaign.available:
        raise ValueError("diluted cost requires verified GBP campaign amounts")

    buy_cash_out = Decimal(str(campaign.buy_cash_out))
    recovered_cash = Decimal(str(campaign.recovered_cash))
    diluted_cost = buy_cash_out - recovered_cash
    shares = Decimal(str(remaining_shares or 0))
    per_share = diluted_cost / shares if shares > Decimal("1e-9") else None
    return DilutedCostMetrics(
        diluted_cost_gbp=diluted_cost,
        diluted_cost_per_share_gbp=per_share,
        net_buy_cash_out_gbp=buy_cash_out,
        recovered_cash_gbp=recovered_cash,
        capital_recovery_ratio=(recovered_cash / buy_cash_out if buy_cash_out else None),
    )


__all__ = ["DilutedCostMetrics", "calculate_diluted_cost"]
