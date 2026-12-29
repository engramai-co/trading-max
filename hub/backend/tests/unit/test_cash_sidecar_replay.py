import csv
import io
import json

import pandas as pd
import pytest
from trading_max.analytics.historical_nav import (
    _supplemental_cash_events,
    _trade_columns,
    reconstruct_historical_nav,
)
from trading_max.analytics.ledger import load_transactions
from trading_max.analytics.nav import append_valuation
from trading_max.ingestion.brokers.trading212 import merge_export_csv_files


def _cash(kind, reference, time, amount, currency="GBP"):
    return {
        "type": kind,
        "reference": reference,
        "dateTime": f"2026-01-{time}Z",
        "amount": amount,
        "currency": currency,
    }


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("competing", [False, True])
def test_friday_matches_leave_weekend_transfers_in_native_returns(tmp_path, reverse, competing):
    export = tmp_path / "cash.csv"
    export.write_text(
        "Action,Time (UTC),Total,Currency (Total),ID\n"
        f"Deposit,2026-01-08 10:00:00,{50 if competing else 100},GBP,opening\n"
        "Deposit,2026-01-09 11:00:00,50,GBP,in\n"
        "Withdrawal,2026-01-09 12:00:00,-50,GBP,out\n"
    )
    copy = tmp_path / "copy.csv"
    copy.write_bytes(export.read_bytes())
    merged = merge_export_csv_files([export, copy], tmp_path / "merged.csv")
    items = [
        _cash("DEPOSIT", "in", "09T10:00:00", 50),
        _cash("WITHDRAW", "other-id", "09T12:00:00.200", -50),
        _cash("TRANSFER", "saturday", "10T10:00:00", 50),
        _cash("TRANSFER", "sunday", "11T10:00:00", -50),
    ]
    if competing:
        items.append(_cash("TRANSFER", "friday", "09T11:00:00", 50))
    sidecar = tmp_path / "cash.json"
    sidecar.write_text(json.dumps({"items": items[::-1] if reverse else items}))
    previous = "Date,ValuationSource\n"
    for day, cash in (("2026-01-10", 150), ("2026-01-11", 100)):
        previous = append_valuation(
            previous, date=day, value=cash, cash=cash, invested=0, observed_at=f"{day}T16:00:00Z"
        ).decode()

    for path in (export, merged):
        result = reconstruct_historical_nav(
            export_path=path,
            cash_transactions_path=sidecar,
            previous_nav=previous.encode(),
            account={
                "fetched_at": "2026-01-12T16:00:00Z",
                "total_value_gbp": 100,
                "cash_gbp": 100,
                "investments_value_gbp": 0,
                "positions": [],
            },
            history_loader=lambda *_: pd.DataFrame(),
        )
        assert result.terminal_cash_gap_gbp == 0
        assert result.performance_eligible
        friday = [
            flow.occurred_at.hour for flow in result.cash_flows.events if flow.occurred_at.day == 9
        ]
        assert friday == ([11, 11, 12] if competing else [11, 12])
        rows = {row["Date"]: row for row in csv.DictReader(io.StringIO(result.content.decode()))}
        for day, flow in (("2026-01-10", 50), ("2026-01-11", -50)):
            assert rows[day]["ValuationSource"] == "broker_native"
            assert float(rows[day]["ExternalFlowGBP"]) == flow
            assert float(rows[day]["DailyReturn"]) == 0
            assert float(rows[day]["Drawdown"]) == 0


