import csv

import pytest
from trading_max.application import AccountIntradayNavStage, StageContext
from trading_max.application.account_selection import SELECTION_KEY
from trading_max.application.cfd_stages import CfdAccountStage
from trading_max.application.errors import StageExecutionError
from trading_max.application.live_cash_flows import ledger_digest
from trading_max.application.research_stages import TypedPublishSnapshotStage
from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore
from trading_max.ingestion.cfd_imports import CfdImportStore

from hub.backend.tests.unit.test_live_cash_flows import account, history

DEPOSIT = (
    "Record Type,Date (UTC),Account currency,Transaction ID,Transaction type,"
    "Amount (account currency),Info\n"
    "Transaction,2026-01-01T00:00:00Z,GBP,dep,Deposit,12.50,\n"
)


def selection(store, profile, **extra):
    return store.put_json(
        key=SELECTION_KEY,
        kind="account_selection",
        payload={"profiles": [profile], **extra},
        producer_version="test",
    ).ref


def nav(store, code):
    return store.put_bytes(
        key=f"account/nav/daily_nav_{code}.csv",
        content=b"Date,ExternalFlowGBP\n2026-01-01,-50\n",
        kind="nav_series",
        media_type="text/csv",
        producer_version="test",
    ).ref


@pytest.mark.parametrize("scope", ["accounts", "all", "cfd"])
@pytest.mark.parametrize(
    "profile,code,other,extra",
    [
        ("invest", "a", None, {}),
        ("isa", "b", None, {}),
        ("invest", "a", "isa", {}),
        ("isa", "b", "invest", {}),
        ("isa", "b", "invest", {"sync_errors": {"invest": "broker.sync_failed"}}),
    ],
)
def test_cfd_publishes_with_one_account(tmp_path, scope, profile, code, other, extra):
    store = ContentAddressedArtifactStore(tmp_path / "artifacts")
    snapshots = SnapshotStore(tmp_path)
    inputs = [selection(store, profile, **extra), nav(store, code)]
    if scope == "cfd":
        snapshots.publish(scope="accounts", source="test", artifacts=inputs)
        inputs = []
    data = DEPOSIT
    if other:
        data += f"Transaction,2026-01-01T01:00:00Z,GBP,tr,Transfer,50,From {other}\n"
    CfdImportStore(tmp_path).import_bytes("synthetic.csv", data.encode())
    upstream = tuple(ref.artifact_id for ref in inputs)
    result = CfdAccountStage(tmp_path, store).run(
        StageContext(job_id="test", scope=scope, upstream_artifact_ids=upstream)
    )
    TypedPublishSnapshotStage(store, snapshots).run(
        StageContext(
            job_id="test",
            scope=scope,
            upstream_artifact_ids=upstream + tuple(ref.artifact_id for ref in result.artifacts),
        )
    )
    refs = {ref.key: ref for ref in snapshots.latest().manifest.artifacts}
    with store.get_bytes(refs["account/nav/daily_nav_c.csv"].artifact_id).path.open() as stream:
        row = next(csv.DictReader(stream))
    assert row["CumulativeHouseholdExternalFlowGBP"] == "12.50"
    assert row["HouseholdTransferMatchStatus"] == ("partial" if other else "verified")
    assert row["CumulativeUnmatchedInternalTransferGBP"] == ("50" if other else "0")
    assert row["CumulativeMatchedInternalTransferCounterflowGBP"] == "0"


def test_cfd_does_not_match_disconnected_accounts_retained_nav(tmp_path):
    store = ContentAddressedArtifactStore(tmp_path / "artifacts")
    SnapshotStore(tmp_path).publish(
        scope="accounts",
        source="test",
        artifacts=[selection(store, "isa"), nav(store, "a"), nav(store, "b")],
    )
    data = DEPOSIT + "Transaction,2026-01-01T01:00:00Z,GBP,tr,Transfer,50,From Invest\n"
    CfdImportStore(tmp_path).import_bytes("synthetic.csv", data.encode())
    result = CfdAccountStage(tmp_path, store).run(StageContext(job_id="test", scope="cfd"))
    assert any("invest account flow" in message for message in result.warnings)


@pytest.mark.parametrize("scope", ["accounts", "cfd"])
def test_cfd_still_requires_selected_nav_for_deposit(tmp_path, scope):
    store = ContentAddressedArtifactStore(tmp_path / "artifacts")
    selected = selection(store, "isa")
    previous = [selected, nav(store, "b")] if scope == "accounts" else [selected]
    SnapshotStore(tmp_path).publish(scope="accounts", source="test", artifacts=previous)
    CfdImportStore(tmp_path).import_bytes("synthetic.csv", DEPOSIT.encode())
    upstream = (selected.artifact_id,) if scope == "accounts" else ()
    with pytest.raises(StageExecutionError, match=r"daily_nav_b\.csv") as caught:
        CfdAccountStage(tmp_path, store).run(
            StageContext(job_id="test", scope=scope, upstream_artifact_ids=upstream)
        )
    assert caught.value.code == "account.cfd_nav_dependency_missing"


@pytest.mark.parametrize("prior_valuation", [False, True])
def test_isa_only_live_cash_flow_depends_on_current_snapshot(
    tmp_path, monkeypatch, prior_valuation
):
    import trading_max.application.live_cash_flows as flows

    store = ContentAddressedArtifactStore(tmp_path / "artifacts")
    snapshots = SnapshotStore(tmp_path)
    ledger = tmp_path / "ledger.csv"
    ledger.write_text("synthetic")
    reads = []

    def export(profile, **kwargs):
        reads.append(profile)
        return ledger

    monkeypatch.setattr(flows, "latest_export_path", export)
    seeds = [
        store.put_json(
            key=f"account/nav/cash_flows_{code}.json",
            kind="account_cash_flows",
            producer_version="test",
            payload=history(ledger_digest((ledger, None))).model_dump(mode="json"),
        ).ref
        for code in (("a", "b") if prior_valuation else ("b",))
    ]
    isa_flow = seeds[-1]
    if prior_valuation:
        seeds.append(
            store.put_json(
                key="account/nav/valuation_history.json",
                kind="intraday_nav",
                producer_version="test",
                payload={
                    "generated_at": account()["fetched_at"],
                    "interval_seconds": 600,
                    "retention_days": 210,
                },
            ).ref
        )
    snapshots.publish(scope="accounts", source="test", artifacts=seeds)
    current = store.put_json(
        key="account/intraday/isa.json",
        payload=account("2026-09-17T09:10:00Z"),
        kind="account_intraday_value",
        producer_version="test",
    ).ref
    result = AccountIntradayNavStage(store, snapshots, state_root=tmp_path).run(
        StageContext(
            job_id="test",
            scope="intraday",
            upstream_artifact_ids=(selection(store, "isa").artifact_id, current.artifact_id),
        )
    )
    refs = {ref.key: ref for ref in result.artifacts}
    extended = refs[isa_flow.key]
    assert extended.dependency_artifact_ids == [isa_flow.artifact_id, current.artifact_id]
    assert store.get_json(extended.artifact_id).payload["covered_until"] == "2026-09-17T09:10:00Z"
    assert reads == ["isa"]
