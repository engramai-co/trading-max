"""Trading 212 Invest and ISA export labels shared by reconciliation and replay."""

from typing import Literal

DIVIDENDS = frozenset(
    {
        "dividend (dividend)",
        "dividend (ordinary)",
        "dividend (dividends paid by us corporations)",
        "dividend (dividends paid by foreign corporations)",
    }
)
RETURN_OF_CAPITAL = "dividend (return of capital)"
UNMAPPED_ACTION = "unmapped_action"


def trade_side(action: object) -> Literal["buy", "sell"] | None:
    order, _, side = str(action).strip().lower().rpartition(" ")
    if order in {"", "market", "limit", "stop", "stop limit", "stop-limit"} and side in (
        "buy",
        "sell",
    ):
        return side
    return None
