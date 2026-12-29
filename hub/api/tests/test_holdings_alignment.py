import json

import pytest
from fastapi.testclient import TestClient
from trading_max.application.research_stages import TypedPublishSnapshotStage
from trading_max_api.app import create_app
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.config import Settings

PATH = "/v2/dashboard/lens/holdings-positions"
LEGACY = "/v1/dashboard/lens/holdings-positions"
BROKER = "account/broker_snapshot_metrics.json"
STATUS = "account/nav/status.json"


def test_partial_holdings_keep_last_aligned_balance_until_recovery(
    tmp_path, research_root, typed_fixture
):
    store = ArtifactStore(tmp_path / "state")
    base_run = typed_fixture(research_root, store).run_id
    stage = TypedPublishSnapshotStage(store.immutable_artifacts, store.immutable_snapshots)
    prior = {ref.key: ref for ref in stage.snapshots.latest().manifest.artifacts}

    def put(key, payload):
        return stage.artifacts.put_json(
            key=key, kind="account", payload=payload, producer_version="test"
        ).ref

    def broker(day, amount):
        return put(
            BROKER,
            {
                "accounts": {
                    code: {
                        "fetched_at": f"2026-08-0{day}T12:00:00Z",
                        "total_value_gbp": amount,
                        "investments_value_gbp": amount,
                        "cash_gbp": 0,
                        "unrealized_profit_loss_gbp": amount - 100,
                        "positions": [{"ticker": code, "current_value_gbp": amount}],
                    }
                    for code in "AB"
                }
            },
        )

    prior[BROKER] = broker(1, 100)
    app = create_app(Settings(data_root=store.data_root, embedded_worker=False))
    with TestClient(app) as client:
        baseline = client.get(LEGACY).json()
        aggregate = client.get("/v1/dashboard").json()
        assert baseline["runId"] == base_run
        for day, value, retained in [(2, 125, True), (3, 100, True), (4, 110, False)]:
            status = {
                "A": {"status": "current"},
                "B": {"status": "retained" if retained else "current"},
            }
            incoming = [broker(day, value), put(STATUS, status)]
            prior.update({ref.key: ref for ref in stage._isolate_nav(incoming, prior)})
            run = stage.snapshots.publish(
                scope="all", source="test", artifacts=list(prior.values())
            ).manifest.run_id
            pin = {"run_id": run, "detail": "summary"}
            live = client.get(PATH).json()
            cited = client.get(PATH, params=pin).json()
            legacy = client.get(LEGACY).json()
            if retained:
                assert legacy == baseline
                assert client.get("/v1/dashboard/lens/overview").json()["runId"] == base_run
                assert client.get("/v1/dashboard").json() == aggregate
                assert client.get(LEGACY, params=pin).status_code == 404
                assert client.get(PATH, params=pin).json() == cited
            else:
                assert legacy == live
                assert client.get(LEGACY, params=pin).json() == cited
            selected = client.get(PATH, params={**pin, "account": "A"}).json()
            overview = client.get("/v1/dashboard/lens/overview", params=pin).json()
            assert selected["totalUnrealizedPnlGbp"] == value - 100
            assert (
                overview["citedAccount"]["unrealizedPnlGbp"]
                == live["totalUnrealizedPnlGbp"]
                == cited["totalUnrealizedPnlGbp"]
                == (0 if retained else 20)
            )
            assert overview["citedAccount"]["investedGbp"] == live["totalInvestedGbp"]
            assert [row.get("allocationPct") for row in live["holdings"]] == (
                [None, None] if retained else [0.5, 0.5]
            )
            assert selected["totalInvestedGbp"] == value
            assert (
                live["totalInvestedGbp"] == cited["totalInvestedGbp"] == (200 if retained else 220)
            )
            assert live["holdings"] == cited["holdings"]
            assert [row["currentValueGbp"] for row in live["holdings"]] == [
                value,
                100 if retained else value,
            ]
            assert selected["holdings"] == [
                row for row in live["holdings"] if row["account"] == "A"
            ]


