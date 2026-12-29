from __future__ import annotations

import csv
import io
import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Never
from zoneinfo import ZoneInfo

import pytest
from trading_max.analytics.historical_nav import (
    HistoricalNavError,
    ReconstructionResult,
    reconstruct_historical_nav,
)
from trading_max_api.projections.nav import nav_series

from .counterexample_harness import (
    CASH_ONLY_COLUMNS,
    FULL_INVEST_COLUMNS,
    format_csv,
    history_loader_from_maps,
    invest_row,
)


def _rows(result: ReconstructionResult) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(result.content.decode())))


def _unexpected_quote(symbol: str, *_: object) -> Never:
    pytest.fail(f"Cash-only replay requested {symbol}")


def _replay(
    path: Path,
    rows: list[dict[str, str]],
    balance: str,
    observed: str,
    *,
    trades: bool = False,
    transfer: str | None = None,
) -> ReconstructionResult:
    path.write_text(format_csv(FULL_INVEST_COLUMNS if trades else CASH_ONLY_COLUMNS, rows))
    sidecar = None
    if transfer is not None:
        sidecar = path.with_suffix(".json")
        event = {
            "type": "TRANSFER",
            "amount": transfer,
            "currency": "GBP",
            "dateTime": "2026-01-06T10:00:00Z",
            "reference": "invest-isa",
        }
        sidecar.write_text(json.dumps({"items": [event]}))
    return reconstruct_historical_nav(
        export_path=path,
        account={
            "fetched_at": observed,
            "cash_gbp": balance,
            "investments_value_gbp": "0.00",
            "total_value_gbp": balance,
            "positions": [],
        },
        history_loader=history_loader_from_maps({"GBPUSD=X": {date(2026, 1, 5): Decimal("1.25")}})
        if trades
        else _unexpected_quote,
        cash_transactions_path=sidecar,
    )


def _closed_position(tmp_path: Path, sold: str) -> ReconstructionResult:
    lot = {
        "isin": "GB0000000001",
        "ticker": "AAA",
        "shares": "3",
        "price_currency": "GBP",
        "exchange_rate": "1",
    }
    return _replay(
        tmp_path / "closed.csv",
        [
            invest_row("Deposit", "2026-01-05 08:00:00", "100.00", rid="cash"),
            invest_row(
                "Market buy", "2026-01-05 10:00:00", "37.02", price="12.34", rid="buy", **lot
            ),
            invest_row(
                "Market sell", f"{sold} 10:00:00", "37.50", price="12.50", rid="sell", **lot
            ),
        ],
        "100.48",
        "2026-01-08T20:00:00Z",
        trades=True,
    )


def test_missing_close_uses_same_day_trade_for_closed_position(tmp_path: Path) -> None:
    result = _closed_position(tmp_path, "2026-01-06")
    assert result.trade_only_symbols == ["AAA"]
    assert result.performance_eligible
    buy, sell, *_ = _rows(result)
    assert Decimal(buy["CashGBP"]) == Decimal("62.98")
    assert Decimal(buy["MarketValueGBP"]) == Decimal("37.02")
    assert Decimal(buy["SyntheticNAVGBP"]) == Decimal("100.00")
    assert Decimal(sell["MarketValueGBP"]) == 0
    assert Decimal(sell["SyntheticNAVGBP"]) == Decimal("100.48")


def test_missing_close_without_a_trade_on_the_held_day_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(
        HistoricalNavError, match="AAA: no market history; broker trades cover only 1/2 held dates"
    ):
        _closed_position(tmp_path, "2026-01-07")


