from __future__ import annotations

import csv
import io
from pathlib import Path

import pandas as pd
import pytest
from trading_max.analytics.historical_nav import reconstruct_historical_nav
from trading_max.analytics.ledger import capital_recovery_rows, diluted_cost_rows, load_transactions


@pytest.mark.parametrize(
    ("action", "amount", "distribution", "capital", "mapped"),
    [
        ("Dividend (Ordinary)", 2, 2, 0, True),
        ("Dividend (Dividends paid by foreign corporations)", 2, 2, 0, True),
        ("Dividend (Return of capital)", 2, 0, 2, True),
        ("Dividend adjustment", -2, 0, 0, True),
        ("Dividend (Unknown)", 2, 0, 0, False),
        ("Synthetic buyback credit", 2, 0, 0, False),
    ],
)
def test_distribution_cash_quantity_and_recovery(
    tmp_path: Path, action: str, amount: int, distribution: int, capital: int, mapped: bool
) -> None:
    path = tmp_path / "ledger.csv"
    path.write_text(
        "Action,Time (UTC),Ticker,No. of shares,Price / share,Currency (Price / share),Total,Currency (Total)\n"
        "Deposit,2026-01-02 09:00:00,,,,,200,GBP\n"
        "Market buy,2026-01-02 10:00:00,AAA,4,25,GBP,100,GBP\n"
        f"{action},2026-01-05 10:00:00,AAA,4,0.5,GBP,{amount},GBP\n",
        encoding="utf-8",
    )
    position = {"ticker": "AAA", "quantity": 4, "price_currency": "GBP", "current_value_gbp": 100}
    transactions = load_transactions([path])
    holdings, checks = capital_recovery_rows("A", transactions, [position])
    assert all(check["status"] == "OK" for check in checks)
    assert holdings[0]["DistributionsGBP"] == distribution
    assert holdings[0]["CapitalReturnedGBP"] == capital
    assert holdings[0]["NetSellCashInGBP"] == 0
    diluted = diluted_cost_rows("A", transactions, [position])[0]
    assert diluted["diluted_cost_gbp"] == 100 - capital - distribution

    result = reconstruct_historical_nav(
        export_path=path,
        account={
            "fetched_at": "2026-01-06T20:00:00Z",
            "cash_gbp": 100 + amount,
            "investments_value_gbp": 100,
            "total_value_gbp": 200 + amount,
            "positions": [position],
        },
        history_loader=lambda _, start, end: pd.DataFrame(
            {"Close": 25.0}, index=pd.bdate_range(start, end)
        ),
    )
    _, affected, following = csv.DictReader(io.StringIO(result.content.decode()))
    assert result.terminal_cash_gap_gbp == 0
    assert float(affected["CashGBP"]) == 100 + amount
    assert float(affected["MarketValueGBP"]) == 100
    assert result.cash_flows.verified is mapped
    assert result.performance_eligible is mapped
    assert [event.amount_gbp for event in result.cash_flows.events] == [200]
    if mapped:
        assert float(affected["DailyReturn"]) == pytest.approx(amount / 200)
    else:
        assert affected["PerformanceStatus"] == "unmapped_action"
        assert affected["DailyReturn"] == following["TWRWealth"] == following["Drawdown"] == ""
        assert result.securities.securities[0].pnl_gbp == [0]
    assert following["PerformanceStatus"] == "eligible"
    assert float(following["DailyReturn"]) == 0


def test_unmapped_full_export_credit_without_a_position_preserves_cash(tmp_path: Path) -> None:
    path = tmp_path / "ledger.csv"
    path.write_text(
        "Action,Time (UTC),Ticker,No. of shares,Total,Currency (Total)\n"
        "Deposit,2026-01-02 09:00:00,,,100,GBP\n"
        "Synthetic unknown,2026-01-05 10:00:00,,,5,GBP\n"
        "Interest on cash,2026-01-06 11:00:00,,,1,GBP\n",
        encoding="utf-8",
    )
    result = reconstruct_historical_nav(
        export_path=path,
        account={
            "fetched_at": "2026-01-06T20:00:00Z",
            "cash_gbp": 106,
            "investments_value_gbp": 0,
            "total_value_gbp": 106,
            "positions": [],
        },
        history_loader=lambda *_: pytest.fail("cash-only export requested market prices"),
    )
    _, affected, following = csv.DictReader(io.StringIO(result.content.decode()))
    assert float(affected["CashGBP"]) == 105
    assert affected["DailyReturn"] == affected["ExternalFlowGBP"] == ""
    assert float(following["DailyReturn"]) == pytest.approx(1 / 105)
    assert result.securities.cash_income_gbp == [0, 0, 1]
