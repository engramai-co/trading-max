from datetime import UTC, datetime
from decimal import Decimal

import pytest
from trading_max.application.account_stages import AccountSnapshotStage
from trading_max.application.broker_stages import BrokerSyncStage
from trading_max.application.broker_sync import BrokerSyncRequest, Trading212BrokerSync
from trading_max.application.errors import StageExecutionError
from trading_max.application.stages import StageContext
from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore
from trading_max.ingestion.brokers.trading212 import (
    ManagedAccountStore,
    Trading212Credentials,
    Trading212Error,
    Trading212HTTPError,
)

from hub.backend.tests.unit.test_trading212_adapter import _FakeClient


class CashAccount(_FakeClient):
    def __init__(self, account_id, amount=100):
        super().__init__(
            {
                "fetched_at_utc": "2026-08-01T12:00:00Z",
                "account_summary": {
                    "id": account_id,
                    "currency": "GBP",
                    "totalValue": amount,
                    "cash": {"availableToTrade": amount},
                    "investments": {
                        "currentValue": 0,
                        "totalCost": 0,
                        "realizedProfitLoss": 0,
                        "unrealizedProfitLoss": 0,
                    },
                },
                "positions": [],
            }
        )
        self.deposit = {"reference": f"deposit-{amount}", "amount": amount, "currency": "GBP"}
        self.cash_reads = []
        self.snapshot_reads = 0

    def snapshot(self, *, include_pending_orders=False):
        self.snapshot_reads += 1
        return self.payload

    def cash_transactions(self, *, stop_references):
        self.cash_reads.append(stop_references)
        return [self.deposit]

    def download_export(self, download_link, destination):
        destination.write_text(
            "Action,Time (UTC),ID,Total,Currency (Total)\n"
            f"Deposit,2026-08-01 10:00:00,{self.deposit['reference']},{self.deposit['amount']},GBP\n"
        )
        return destination


def _service(root, clients, key="synthetic-key", environments=None):
    return Trading212BrokerSync(
        credentials_factory=lambda profile: Trading212Credentials(
            profile=profile,
            api_key=key,
            api_secret="synthetic-secret",
            environment=(environments or {}).get(profile),
        ),
        client_factory=lambda creds, env: clients[creds.profile],
        store_factory=lambda profile: ManagedAccountStore(profile, data_root=root / "trading212"),
    )


@pytest.fixture
def request_today(monkeypatch):
    day = datetime.now(UTC).date()
    monkeypatch.setenv("T212_ENVIRONMENT", "live")
    monkeypatch.setenv("TRADING_MAX_BROKER_EXPORT_START", day.isoformat())
    monkeypatch.setenv("TRADING_MAX_BROKER_EXPORT_FLOOR", day.isoformat())
    return BrokerSyncRequest(profile="invest", export_start=day, export_end=day, history_floor=day)


@pytest.mark.parametrize("intraday", [False, True])
@pytest.mark.parametrize("corrected", ["invest", "isa"])
def test_duplicate_profile_cannot_publish_or_claim_history(
    tmp_path, request_today, intraday, corrected
):
    clients = {"invest": CashAccount(1001), "isa": CashAccount(" 1001 ")}
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    stage = BrokerSyncStage(tmp_path, artifacts, sync=_service(tmp_path, clients))
    context = StageContext(
        job_id="sync",
        scope="intraday" if intraday else "accounts",
        trigger="intraday" if intraday else "on_demand",
    )
    with pytest.raises(StageExecutionError) as caught:
        stage.run(context)
    assert caught.value.code == "broker.duplicate_account"
    assert not caught.value.retryable
    assert "1001" not in str(caught.value)
    assert "Settings" in str(caught.value)
    assert not list((tmp_path / "trading212").rglob("*.json"))
    assert all(not client.requested_export for client in clients.values())

    clients[corrected] = CashAccount(1002)
    for client in clients.values():
        client.snapshot_reads = 0
    result = stage.run(context)
    assert all(client.snapshot_reads == 1 for client in clients.values())
    aggregate = AccountSnapshotStage(tmp_path, artifacts).run(
        StageContext(
            job_id="aggregate",
            scope=context.scope,
            trigger=context.trigger,
            upstream_artifact_ids=tuple(ref.artifact_id for ref in result.artifacts),
        )
    )
    payload = artifacts.get_json(aggregate.artifacts[-1].artifact_id).payload
    assert all("broker_identity" not in item for item in payload["accounts"].values())
    assert sum(Decimal(item["total_value_gbp"]) for item in payload["accounts"].values()) == 200


