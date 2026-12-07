"""First-sync acceptance requires both backend readiness and explicit user confirmation."""

import json
import shutil
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from trading_max.application.broker_stages import BrokerSyncStage
from trading_max.application.broker_sync import BrokerSyncResult
from trading_max.application.stages import StageContext, StageRegistry, StageResult
from trading_max.ingestion.brokers.trading212 import (
    BrokerAccountSummary,
    BrokerSnapshot,
    ReconciliationResult,
    Trading212Credentials,
)

from services.api.trading_max_api.artifacts import ArtifactStore
from services.api.trading_max_api.broker_runtime import (
    broker_account_fingerprints_loader,
    broker_profiles_loader,
    broker_secret_fingerprint,
)
from services.api.trading_max_api.credentials import InMemoryCredentialStore, secret_fingerprint
from services.api.trading_max_api.models import IntegrationSummary, JobRecord, JobStatus
from services.api.trading_max_api.routes import local_workspace as local_workspace_route
from services.api.trading_max_api.routes.local_workspace import RECEIPT, router
from services.api.trading_max_api.settings import SettingsRepository
from services.api.trading_max_api.typed_jobs import TypedJobManager
from services.api.trading_max_api.watchlist import WatchlistStore


def _account_fp(credential_fp: str, revision: int, secret: str) -> str:
    return f"{credential_fp}:{revision}:{broker_secret_fingerprint(secret)}"


def _t212_secret(api_key: str, api_secret: str) -> str:
    return json.dumps({"api_key": api_key, "api_secret": api_secret}, separators=(",", ":"))


@pytest.fixture
def local_client(tmp_path):
    root = tmp_path / "local-state"
    root.mkdir()
    now = datetime.now(UTC)
    integration = IntegrationSummary(
        integration_id="trading212:invest",
        provider="trading212",
        profile="invest",
        configured=True,
        enabled=True,
        needs_secret=False,
        credential_fingerprint="test-hash",
        updated_at=now - timedelta(minutes=2),
    )
    job = JobRecord(
        job_id="test-job",
        scope="all",
        skip_sync=False,
        status=JobStatus.SUCCEEDED,
        created_at=now,
        started_at=now,
        snapshot_run_id="test-run",
    )
    app = FastAPI()
    app.include_router(router)
    app.state.settings = SimpleNamespace(
        data_root=root, deployment_mode="local_workstation", api_token="synthetic-token"
    )
    app.state.settings_repository = Mock()
    app.state.settings_repository.list_integrations.return_value = [integration]
    app.state.settings_repository.state_instance_id.return_value = "synthetic-instance-one"
    app.state.credential_store = InMemoryCredentialStore(
        {"trading212:invest": "synthetic-test-secret"}
    )
    app.state.store = Mock()
    app.state.store.latest_manifest.return_value = SimpleNamespace(run_id="test-run")
    app.state.bootstrap_error = None
    jobs = app.state.jobs = Mock()
    jobs.latest_refreshes.return_value = (job, None)
    jobs.active_job_id = None
    jobs.worker_health.return_value = {"healthy": True}
    jobs.queue_health.return_value = {}
    jobs.submit.return_value = job
    jobs.get.return_value = job
    jobs.synced_account_fingerprints.return_value = {
        "invest": _account_fp("test-hash", 1, "synthetic-test-secret")
    }
    with TestClient(app) as client:
        yield client, app, job