def test_deposits_before_first_trade_are_cash_and_never_profit(tmp_path: Path) -> None:
    result = _replay(
        tmp_path / "funded.csv",
        [
            invest_row("Deposit", "2026-01-05 08:00:00", "19.37", rid="first"),
            invest_row("Deposit", "2026-01-06 08:00:00", "0.64", rid="second"),
        ],
        "20.01",
        "2026-01-07T20:00:00Z",
    )
    first, second, last = _rows(result)
    for row, flow, balance in [
        (first, "19.37", "19.37"),
        (second, "0.64", "20.01"),
        (last, "0.00", "20.01"),
    ]:
        assert row["PerformanceStatus"] == "eligible"
        assert Decimal(row["ExternalFlowGBP"]) == Decimal(flow)
        assert Decimal(row["MarketValueGBP"]) == 0
        assert Decimal(row["CashGBP"]) == Decimal(row["SyntheticNAVGBP"]) == Decimal(balance)
    assert Decimal(second["DailyReturn"]) == Decimal(last["DailyReturn"]) == 0


def test_foreign_deposit_cannot_be_counted_as_sterling_before_first_trade(tmp_path: Path) -> None:
    with pytest.raises(HistoricalNavError) as caught:
        _replay(
            tmp_path / "usd.csv",
            [
                invest_row(
                    "Deposit", "2026-01-05 08:00:00", "19.37", total_currency="USD", rid="usd"
                )
            ],
            "19.37",
            "2026-01-06T20:00:00Z",
        )
    assert caught.value.code == "account.nav_cash_only_foreign_currency_unsupported"


@pytest.mark.parametrize(
    ("zone", "friday", "sunday", "deposit_utc", "observed_utc", "weighted"),
    [
        pytest.param(
            "Europe/London", "2026-10-23", "2026-10-25", "01:00", "01:30", "0.61", id="uk"
        ),
        pytest.param(
            "America/New_York", "2026-10-30", "2026-11-01", "06:00", "06:30", "0.51", id="us"
        ),
    ],
)
@pytest.mark.parametrize(
    "fold", [pytest.param(0, id="before-deposit"), pytest.param(1, id="after-deposit")]
)
def test_repeated_local_hour_has_two_distinct_deposit_cutoffs(
    tmp_path: Path,
    zone: str,
    friday: str,
    sunday: str,
    deposit_utc: str,
    observed_utc: str,
    weighted: str,
    fold: int,
) -> None:
    local = datetime.fromisoformat(f"{sunday}T01:30").replace(tzinfo=ZoneInfo(zone), fold=fold)
    rows = [
        invest_row("Deposit", f"{friday} 08:00:00", "68.89", rid="opening"),
        invest_row("Deposit", f"{sunday} {deposit_utc}:00", "31.11", rid="top-up"),
    ]
    path = tmp_path / "weekend.csv"
    if fold == 0:
        with pytest.raises(HistoricalNavError, match="events after the account observation"):
            _replay(path, rows, "68.89", local.isoformat())
        return
    opening, mark = _rows(_replay(path, rows, "100.00", local.isoformat()))
    assert Decimal(opening["SyntheticNAVGBP"]) == Decimal("68.89")
    assert mark["Date"] == sunday
    assert mark["ObservedAt"] == f"{sunday}T{observed_utc}:00+00:00"
    assert Decimal(mark["ExternalFlowGBP"]) == Decimal("31.11")
    assert Decimal(mark["WeightedExternalFlowGBP"]) == Decimal(weighted)
    assert Decimal(mark["SyntheticNAVGBP"]) == Decimal("100.00")
    assert Decimal(mark["DailyReturn"]) == 0