@pytest.mark.parametrize("missing", [True, False])
def test_single_account_distinguishes_missing_from_empty_legacy_snapshot(
    tmp_path, research_root, typed_fixture, missing
):
    path = research_root / "accounts/outputs/three-account-report/broker_snapshot_metrics.json"
    broker = json.loads(path.read_text())
    if missing:
        del broker["accounts"]["B"]
    else:
        broker["accounts"]["B"].update(total_value_gbp=100, investments_value_gbp=0, positions=[])
    path.write_text(json.dumps(broker))
    store = ArtifactStore(tmp_path / "state")
    run = typed_fixture(research_root, store).run_id
    app = create_app(Settings(data_root=store.data_root, embedded_worker=False))
    with TestClient(app) as client:
        live = client.get(PATH).json()
        selected = client.get(PATH, params={"run_id": run, "detail": "summary", "account": "B"})
        assert live["holdings"][0]["allocationPct"] == pytest.approx(
            1000 / (1200 if missing else 1300)
        )
        summaries = [row for row in live["accounts"] if row["code"] == "B"]
        if missing:
            assert not summaries
            assert selected.status_code == 404
            assert selected.json()["detail"]["code"] == "account_unavailable"
        else:
            assert summaries[0]["investedGbp"] == selected.json()["totalInvestedGbp"] == 0
            assert not selected.json().get("holdings")


@pytest.mark.parametrize("partial", [True, False])
def test_position_weights_require_a_complete_reconciled_observation(
    tmp_path, research_root, typed_fixture, partial
):
    store = ArtifactStore(tmp_path / "state")
    base = typed_fixture(research_root, store)
    broker = store.read_json(base.run_id, BROKER)
    stamp = "2026-08-01T20:10:00Z"
    accounts = {
        code: {
            **row,
            "fetched_at": stamp,
            "positions_status": "verified",
            "checks": {"positions_match_investments": True},
        }
        for code, row in broker["accounts"].items()
    }
    if partial:
        del accounts["B"]
        accounts["A"].update(total_value_gbp=1300, investments_value_gbp=1100)
        accounts["A"]["positions"][0]["current_value_gbp"] = 1100
    else:
        del accounts["B"]["positions"]
    live = store.immutable_artifacts.put_json(
        key="account/intraday/broker_values.json",
        payload={"generated_at_utc": stamp, "accounts": accounts},
        kind="account_intraday_value",
        producer_version="test",
    )
    run = store.immutable_snapshots.publish(
        scope="intraday",
        source="test",
        artifacts=[*store.immutable_snapshots.latest().manifest.artifacts, live],
    ).manifest.run_id
    app = create_app(Settings(data_root=store.data_root, embedded_worker=False))
    with TestClient(app) as client:
        pin = {"run_id": run, "detail": "summary"}
        for params in ({}, pin, {**pin, "account": "A"}):
            lens = client.get(PATH, params=params).json()
            assert lens["positionAsOf"]["A"] == stamp
            if "account" not in params:
                assert lens["totalInvestedGbp"] == 1700
            assert lens["holdings"] and all(
                row.get("allocationPct") is None for row in lens["holdings"]
            )


def test_legacy_weights_require_the_same_account_scope(tmp_path, research_root, typed_fixture):
    store = ArtifactStore(tmp_path / "state")
    base = typed_fixture(research_root, store)
    broker = store.read_json(base.run_id, BROKER)
    del broker["accounts"]["B"]
    broker["accounts"]["A"]["positions_status"] = "unverified"
    refs = {ref.key: ref for ref in store.immutable_snapshots.latest().manifest.artifacts}
    refs[BROKER] = store.immutable_artifacts.put_json(key=BROKER, payload=broker).ref
    store.immutable_snapshots.publish(
        scope="accounts", source="test", artifacts=list(refs.values())
    )
    with TestClient(
        create_app(Settings(data_root=store.data_root, embedded_worker=False))
    ) as client:
        assert client.get(LEGACY).status_code == 503
        assert client.get("/v1/dashboard").status_code == 503
        assert client.get(PATH).json()["holdings"][0].get("allocationPct") is None
        schemas = client.app.openapi()["components"]["schemas"]
        assert "allocationPct" in schemas["Holding"]["required"]
        assert schemas["Holding"]["properties"]["allocationPct"]["type"] == "number"