@pytest.mark.parametrize(
    "second, amount, export_time",
    [
        ("00", -20, None),
        ("01", -20, None),
        ("00", -20, "14:05:00"),
        ("00", -50, "14:00:00"),
        ("01", -50, "14:00:00"),
    ],
)
def test_transfer_near_wallet_conversion_remains_external(tmp_path, second, amount, export_time):
    export = tmp_path / "export.csv"
    export.write_text(
        "Action,Time (UTC),Ticker,ID,No. of shares,Price / share,Currency (Price / share),"
        "Exchange rate,Total,Currency (Total)\n"
        "Deposit,2026-01-02 08:00:00,,opening,,,,,100,GBP\n"
        "Market buy,2026-01-05 15:00:00,AAA,buy,10,10,USD,1,100,USD\n"
        + (f"Withdrawal,2026-01-05 {export_time},,out,,,,,{amount},GBP\n" if export_time else "")
    )
    items = [
        _cash("WITHDRAW", "from-gbp", "05T14:00:00", -50),
        _cash("DEPOSIT", "to-usd", "05T14:00:00", 100, "USD"),
        _cash("TRANSFER", "transfer", f"05T14:00:{second}", amount),
    ]
    sidecar = tmp_path / "cash.json"
    sidecar.write_text(json.dumps({"items": items}))

    def history(symbol, *_):
        price = 2 if symbol == "GBPUSD=X" else 10
        return pd.DataFrame(
            {"Close": [price, price]}, index=pd.to_datetime(["2026-01-02", "2026-01-05"])
        )

    result = reconstruct_historical_nav(
        export_path=export,
        cash_transactions_path=sidecar,
        account={
            "fetched_at": "2026-01-05T16:00:00Z",
            "total_value_gbp": 100 + amount,
            "cash_gbp": 50 + amount,
            "investments_value_gbp": 50,
            "positions": [{"ticker": "AAA", "quantity": 10, "price_currency": "USD"}],
        },
        history_loader=history,
    )
    assert result.terminal_cash_gap_gbp == 0
    assert result.performance_eligible
    assert [event.amount_gbp for event in result.cash_flows.events] == [100, amount]
    row = list(csv.DictReader(io.StringIO(result.content.decode())))[-1]
    assert float(row["ExternalFlowGBP"]) == amount
    assert float(row["DailyReturn"]) == 0


def test_identified_deposit_does_not_hide_wallet_pair(tmp_path):
    export = tmp_path / "cash.csv"
    export.write_text(
        "Action,Time (UTC),Total,Currency (Total),ID\nDeposit,2026-01-05 14:00:00,20,GBP,in\n"
    )
    items = [
        _cash("DEPOSIT", "in", "05T14:00:00", 20),
        _cash("WITHDRAW", "from-gbp", "05T14:00:00", -50),
        _cash("DEPOSIT", "to-usd", "05T14:00:00", 100, "USD"),
    ]
    sidecar = tmp_path / "cash.json"
    sidecar.write_text(json.dumps({"items": items}))

    events = _supplemental_cash_events(sidecar, _trade_columns(load_transactions([export])))
    assert [(event.amount, event.external_flow, event.withdrawal) for event in events] == [
        (-50, False, False),
        (100, False, False),
    ]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("same_second", ["DEPOSIT", "INTEREST_ON_FREE_CASH"])
def test_interest_and_deposit_share_a_second_without_sharing_a_match(
    tmp_path, reverse, same_second
):
    export = tmp_path / "cash.csv"
    rows = [
        "Deposit,2026-01-09 14:00:00,5,GBP,in\n",
        "Interest on cash,2026-01-09 14:00:00,5,GBP,interest\n",
    ]
    export.write_text(
        "Action,Time (UTC),Total,Currency (Total),ID\n" + "".join(rows[::-1] if reverse else rows)
    )
    items = [_cash(same_second, "same-second", "09T14:00:00", 5)]
    if same_second == "DEPOSIT":
        items.append(_cash("TRANSFER", "weekend", "10T10:00:00", 5))
    else:
        items.append(_cash("DEPOSIT", "delayed", "09T14:00:01", 5))
    sidecar = tmp_path / "cash.json"
    sidecar.write_text(json.dumps({"items": items}))

    events = _supplemental_cash_events(sidecar, _trade_columns(load_transactions([export])))
    assert [event.timestamp.day for event in events] == ([10] if same_second == "DEPOSIT" else [])
