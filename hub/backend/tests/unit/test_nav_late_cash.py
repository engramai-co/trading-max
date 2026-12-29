import csv
import io
import json

import pandas as pd
import pytest
from trading_max.analytics.historical_nav import reconstruct_historical_nav
from trading_max.application.account_selection import SELECTION_KEY
from trading_max.application.nav_stages import AccountNavStage
from trading_max.application.stages import StageContext
from trading_max.infrastructure import SnapshotStore


@pytest.mark.parametrize("amount", [-30, 30], ids=["withdrawal", "deposit"])
def test_late_cash_replays_broker_only_history_with_holdings(tmp_path, amount):
    folder = tmp_path / "trading212" / "invest"
    folder.mkdir(parents=True)
    export = folder / "ledger.csv"
    export.write_text(
        "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
        "Currency (Price / share),Exchange rate,Total,Currency conversion fee,Result\n"
        "Deposit,2026-01-05T08:00:00Z,,,,deposit,,,,,100,0,0\n"
        "Market buy,2026-01-05T15:00:00Z,US0000000001,AAA,AAA,buy,10,10,USD,2,50,0,0\n"
    )
    (folder / "latest_export.json").write_text(
        json.dumps({"profile": "invest", "csv": {"path": "invest/ledger.csv"}})
    )
    prices_requested = []

    def prices(symbol, start, end):
        prices_requested.append(symbol)
        if symbol not in {"GBPUSD=X", "AAA"}:
            return pd.DataFrame()
        return pd.DataFrame(
            {"Close": 2 if symbol == "GBPUSD=X" else 10, "Stock Splits": 0},
            index=pd.bdate_range(start, end),
        )

    snapshots = SnapshotStore(tmp_path)
    artifacts = snapshots.artifacts
    stage = AccountNavStage(artifacts, snapshots, tmp_path, history_loader=prices)
    selection = artifacts.put_json(key=SELECTION_KEY, payload={"profiles": ["invest"]}).ref

    def refresh(day, cash):
        account = {
            "fetched_at": f"2026-01-{day:02}T20:00:00Z",
            "cash_gbp": cash,
            "investments_value_gbp": 50,
            "total_value_gbp": 50 + cash,
            "positions": [
                {"ticker": "AAA", "isin": "US0000000001", "quantity": 10, "price_currency": "USD"}
            ],
        }
        source = artifacts.put_json(key="account/invest.json", payload=account).ref
        result = stage.run(
            StageContext(
                job_id="refresh",
                scope="accounts",
                upstream_artifact_ids=(source.artifact_id, selection.artifact_id),
            )
        )
        snapshots.publish(scope="accounts", source="fixture", artifacts=list(result.artifacts))
        refs = {ref.kind: ref for ref in result.artifacts}
        nav = refs["nav_series"]
        content = artifacts.get_bytes(nav.artifact_id).path.read_bytes()
        flows = artifacts.get_json(refs["account_cash_flows"].artifact_id).payload
        return account, content, nav.quality, flows

    refresh(5, 50)
    cash = 50 + amount
    _, missing, quality, flows = refresh(6, cash)
    assert quality.status == "warning" and not flows["verified"]
    prices_requested.clear()
    _, waiting, pending_quality, _ = refresh(7, cash)
    assert not prices_requested
    assert pending_quality.status == "warning" and pending_quality.warnings
    for content in (missing, waiting):
        rows = list(csv.DictReader(io.StringIO(content.decode())))
        assert all(row["ValuationSource"] == "broker_native" for row in rows)
        assert all(row["PerformanceStatus"] == "missing_dated_cash_events" for row in rows)
        assert all(not row["DailyReturn"] for row in rows)

    sidecar = folder / "cash_transactions.json"
    movement = {
        "type": "WITHDRAW" if amount < 0 else "DEPOSIT",
        "amount": amount,
        "currency": "GBP",
        "reference": "delayed",
        "dateTime": "2026-01-06T12:00:00Z",
    }
    sidecar.write_text(json.dumps({"items": [movement]}))
    account, recovered, quality, flows = refresh(8, cash)
    replay = reconstruct_historical_nav(
        export_path=export,
        account=account,
        cash_transactions_path=sidecar,
        previous_nav=waiting,
        history_loader=prices,
    )
    assert replay.performance_eligible
    assert recovered == replay.content
    assert quality.status == "verified" and flows["verified"]
    action = "Withdrawal" if amount < 0 else "Deposit"
    with export.open("a") as ledger:
        ledger.write(f"{action},2026-01-06T12:00:00Z,,,,delayed,,,,,{amount},0,0\n")
    _, next_day, _, next_flows = refresh(9, cash)
    assert next_flows["events"] == flows["events"]
    assert [event["amount_gbp"] for event in flows["events"]] == [100, amount]
    rows = list(csv.DictReader(io.StringIO(next_day.decode())))
    assert [float(row["ExternalFlowGBP"]) for row in rows] == [100, amount, 0, 0, 0]
    assert all(float(row["DailyReturn"]) == 0 for row in rows[1:])