def test_valid_sync_requires_explicit_confirmation_and_keeps_no_secrets(local_client):
    client, app, _job = local_client
    state = client.get("/v1/local-workspace").json()
    assert state["name"] == "local-state"
    assert state["path"] == str(app.state.settings.data_root.resolve())
    assert state["canConfirm"] and not state["confirmed"]
    assert client.post("/v1/local-workspace/confirm", json={"runId": "test-run"}).status_code == 401
    assert client.post("/v1/local-workspace/refresh", json={}).status_code == 401
    result = client.post(
        "/v1/local-workspace/confirm",
        json={"runId": "test-run"},
        headers={"Authorization": "Bearer synthetic-token"},
    )
    assert result.status_code == 200 and result.json()["confirmed"]
    receipt = app.state.settings.data_root / RECEIPT
    assert "synthetic-test-secret" not in receipt.read_text()
    assert receipt.stat().st_mode & 0o777 == 0o600
    saved = json.loads(receipt.read_text())
    assert saved["state_instance_id"] == "synthetic-instance-one"
    app.state.store.latest_manifest.return_value = SimpleNamespace(run_id="later-run")
    assert client.get("/v1/local-workspace").json()["confirmed"]
    app.state.credential_store.values.clear()
    state = client.get("/v1/local-workspace").json()
    assert not state["confirmed"] and not state["connectedAccounts"]


def test_confirmation_receipt_is_bound_to_state_root_and_account_fingerprints(
    local_client, tmp_path
):
    client, app, _job = local_client
    result = client.post(
        "/v1/local-workspace/confirm",
        json={"runId": "test-run"},
        headers={"Authorization": "Bearer synthetic-token"},
    )
    assert result.status_code == 200 and result.json()["confirmed"]
    receipt_path = app.state.settings.data_root / RECEIPT
    saved_receipt = json.loads(receipt_path.read_text())

    app.state.credential_store.values["trading212:invest"] = "synthetic-other-secret"
    assert not client.get("/v1/local-workspace").json()["confirmed"]
    app.state.credential_store.values["trading212:invest"] = "synthetic-test-secret"
    assert client.get("/v1/local-workspace").json()["confirmed"]

    app.state.settings_repository.list_integrations.return_value[
        0
    ].credential_fingerprint = "other-hash"
    assert not client.get("/v1/local-workspace").json()["confirmed"]
    app.state.settings_repository.list_integrations.return_value[
        0
    ].credential_fingerprint = "test-hash"
    assert client.get("/v1/local-workspace").json()["confirmed"]

    app.state.settings_repository.list_integrations.return_value[0].revision = 2
    assert not client.get("/v1/local-workspace").json()["confirmed"]
    app.state.settings_repository.list_integrations.return_value[0].revision = 1
    assert client.get("/v1/local-workspace").json()["confirmed"]

    app.state.store.latest_manifest.return_value = None
    assert not client.get("/v1/local-workspace").json()["confirmed"]
    app.state.store.latest_manifest.return_value = SimpleNamespace(run_id="test-run")
    assert client.get("/v1/local-workspace").json()["confirmed"]

    other_root = tmp_path / "other-state"
    other_root.mkdir()
    (other_root / RECEIPT).write_text(json.dumps(saved_receipt))
    app.state.settings.data_root = other_root
    assert not client.get("/v1/local-workspace").json()["confirmed"]


def test_confirmation_receipt_is_bound_to_credential_service(local_client):
    client, app, _job = local_client
    app.state.credential_store.service = "com.engram.trading-max.synthetic.one"
    result = client.post(
        "/v1/local-workspace/confirm",
        json={"runId": "test-run"},
        headers={"Authorization": "Bearer synthetic-token"},
    )
    assert result.status_code == 200 and result.json()["confirmed"]
    app.state.credential_store.service = "com.engram.trading-max.synthetic.two"
    assert not client.get("/v1/local-workspace").json()["confirmed"]


