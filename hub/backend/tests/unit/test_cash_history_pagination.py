from datetime import date
from itertools import count
from pathlib import Path

import httpx
import pandas as pd
import pytest
from trading_max.analytics import account_snapshot_metrics
from trading_max.analytics.historical_nav import reconstruct_historical_nav
from trading_max.application import BrokerSyncRequest, Trading212BrokerSync
from trading_max.ingestion.brokers.trading212 import (
    ManagedAccountStore,
    Trading212Client,
    Trading212Credentials,
)


@pytest.mark.parametrize(
    ("cached", "transfer_page", "expected_pages", "verified"),
    [
        pytest.param(False, 2, [1, 2], True, id="empty-cache"),
        pytest.param(True, 2, [1], False, id="transfer-beyond-overlap"),
        pytest.param(True, 1, [1], True, id="transfer-on-overlap"),
    ],
)
def test_cash_history_verification_at_page_boundary(
    tmp_path, cached, transfer_page, expected_pages, verified
):
    deposits = [
        {
            "type": "DEPOSIT",
            "reference": f"deposit-{i}",
            "dateTime": f"2026-01-06T10:{i:02}:00Z",
            "currency": "GBP",
            "amount": 2,
        }
        for i in reversed(range(50))
    ]
    transfer = {
        "type": "TRANSFER",
        "reference": "transfer",
        "dateTime": "2026-01-07T10:00:00Z" if transfer_page == 1 else "2026-01-05T10:00:00Z",
        "currency": "GBP",
        "amount": 50,
    }
    items = [transfer, *deposits] if transfer_page == 1 else [*deposits, transfer]
    pages = []
    next_page = (
        "/api/v0/equity/history/transactions?limit=50&cursor=older&time=2026-01-06T10:00:00Z"
    )

    def transactions(request):
        assert request.url.path.endswith("/history/transactions")
        page = 2 if request.url.params.get("cursor") == "older" else 1
        if page == 2:
            assert request.url.raw_path == next_page.encode()
        pages.append(page)
        return httpx.Response(
            200,
            json={
                "items": items[:50] if page == 1 else items[50:],
                "nextPagePath": next_page if page == 1 else None,
            },
        )

    store = ManagedAccountStore("invest", data_root=tmp_path)
    store.bind_account("demo", 1, ())
    if cached:
        store.write_cash_transactions(deposits)
    start, end = date(2026, 1, 5), date(2026, 1, 7)
    store.export_destination(report_id=1, start=start, end=end).write_text(
        "Action,Time (UTC),Total,Currency (Total),ID\n"
        + "".join(f"Deposit,{row['dateTime']},2,GBP,{row['reference']}\n" for row in deposits)
    )
    snapshot = {
        "fetched_at_utc": "2026-01-07T18:00:00Z",
        "positions": [],
        "account_summary": {
            "id": 1,
            "currency": "GBP",
            "totalValue": 150,
            "cash": {"availableToTrade": 150},
            "investments": {
                "currentValue": 0,
                "totalCost": 0,
                "realizedProfitLoss": 0,
                "unrealizedProfitLoss": 0,
            },
        },
    }
    credentials = Trading212Credentials(
        profile="invest", api_key="key", api_secret="synthetic-secret"
    )
    request = BrokerSyncRequest(
        profile="invest",
        export_start=start,
        export_end=end,
        history_floor=start,
        complete_history=True,
    )
    with httpx.Client(transport=httpx.MockTransport(transactions)) as http:
        client = Trading212Client(
            credentials, environment="demo", http_client=http, monotonic=count(step=10).__next__
        )
        sync = Trading212BrokerSync().sync(
            request, prepared=(credentials, "demo", store, client, snapshot)
        )

    replay = reconstruct_historical_nav(
        export_path=Path(sync.export_path),
        account=account_snapshot_metrics("invest", sync.snapshot).model_dump(by_alias=False),
        cash_transactions_path=store.cash_transactions_path,
        history_loader=lambda *_: pd.DataFrame(),
    )
    assert sync.reconciliation.status == "verified"
    assert pages == expected_pages
    assert store.read_cash_transactions() == (items if verified else deposits)
    assert replay.terminal_cash_gap_gbp == (0 if verified else 50)
    assert replay.cash_flows.verified is verified
    assert replay.performance_eligible is verified
