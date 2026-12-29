from datetime import date
from pathlib import Path

import pytest
from trading_max.analytics.historical_nav import HistoricalNavError, reconstruct_historical_nav
from trading_max.application import BrokerSyncRequest, Trading212BrokerSync
from trading_max.ingestion.brokers.trading212 import (
    ManagedAccountStore,
    Trading212Client,
    Trading212Credentials,
)

from .counterexample_harness import (
    CASH_ONLY_COLUMNS,
    FakeSyncClient,
    history_loader_from_maps,
    invest_row,
    snapshot_payload,
)


@pytest.mark.parametrize("currencies", [("USD", "GBP"), ("GBP", "USD")])
def test_cash_conflict_survives_incremental_replay_until_corrected(tmp_path: Path, currencies):
    transfers = [
        {
            "reference": f"T{i}",
            "type": "TRANSFER",
            "amount": "1.00",
            "currency": "GBP",
            "dateTime": f"2026-11-03T10:{i:02d}:00Z",
        }
        for i in reversed(range(50))
    ]
    deposit = {
        "reference": "DEP",
        "type": "DEPOSIT",
        "amount": "100.00",
        "dateTime": "2026-11-02T10:00:00Z",
    }
    older = [{**deposit, "currency": currency} for currency in currencies]
    pages = []

    class PagedBroker(FakeSyncClient):
        cash_transactions = Trading212Client.cash_transactions

        def _request_json(self, method, path):
            assert method == "GET"
            pages.append(path)
            if "cursor=older" in path:
                return {"items": older}
            return {"items": transfers, "nextPagePath": "cursor=older"}

    client = PagedBroker(
        columns=CASH_ONLY_COLUMNS,
        rows=[invest_row("Deposit", "2026-11-02 10:00:00", "100.00", rid="DEP")],
        snapshot_payload=snapshot_payload(
            fetched_at_utc="2026-11-05T16:00:00Z", cash_gbp="150.00", investments_gbp="0.00"
        ),
    )
    store = ManagedAccountStore("invest", data_root=tmp_path)
    sync = Trading212BrokerSync(
        credentials_factory=lambda profile: Trading212Credentials(
            profile=profile, api_key="synthetic-key", api_secret="synthetic-secret"
        ),
        client_factory=lambda *_: client,
        store_factory=lambda _: store,
    )

    def replay(complete: bool):
        result = sync.sync(
            BrokerSyncRequest(
                profile="invest",
                export_start=date(2026, 11, 1),
                export_end=date(2026, 11, 5),
                history_floor=date(2026, 11, 1),
                complete_history=complete,
            )
        )
        return reconstruct_historical_nav(
            export_path=Path(result.export_path),
            cash_transactions_path=store.cash_transactions_path,
            account={
                "fetched_at": "2026-11-05T16:00:00Z",
                "cash_gbp": 150,
                "total_value_gbp": 150,
                "investments_value_gbp": 0,
                "positions": [],
            },
            history_loader=history_loader_from_maps({}),
        )

    def assert_rejected(complete: bool):
        with pytest.raises(HistoricalNavError, match="USD") as failure:
            replay(complete)
        assert failure.value.code == "account.nav_cash_only_foreign_currency_unsupported"

    assert_rejected(True)
    assert_rejected(False)
    assert len(pages) == 3

    assert_rejected(True)
    older.clear()
    assert_rejected(True)
    transfers.append({**deposit, "currency": "GBP"})
    assert_rejected(False)
    older.append(transfers.pop())
    pages.clear()
    corrected = replay(True)
    assert corrected.cash_flows.verified
    assert replay(False).content == corrected.content
    assert len(pages) == 3