def test_disconnecting_account_blocks_confirming_old_dual_account_run(local_client):
    client, app, _job = local_client
    now = datetime.now(UTC)
    invest = app.state.settings_repository.list_integrations.return_value[0]
    isa = IntegrationSummary(
        integration_id="trading212:isa",
        provider="trading212",
        profile="isa",
        configured=True,
        enabled=True,
        needs_secret=False,
        credential_fingerprint="isa-hash",
        updated_at=now - timedelta(minutes=2),
    )
    app.state.settings_repository.list_integrations.return_value = [invest, isa]
    app.state.credential_store.values["trading212:isa"] = "synthetic-isa-secret"
    app.state.jobs.synced_account_fingerprints.return_value = {
        "invest": _account_fp("test-hash", 1, "synthetic-test-secret"),
        "isa": _account_fp("isa-hash", 1, "synthetic-isa-secret"),
    }

    first = client.post(
        "/v1/local-workspace/confirm",
        json={"runId": "test-run"},
        headers={"Authorization": "Bearer synthetic-token"},
    )
    assert first.status_code == 200 and first.json()["confirmed"]

    app.state.settings_repository.list_integrations.return_value = [invest]
    del app.state.credential_store.values["trading212:isa"]

    after = client.get("/v1/local-workspace").json()
    assert not after["confirmed"]
    assert not after["canConfirm"]
    reconfirm = client.post(
        "/v1/local-workspace/confirm",
        json={"runId": "test-run"},
        headers={"Authorization": "Bearer synthetic-token"},
    )
    assert reconfirm.status_code == 409
    assert not client.get("/v1/local-workspace").json()["confirmed"]


def test_replacing_secret_in_credential_store_blocks_confirming_old_run(local_client):
    client, app, _job = local_client
    app.state.credential_store.values["trading212:invest"] = "synthetic-rotated-secret"

    status = client.get("/v1/local-workspace").json()
    assert not status["canConfirm"]
    assert not status["confirmed"]
    response = client.post(
        "/v1/local-workspace/confirm",
        json={"runId": "test-run"},
        headers={"Authorization": "Bearer synthetic-token"},
    )
    assert response.status_code == 409
    assert not (app.state.settings.data_root / RECEIPT).exists()


@pytest.mark.parametrize("change_point", ["before_replace", "after_replace"])
def test_concurrent_account_change_during_confirm_returns_409_and_never_confirms_new_account(
    local_client, monkeypatch, change_point
):
    client, app, _job = local_client
    original_evaluate = local_workspace_route._evaluate_workspace
    calls = 0

    def racing_evaluate(request):
        nonlocal calls
        calls += 1
        trigger_call = 2 if change_point == "before_replace" else 3
        if calls == trigger_call:
            app.state.credential_store.values["trading212:invest"] = "synthetic-concurrent-secret"
            app.state.settings_repository.list_integrations.return_value[0].revision = 2
            app.state.settings_repository.list_integrations.return_value[
                0
            ].credential_fingerprint = "new-hash"
            app.state.settings_repository.list_integrations.return_value[0].updated_at = (
                datetime.now(UTC) + timedelta(seconds=5)
            )
        return original_evaluate(request)

    monkeypatch.setattr(local_workspace_route, "_evaluate_workspace", racing_evaluate)

    response = client.post(
        "/v1/local-workspace/confirm",
        json={"runId": "test-run"},
        headers={"Authorization": "Bearer synthetic-token"},
    )
    assert response.status_code == 409
    assert not (app.state.settings.data_root / RECEIPT).exists()
    state = client.get("/v1/local-workspace").json()
    assert not state["confirmed"]
    assert not state["canConfirm"]