@pytest.mark.parametrize("intraday", [False, True])
@pytest.mark.parametrize(
    ("account_id", "environment"), [(1002, "live"), (1001, "demo"), (" ", "live")]
)
def test_key_rotation_keeps_only_the_original_history(
    tmp_path, request_today, intraday, account_id, environment
):
    clients = {"invest": CashAccount(1001)}
    _service(tmp_path, clients).sync(request_today)
    clients["invest"] = CashAccount("1001")
    service = _service(tmp_path, clients, "rotated-key")
    service.sync(request_today)
    assert clients["invest"].cash_reads == [frozenset({"deposit-100"})]
    store = service.store_factory("invest")
    assert store.read_cash_transactions() == [clients["invest"].deposit]
    before = {path: path.read_bytes() for path in store.root.rglob("*") if path.is_file()}
    clients["invest"] = CashAccount(account_id, 250)
    with pytest.raises(Trading212Error) as caught:
        if intraday:
            service.snapshot_only("invest", environment=environment)
        else:
            service.sync(request_today.model_copy(update={"environment": environment}))
    assert not caught.value.retryable
    assert not clients["invest"].cash_reads
    assert not clients["invest"].requested_export
    assert before == {path: path.read_bytes() for path in store.root.rglob("*") if path.is_file()}


def test_mismatched_account_cannot_fall_back_to_partial_sync(tmp_path, request_today):
    clients = {"invest": CashAccount(1001), "isa": CashAccount(1002)}
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    stage = BrokerSyncStage(tmp_path, artifacts, sync=_service(tmp_path, clients))
    context = StageContext(job_id="sync", scope="accounts")
    snapshots = SnapshotStore(tmp_path, artifacts=artifacts)
    previous = snapshots.publish(
        scope="accounts", source="synthetic", artifacts=stage.run(context).artifacts
    )
    clients["isa"] = CashAccount(1003, 250)
    with pytest.raises(StageExecutionError) as caught:
        stage.run(context)
    assert caught.value.code == "broker.account_changed"
    assert snapshots.latest().manifest == previous.manifest


def test_offline_rebuild_rejects_duplicates_in_the_same_environment(tmp_path):
    for profile in ("invest", "isa"):
        store = ManagedAccountStore(profile, data_root=tmp_path / "trading212")
        store.write_snapshot({"environment": "live", **CashAccount(1001).payload})
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    stage = AccountSnapshotStage(tmp_path, artifacts)
    context = StageContext(job_id="offline", scope="accounts", skip_sync=True)
    with pytest.raises(StageExecutionError) as caught:
        stage.run(context)
    assert caught.value.code == "broker.duplicate_account"
    store.write_snapshot({"environment": "demo", **CashAccount(1001).payload})
    assert stage.run(context).artifacts


def test_first_intraday_observation_binds_history_before_any_export(tmp_path, request_today):
    clients = {"invest": CashAccount(1001)}
    _service(tmp_path, clients).snapshot_only("invest")
    clients["invest"] = CashAccount(1002)
    with pytest.raises(Trading212Error):
        _service(tmp_path, clients).sync(request_today)
    assert not clients["invest"].cash_reads


def test_unselected_history_does_not_block_an_independent_refresh(tmp_path, request_today):
    clients = {"invest": CashAccount(1001), "isa": CashAccount(1001)}
    service = _service(tmp_path, clients)
    service.sync(request_today)
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    stage = BrokerSyncStage(tmp_path, artifacts, sync=service, profiles=("isa",))
    assert stage.run(StageContext(job_id="sync", scope="accounts")).artifacts


def test_legacy_manifest_blocks_switch_before_cash_read(tmp_path, request_today):
    clients = {"invest": CashAccount(1001)}
    service = _service(tmp_path, clients)
    store = service.store_factory("invest")
    store.manifest_path.write_text(
        '{"profile":"invest","environment":"live","account":{"id":1002}}'
    )
    with pytest.raises(Trading212Error):
        service.sync(request_today)
    assert not clients["invest"].cash_reads


