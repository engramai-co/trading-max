from datetime import date

import pandas as pd
import pytest
from trading_max.analytics.historical_nav import reconstruct_historical_nav

BUY, SELL = "Market buy", "Market sell"
LEDGER = [
    ("Deposit", "2026-01-02T08:00:00Z", None, None, 1000.0),
    (BUY, "2026-01-05T15:00:00Z", "AAA", 10.0, 100.0),
    (BUY, "2026-01-06T10:00:00Z", "BBB", 5.0, 50.0),
    ("Interest on cash", "2026-01-06T12:00:00Z", None, None, 0.4),
    (SELL, "2026-01-07T10:00:00Z", "BBB", 5.0, 65.0),
    ("Dividend (Dividend)", "2026-01-07T12:00:00Z", "AAA", 10.0, 3.0),
    (BUY, "2026-01-08T10:00:00Z", "AAA", 10.0, 130.0),
    ("Withdrawal", "2026-01-08T11:00:00Z", None, None, -200.0),
]
CLOSES = {
    "AAA": {"2026-01-02": 10.0, "2026-01-05": 10.0, "2026-01-06": 12.0, "2026-01-07": 11.0},
    "BBB": {"2026-01-02": 10.0, "2026-01-05": 10.0, "2026-01-06": 9.0, "2026-01-07": 13.0},
}


def _export(path):
    pd.DataFrame(
        [
            {
                "Action": action,
                "Time (UTC)": stamp,
                "Ticker": ticker or "",
                "ISIN": f"GB00000000{ticker}" if ticker else "",
                "Name": f"{ticker} plc" if ticker else "",
                "ID": f"event-{index}",
                "No. of shares": shares,
                "Price / share": total / shares if action in (BUY, SELL) else None,
                "Currency (Price / share)": "GBP" if ticker else "",
                "Exchange rate": 1.0,
                "Total": total,
                "Currency (Total)": "GBP",
                "Currency conversion fee": 0.0,
                "Result": 0.0,
            }
            for index, (action, stamp, ticker, shares, total) in enumerate(LEDGER)
        ]
    ).to_csv(path, index=False)
    return path


def _prices(symbol, _start, _end):
    closes = CLOSES.get("AAA" if symbol == "GBPUSD=X" else symbol.partition(".")[0])
    if closes is None:
        return pd.DataFrame()
    index = pd.to_datetime([*closes, "2026-01-08"])
    return pd.DataFrame({"Close": [*closes.values(), 14.0], "Stock Splits": 0.0}, index=index)


@pytest.fixture
def replay(tmp_path):
    return reconstruct_historical_nav(
        export_path=_export(tmp_path / "ledger.csv"),
        account={
            "fetched_at": "2026-01-08T20:00:00Z",
            "total_value_gbp": 868.4,
            "cash_gbp": 588.4,
            "investments_value_gbp": 280.0,
            "positions": [
                {
                    "ticker": "AAA",
                    "broker_ticker": "AAAl_EQ",
                    "name": "AAA plc",
                    "isin": "GB00000000AAA",
                    "quantity": 20.0,
                    "price_currency": "GBP",
                    "current_value_gbp": 280.0,
                }
            ],
        },
        history_loader=_prices,
    )


def test_security_profit_counts_overnight_moves_trades_and_dividends(replay):
    held, sold = replay.securities.securities
    assert (held.ticker, held.instrument, float(held.quantity)) == ("AAA", "AAAl_EQ", 20.0)
    assert (held.key, sold.key) == ("GB00000000AAA", "GB00000000BBB")
    assert replay.securities.days[held.first] == date(2026, 1, 5)
    assert held.pnl_gbp == [0.0, 20.0, 13.0, 53.0]
    assert (sold.ticker, sold.instrument, float(sold.quantity)) == ("BBB", None, 0.0)
    assert sold.pnl_gbp == [-5.0, 15.0]
    assert [sold.at(index) for index in (0, sold.first, 4)] == [0.0, -5.0, 15.0]


def test_securities_and_interest_explain_every_change_in_value(replay):
    ledger = replay.securities
    rows = pd.read_csv(pd.io.common.BytesIO(replay.content))
    profit = rows["SyntheticNAVGBP"] - rows["ExternalFlowGBP"].cumsum()
    explained = [
        sum(security.at(index) for security in ledger.securities) + ledger.cash_income_gbp[index]
        for index in range(len(ledger.days))
    ]
    assert explained == pytest.approx(profit.tolist(), abs=0.005)
    assert ledger.cash_income_gbp[-1] == 0.4