def test_rebuilt_state_database_at_same_path_does_not_inherit_old_receipt(tmp_path):
    state_root = tmp_path / "same-workspace-path"
    state_root.mkdir()
    secret = _t212_secret("synthetic-key", "synthetic-secret")
    cred_fp = secret_fingerprint(secret)
    now = datetime.now(UTC)

    def build_app(run_id: str, synced: dict[str, str] | None, *, save_account: bool = True):
        repo = SettingsRepository(state_root)
        if save_account:
            repo.save_integration(
                provider="trading212",
                profile="invest",
                enabled=True,
                model=None,
                base_url=None,
                credential_fingerprint=cred_fp,
                test_status="succeeded",
            )
        job = JobRecord(
            job_id=f"job-{run_id}",
            scope="all",
            skip_sync=False,
            status=JobStatus.SUCCEEDED,
            created_at=now + timedelta(minutes=1),
            started_at=now + timedelta(minutes=1),
            snapshot_run_id=run_id,
        )
        app = FastAPI()
        app.include_router(router)
        app.state.settings = SimpleNamespace(
            data_root=state_root,
            deployment_mode="local_workstation",
            api_token="synthetic-token",
        )
        app.state.settings_repository = repo
        app.state.credential_store = InMemoryCredentialStore({"trading212:invest": secret})
        app.state.store = Mock()
        app.state.store.latest_manifest.return_value = SimpleNamespace(run_id=run_id)
        app.state.bootstrap_error = None
        jobs = app.state.jobs = Mock()
        jobs.latest_refreshes.return_value = (job, None)
        jobs.active_job_id = None
        jobs.worker_health.return_value = {"healthy": True}
        jobs.queue_health.return_value = {}
        jobs.synced_account_fingerprints.return_value = synced
        return app, repo

    expected_fp = {"invest": _account_fp(cred_fp, 1, secret)}
    app1, repo1 = build_app("run-initial", expected_fp)
    try:
        with TestClient(app1) as client:
            confirm = client.post(
                "/v1/local-workspace/confirm",
                json={"runId": "run-initial"},
                headers={"Authorization": "Bearer synthetic-token"},
            )
            assert confirm.status_code == 200 and confirm.json()["confirmed"]
            first_instance_id = repo1.state_instance_id()
            copied_receipt = (state_root / RECEIPT).read_text()
            assert json.loads(copied_receipt)["state_instance_id"] == first_instance_id

            app1.state.store.latest_manifest.return_value = SimpleNamespace(run_id="run-later")
            assert client.get("/v1/local-workspace").json()["confirmed"]
    finally:
        repo1.close()

    app_restarted, repo_restarted = build_app("run-later", expected_fp, save_account=False)
    try:
        assert repo_restarted.state_instance_id() == first_instance_id
        with TestClient(app_restarted) as client:
            assert client.get("/v1/local-workspace").json()["confirmed"]
    finally:
        repo_restarted.close()

    shutil.rmtree(state_root)
    state_root.mkdir()
    (state_root / RECEIPT).write_text(copied_receipt)

    app_rebuilt, repo_rebuilt = build_app("run-other", None)
    try:
        assert repo_rebuilt.state_instance_id() != first_instance_id
        with TestClient(app_rebuilt) as client:
            rebuilt_status = client.get("/v1/local-workspace").json()
            assert not rebuilt_status["confirmed"]
            assert not rebuilt_status["canConfirm"]
    finally:
        repo_rebuilt.close()