def test_partial_first_sync_cannot_resume_with_another_identity(tmp_path, request_today):
    class Interrupted(CashAccount):
        def wait_for_export(self, report_id):
            raise TimeoutError

    clients = {"invest": Interrupted(1001)}
    with pytest.raises(TimeoutError):
        _service(tmp_path, clients).sync(request_today)
    clients["invest"] = CashAccount(1002)
    service = _service(tmp_path, clients)
    with pytest.raises(Trading212Error):
        service.sync(request_today)
    assert service.store_factory("invest").pending_path.exists()


@pytest.mark.parametrize("account_id", [None, "", False, {}])
def test_online_sync_requires_a_usable_broker_identifier(tmp_path, request_today, account_id):
    clients = {"invest": CashAccount(account_id)}
    with pytest.raises(Trading212Error):
        _service(tmp_path, clients).sync(request_today)
    assert not clients["invest"].cash_reads
    assert not list((tmp_path / "trading212" / "invest").rglob("*.json"))


@pytest.mark.parametrize("orphan", ["cash_transactions.json", "pending_history_2026-08-01.json"])
def test_unknown_history_cannot_be_claimed_by_a_new_account(tmp_path, request_today, orphan):
    service = _service(tmp_path, {"invest": CashAccount(1001)})
    store = service.store_factory("invest")
    path = store.root / orphan
    path.write_text('{"items":[]}')
    with pytest.raises(Trading212Error) as caught:
        service.sync(request_today)
    assert caught.value.code == "broker.account_unverified"
    assert path.read_text() == '{"items":[]}'


def test_snapshot_without_environment_cannot_claim_existing_history(tmp_path, request_today):
    service = _service(tmp_path, {"invest": CashAccount(1001)})
    store = service.store_factory("invest")
    store.write_snapshot(CashAccount(1001).payload)
    with pytest.raises(Trading212Error) as caught:
        service.sync(request_today)
    assert caught.value.code == "broker.account_unverified"


def test_selected_profile_is_not_its_own_duplicate(tmp_path, request_today):
    service = _service(tmp_path, {"invest": CashAccount(1001)})
    request = request_today.model_copy(update={"selected_profiles": ("Invest",)})
    service.sync(request)
    service.sync(request)


@pytest.mark.parametrize("unavailable", ["invest", "isa"])
@pytest.mark.parametrize("intraday", [False, True])
def test_first_snapshot_failure_allows_other_account_to_sync(
    tmp_path, request_today, unavailable, intraday
):
    class Unavailable(CashAccount):
        def snapshot(self, **kwargs):
            if intraday:
                raise Trading212HTTPError(401, "unauthorized")
            raise TimeoutError

    clients = {"invest": CashAccount(1001), "isa": CashAccount(1002)}
    clients[unavailable] = Unavailable(1003)
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    stage = BrokerSyncStage(tmp_path, artifacts, sync=_service(tmp_path, clients))
    scope = "intraday" if intraday else "accounts"
    result = stage.run(StageContext(job_id="sync", scope=scope, trigger=scope))
    selected = artifacts.get_json(result.artifacts[-1].artifact_id).payload
    assert selected["profiles"] == [p for p in clients if p != unavailable]
    error = "broker.intraday_snapshot_failed" if intraday else "broker.sync_failed"
    assert selected["sync_errors"] == {unavailable: error}


@pytest.mark.parametrize("intraday", [False, True])
def test_first_reads_respect_the_profile_environment(tmp_path, request_today, intraday):
    clients = {"invest": CashAccount(1001), "isa": CashAccount(1001)}
    environments = {"invest": "live", "isa": "demo"}
    service = _service(tmp_path, clients, environments=environments)
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    stage = BrokerSyncStage(tmp_path, artifacts, sync=service)
    result = stage.run(
        StageContext(
            job_id="sync",
            scope="intraday" if intraday else "accounts",
            trigger="intraday" if intraday else "on_demand",
        )
    )
    assert [
        artifacts.get_json(ref.artifact_id).payload["environment"] for ref in result.artifacts[:-1]
    ] == ["live", "demo"]
