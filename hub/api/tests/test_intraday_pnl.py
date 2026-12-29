import json

import pytest
from fastapi.testclient import TestClient
from trading_max.analytics.accounts import account_snapshot_metrics, intraday_account_value
from trading_max_api.agent.deps import ALL_ACCOUNT_SCOPES, AssistantDeps
from trading_max_api.agent.facts import mint_slots
from trading_max_api.agent.tools import Scoped, read_portfolio_overview
from trading_max_api.app import create_app
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.config import Settings
from trading_max_api.projections.broker import overlay_live_broker_snapshot

FULL = "2026-08-01T19:00:00Z"
LIVE = "2026-08-01T20:10:00Z"
PNL = "unrealized_profit_loss_gbp"


def _metrics(value, fetched_at):
    position = {"currentValue": value, "totalCost": 100, "unrealizedProfitLoss": value - 100}
    return account_snapshot_metrics(
        "invest",
        {
            "fetched_at_utc": fetched_at,
            "account_summary": {
                "currency": "GBP",
                "totalValue": value,
                "cash": {"availableToTrade": 0},
                "investments": {**position, "realizedProfitLoss": 5},
            },
            "positions": [
                {
                    "instrument": {
                        "ticker": "BE_US_EQ",
                        "name": "Bloom Energy",
                        "isin": "US0937121079",
                        "currency": "GBP",
                    },
                    "quantity": 1,
                    "currentPrice": value,
                    "walletImpact": position,
                }
            ],
        },
    )


@pytest.mark.parametrize(("legacy", "isa_pnl"), [(False, 0), (True, -7)])
@pytest.mark.parametrize("complete", [False, True])
def test_intraday_profit_reaches_dashboard_and_pinned_citations(
    research_root, tmp_path, typed_fixture, legacy, isa_pnl, complete
):
    store = ArtifactStore(tmp_path / "runtime")
    path = next(research_root.rglob("broker_snapshot_metrics.json"))
    broker = json.loads(path.read_text())
    broker["accounts"]["A"] = _metrics(90, FULL).model_dump(mode="json", by_alias=False)
    isa = broker["accounts"]["B"]
    for row in (isa, *isa["positions"]):
        row[PNL] = isa_pnl
        row["total_cost_gbp"] = 700 - isa_pnl
    path.write_text(json.dumps(broker))
    original = typed_fixture(research_root, store)
    previous = store.immutable_snapshots.latest()
    account = intraday_account_value(_metrics(120, LIVE)).model_dump(mode="json", by_alias=False)
    if legacy:
        del account[PNL]
        account["fetched_at_utc"] = account.pop("fetched_at")
    accounts = {"A": account}
    if complete:
        accounts["B"] = {**isa, "fetched_at_utc": LIVE}
    total_pnl = (20 if complete else -10) + isa_pnl
    live = store.immutable_artifacts.put_json(
        key="account/intraday/broker_values.json",
        payload={"generated_at_utc": LIVE, "accounts": accounts},
        kind="account_intraday_value",
        producer_version="test",
    )
    store.immutable_snapshots.publish(
        scope="intraday", source="test", artifacts=[*previous.manifest.artifacts, live]
    )
    manifest = store.latest_manifest()
    app = create_app(Settings(data_root=store.data_root, embedded_worker=True))
    with TestClient(app) as client:

        def lens(view, **params):
            response = client.get(
                f"/v2/dashboard/lens/{view}", params={"detail": "summary", **params}
            )
            response.raise_for_status()
            return response.json()

        for view in ("overview", "holdings-positions"):
            data = lens(view)
            assert data["runId"] == manifest.run_id
            assert all("allocationPct" not in h for h in data["holdings"])
            row = next(h for h in data["holdings"] if h["account"] == "A")
            assert (row["currentValueGbp"], row["pnlGbp"]) == (120, 20)
            assert data["totalValueGbp"] == (920 if complete else 890)
            assert data["totalUnrealizedPnlGbp"] == total_pnl
            by_code = {a["code"]: a["unrealizedPnlGbp"] for a in data["accounts"]}
            assert by_code == {"A": 20, "B": isa_pnl}
        pinned = lens("holdings-positions", run_id=manifest.run_id, account="A")
        assert pinned["runId"] == manifest.run_id
        assert "allocationPct" not in pinned["holdings"][0]
        assert pinned["totalUnrealizedPnlGbp"] == 20
        total = lens("overview", run_id=manifest.run_id, scope="total")
        assert total["citedAccount"]["totalValueGbp"] == data["totalValueGbp"]
        assert total["citedAccount"]["investedGbp"] == data["totalInvestedGbp"]
        assert total["citedAccount"]["unrealizedPnlGbp"] == total_pnl
        for run, expected in ((manifest.run_id, 20), (original.run_id, -10)):
            assert (
                lens("overview", run_id=run, scope="invest")["citedAccount"]["unrealizedPnlGbp"]
                == expected
            )

    deps = AssistantDeps(manifest, ALL_ACCOUNT_SCOPES, store)
    result = read_portfolio_overview(deps, Scoped(scope="invest"))
    mint_slots(deps, "portfolio_overview", result)
    dates = {slot.field: slot.as_of for slot in deps.turn_state.facts.slots.values()}
    assert dates["invested_gbp"] == LIVE
    assert dates["unrealized_pnl_gbp"] == LIVE
    assert dates["realized_pnl_gbp"] == FULL


def test_live_summary_wins_and_legacy_fallback_requires_complete_reconciled_rows():
    original = {"accounts": {"A": _metrics(90, FULL).model_dump(mode="json", by_alias=False)}}
    live = intraday_account_value(_metrics(120, LIVE)).model_dump(mode="json", by_alias=False)

    def merged():
        return overlay_live_broker_snapshot(original, {"accounts": {"A": live}})["accounts"]["A"]

    live[PNL] = "0"
    assert float(merged()[PNL]) == 0
    live["investments_value_gbp"] = "121"
    assert float(merged()[PNL]) == 0
    assert merged()["positions_observed_at"] == FULL
    del live[PNL]
    assert float(merged()[PNL]) == -10
    live["investments_value_gbp"] = "120"
    live["positions"].append({"current_value_gbp": 0})
    assert float(merged()[PNL]) == -10
    live["positions"][-1][PNL] = "NaN"
    assert float(merged()[PNL]) == -10
    live["positions"][-1][PNL] = "-2"
    assert float(merged()[PNL]) == 18
    live["positions_status"] = "unreconciled"
    assert float(merged()[PNL]) == -10
    live["positions_status"] = "verified"
    live["fetched_at"] = "2026-08-01T18:00:00Z"
    assert float(merged()[PNL]) == -10