def test_real_worker_records_synced_fingerprints_and_rejects_stale_confirmations(tmp_path):
    state_root = tmp_path / "worker-workspace"
    state_root.mkdir()
    store = ArtifactStore(state_root)
    watchlist = WatchlistStore(state_root)
    preferences = SettingsRepository(state_root)
    invest_secret = _t212_secret("synthetic-invest-key", "synthetic-invest-secret")
    isa_secret = _t212_secret("synthetic-isa-key", "synthetic-isa-secret")
    credentials = InMemoryCredentialStore(
        {
            "trading212:invest": invest_secret,
            "trading212:isa": isa_secret,
        }
    )
    preferences.save_integration(
        provider="trading212",
        profile="invest",
        enabled=True,
        model=None,
        base_url=None,
        credential_fingerprint=secret_fingerprint(invest_secret),
        test_status="succeeded",
    )
    preferences.save_integration(
        provider="trading212",
        profile="isa",
        enabled=True,
        model=None,
        base_url=None,
        credential_fingerprint=secret_fingerprint(isa_secret),
        test_status="succeeded",
    )

    class FakeBrokerSync:
        def sync(self, request):
            raw = credentials.get(f"trading212:{request.profile}")
            assert raw is not None
            parsed = json.loads(raw)
            creds = Trading212Credentials(
                profile=request.profile,
                api_key=parsed["api_key"],
                api_secret=parsed["api_secret"],
            )
            snapshot = BrokerSnapshot(
                profile=request.profile,
                environment="live",
                fetched_at=datetime.now(UTC),
                account=BrokerAccountSummary(
                    currency="GBP",
                    total_value=Decimal("100"),
                    cash_available=Decimal("100"),
                    investments_value=Decimal("0"),
                    investments_cost=Decimal("0"),
                    realized_profit_loss=Decimal("0"),
                    unrealized_profit_loss=Decimal("0"),
                ),
                positions=[],
            )
            return BrokerSyncResult(
                profile=request.profile,
                environment="live",
                snapshot_path=str(state_root / f"{request.profile}.json"),
                export_path=str(state_root / f"{request.profile}.csv"),
                snapshot=snapshot,
                reconciliation=ReconciliationResult(
                    status="verified",
                    checked_at=datetime.now(UTC),
                    tolerance=Decimal("0"),
                    ledger_instruments=0,
                    api_instruments=0,
                ),
                credential_fingerprint=creds.fingerprint(),
            )

    class PublishStage:
        name = "snapshot.publish"
        version = "snapshot-v2"
        dependencies: tuple[str, ...] = ()

        def run(self, context: StageContext) -> StageResult:
            artifacts = [
                store.immutable_artifacts.get_ref(aid) for aid in context.upstream_artifact_ids
            ]
            published = store.immutable_snapshots.publish(
                scope=context.scope,
                source=f"{context.trigger}:{context.job_id}",
                artifacts=artifacts,
                prepare=context.prepare_publication,
            )
            return StageResult(metadata={"snapshot_run_id": published.manifest.run_id})

    jobs = TypedJobManager(
        store,
        watchlist,
        broker_profiles_loader=broker_profiles_loader(
            preferences, deployment_mode="local_workstation"
        ),
        broker_account_fingerprints_loader=broker_account_fingerprints_loader(
            preferences, credentials
        ),
    )
    try:
        broker_stage = BrokerSyncStage(
            state_root,
            store.immutable_artifacts,
            sync=FakeBrokerSync(),
            profiles_loader=broker_profiles_loader(
                preferences, deployment_mode="local_workstation"
            ),
            account_fingerprints_loader=broker_account_fingerprints_loader(
                preferences, credentials
            ),
        )
        jobs.registry = StageRegistry([broker_stage, PublishStage()])
        worker = jobs._build_worker(worker_id="synthetic-worker", lease_seconds=60)

        def run_account_sync() -> str:
            queued = jobs.queue.enqueue(
                "accounts",
                trigger="on_demand",
                skip_sync=False,
                stages=[
                    ("broker.sync", broker_stage.version),
                    ("snapshot.publish", PublishStage.version),
                ],
            )
            assert worker.run_once()
            finished = jobs.get(queued.job_id)
            assert finished.status == JobStatus.SUCCEEDED
            assert finished.snapshot_run_id
            return finished.snapshot_run_id

        app = FastAPI()
        app.include_router(router)
        app.state.settings = SimpleNamespace(
            data_root=state_root,
            deployment_mode="local_workstation",
            api_token="synthetic-token",
        )
        app.state.settings_repository = preferences
        app.state.credential_store = credentials
        app.state.store = store
        app.state.bootstrap_error = None
        app.state.jobs = jobs

        with TestClient(app) as client:
            first_run = run_account_sync()
            status = client.get("/v1/local-workspace").json()
            assert status["connectedAccounts"] == ["invest", "isa"]
            assert status["canConfirm"] and not status["confirmed"]

            confirmed = client.post(
                "/v1/local-workspace/confirm",
                json={"runId": first_run},
                headers={"Authorization": "Bearer synthetic-token"},
            )
            assert confirmed.status_code == 200 and confirmed.json()["confirmed"]

            preferences.remove_integration(provider="trading212", profile="isa")
            credentials.delete("trading212:isa")
            after_disconnect = client.get("/v1/local-workspace").json()
            assert after_disconnect["connectedAccounts"] == ["invest"]
            assert not after_disconnect["confirmed"]
            assert not after_disconnect["canConfirm"]
            assert (
                client.post(
                    "/v1/local-workspace/confirm",
                    json={"runId": first_run},
                    headers={"Authorization": "Bearer synthetic-token"},
                ).status_code
                == 409
            )

            second_run = run_account_sync()
            assert client.get("/v1/local-workspace").json()["canConfirm"]
            credentials.put(
                "trading212:invest",
                _t212_secret("synthetic-invest-key", "synthetic-new-secret"),
            )
            assert not client.get("/v1/local-workspace").json()["canConfirm"]
            assert (
                client.post(
                    "/v1/local-workspace/confirm",
                    json={"runId": second_run},
                    headers={"Authorization": "Bearer synthetic-token"},
                ).status_code
                == 409
            )

            third_run = run_account_sync()
            final = client.post(
                "/v1/local-workspace/confirm",
                json={"runId": third_run},
                headers={"Authorization": "Bearer synthetic-token"},
            )
            assert final.status_code == 200 and final.json()["confirmed"]
    finally:
        jobs.close()
        preferences.close()