@pytest.mark.parametrize(
    "received", [pytest.param(True, id="matched"), pytest.param(False, id="missing-isa-leg")]
)
def test_invest_to_isa_transfer_preserves_total_but_requires_both_legs(
    tmp_path: Path, received: bool
) -> None:
    invest = _replay(
        tmp_path / "invest.csv",
        [invest_row("Deposit", "2026-01-05 08:00:00", "125.25", rid="invest")],
        "93.75",
        "2026-01-06T20:00:00Z",
        transfer="-31.50",
    )
    isa = _replay(
        tmp_path / "isa.csv",
        [invest_row("Deposit", "2026-01-05 08:00:00", "54.75", rid="isa")],
        "86.25",
        "2026-01-06T20:00:00Z",
        transfer="31.50" if received else None,
    )
    outgoing, incoming = _rows(invest)[-1], _rows(isa)[-1]
    assert outgoing["PerformanceStatus"] == "eligible"
    assert Decimal(outgoing["ExternalFlowGBP"]) == Decimal("-31.50")
    assert Decimal(outgoing["WeightedExternalFlowGBP"]) == Decimal("-15.75")
    point = nav_series(invest.content.decode(), isa.content.decode())[-1]
    assert Decimal(str(point["total"])) == Decimal("180.00")
    assert Decimal(str(point["investNetContributionsGbp"])) == Decimal("93.75")
    if not received:
        assert incoming["PerformanceStatus"] == "missing_dated_cash_events"
        assert Decimal(str(isa.terminal_cash_gap_gbp)) == Decimal("31.50")
        assert point["flowStatus"] == "unverified"
        assert point["totalNetContributionsGbp"] is None
        assert point["totalNetPnlGbp"] is None
        assert point["totalTwr"] is None
        return
    assert incoming["PerformanceStatus"] == "eligible"
    assert Decimal(incoming["ExternalFlowGBP"]) == Decimal("31.50")
    assert Decimal(incoming["WeightedExternalFlowGBP"]) == Decimal("15.75")
    assert Decimal(str(point["isaNetContributionsGbp"])) == Decimal("86.25")
    assert Decimal(str(point["totalNetContributionsGbp"])) == Decimal("180.00")
    assert point["totalNetPnlGbp"] == point["totalTwr"] == 0


@pytest.mark.parametrize(
    ("round_trip", "transfer", "capital"),
    [
        pytest.param(True, False, 1600, id="deposit-and-withdrawal"),
        pytest.param(False, True, 1100, id="internal-transfer"),
        pytest.param(True, True, 1600, id="both"),
        pytest.param(False, False, 1100, id="no-flows"),
    ],
)
def test_combined_return_preserves_time_in_market_when_net_flow_is_zero(
    tmp_path: Path, round_trip: bool, transfer: bool, capital: int
) -> None:
    observed = "2026-01-06T20:00:00Z"
    rows = [invest_row("Deposit", "2026-01-05 08:00:00", "1000", rid="opening")]
    if round_trip:
        rows.extend(
            [
                invest_row("Deposit", "2026-01-06 05:00:00", "1000", rid="deposit"),
                invest_row("Withdrawal", "2026-01-06 15:00:00", "-1000", rid="withdrawal"),
            ]
        )
    rows.append(invest_row("Interest on cash", "2026-01-06 18:00:00", "100", rid="profit"))
    invest = _replay(
        tmp_path / "invest.csv",
        rows,
        "1050" if transfer else "1100",
        observed,
        transfer="-50" if transfer else None,
    )
    isa = _replay(
        tmp_path / "isa.csv",
        [invest_row("Deposit", "2026-01-05 08:00:00", "100", rid="isa")],
        "150" if transfer else "100",
        observed,
        transfer="50" if transfer else None,
    )
    assert invest.performance_eligible and isa.performance_eligible
    invest_csv = invest.content.decode()
    point = nav_series(invest_csv, isa.content.decode(), include_daily_returns=True)[-1]
    assert point["totalNetContributionsGbp"] == 1100
    assert point["totalNetPnlGbp"] == 100
    assert point["totalDailyReturn"] == pytest.approx(100 / capital)
    assert point["totalTwr"] == pytest.approx(100 / capital)
    if not transfer:
        single = nav_series(invest_csv, "")[-1]
        assert single["totalTwr"] == pytest.approx(100 / (capital - 100))
        assert single["totalTwr"] == pytest.approx(point["investTwr"])