@pytest.mark.parametrize(
    "failure",
    ["worker", "failed", "running", "research", "skip", "stale-run", "rotated-key", "no-synced"],
)
def test_incomplete_or_old_data_never_passes_acceptance(local_client, failure):
    client, app, job = local_client
    if failure == "worker":
        app.state.jobs.worker_health.return_value = {"healthy": False}
    if failure == "failed":
        job.status = JobStatus.FAILED
    if failure == "running":
        app.state.jobs.active_job_id = "test-job"
    if failure == "research":
        job.scope = "research"
    if failure == "skip":
        job.skip_sync = True
    if failure == "stale-run":
        job.snapshot_run_id = "old-run"
    if failure == "rotated-key":
        app.state.settings_repository.list_integrations.return_value[0].updated_at = datetime.now(
            UTC
        ) + timedelta(minutes=1)
    if failure == "no-synced":
        app.state.jobs.synced_account_fingerprints.return_value = None
    assert not client.get("/v1/local-workspace").json()["canConfirm"]
    response = client.post(
        "/v1/local-workspace/confirm",
        json={"runId": "test-run"},
        headers={"Authorization": "Bearer synthetic-token"},
    )
    assert response.status_code == 409
    assert not (app.state.settings.data_root / RECEIPT).exists()


def test_refresh_resumes_active_job_without_submitting_again(local_client):
    client, app, _ = local_client
    app.state.jobs.active_job_id = "existing"
    response = client.post(
        "/v1/local-workspace/refresh", json={}, headers={"Authorization": "Bearer synthetic-token"}
    )
    assert response.status_code == 202
    app.state.jobs.submit.assert_not_called()
    app.state.jobs.active_job_id = None
    response = client.post(
        "/v1/local-workspace/refresh", json={}, headers={"Authorization": "Bearer synthetic-token"}
    )
    assert response.status_code == 202
    app.state.jobs.submit.assert_called_once_with(
        "all", skip_sync=False, tickers=[], trigger="on_demand"
    )


def test_workspace_api_absent_in_personal_tailnet_mode(local_client):
    client, app, _ = local_client
    app.state.settings.deployment_mode = "personal_tailnet"
    assert client.get("/v1/local-workspace").status_code == 404
    assert (
        client.post(
            "/v1/local-workspace/confirm",
            json={"runId": "test-run"},
            headers={"Authorization": "Bearer synthetic-token"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/v1/local-workspace/refresh",
            json={},
            headers={"Authorization": "Bearer synthetic-token"},
        ).status_code
        == 404
    )
