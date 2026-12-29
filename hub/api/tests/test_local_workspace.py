"""First-sync acceptance requires both backend readiness and explicit user confirmation."""

import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from trading_max.analytics.historical_nav import HistoricalNavError
from trading_max.application.account_selection import ACCOUNT_PROFILES, SELECTION_KEY
from trading_max.application.account_stages import AccountSnapshotStage
from trading_max.application.broker_stages import BrokerSyncStage
from trading_max.application.broker_sync import BrokerSyncResult, Trading212BrokerSync
from trading_max.application.errors import StageExecutionError
from trading_max.application.nav_stages import AccountNavStage
from trading_max.application.research_stages import TypedPublishSnapshotStage
from trading_max.application.stages import StageContext, StageRegistry
from trading_max.credentials import DEFAULT_CREDENTIAL_SERVICE, CredentialReadTimeout
from trading_max.ingestion.brokers.trading212 import (
    BrokerAccountSummary,
    BrokerSnapshot,
    ManagedAccountStore,
    ReconciliationResult,
    Trading212Credentials,
)
from trading_max_api import worker_main
from trading_max_api.app import create_app
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.broker_runtime import (
    broker_account_fingerprints_loader,
    broker_profiles_loader,
    broker_secret_fingerprint,
)
from trading_max_api.config import Settings
from trading_max_api.credentials import InMemoryCredentialStore, secret_fingerprint
from trading_max_api.models import IntegrationSummary, JobRecord, JobStatus
from trading_max_api.routes import local_workspace as local_workspace_route
from trading_max_api.routes.local_workspace import RECEIPT, router
from trading_max_api.settings import SettingsRepository
from trading_max_api.typed_jobs import TypedJobManager, _synced_account_fingerprints
from trading_max_api.watchlist import WatchlistStore


def _account_fp(credential_fp: str, revision: int, secret: str) -> str:
    return f"{credential_fp}:{revision}:{broker_secret_fingerprint(secret)}"


def _t212_secret(api_key: str, api_secret: str) -> str:
    return json.dumps({"api_key": api_key, "api_secret": api_secret}, separators=(",", ":"))


_SYNTHETIC_CSV_HEADER = (
    "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
    "Exchange rate,Total,Currency conversion fee\n"
)


class _CountingCredentialStore(InMemoryCredentialStore):
    def __init__(self, values=None):
        super().__init__(values)
        self.get_calls: list[str] = []

    def get(self, reference: str) -> str | None:
        self.get_calls.append(reference)
        return super().get(reference)


class _SyntheticBrokerClient:
    def __init__(self, profile: str, *, fetched_at_utc: str = "2026-08-01T12:00:00Z") -> None:
        self.profile = profile
        self.fetched_at_utc = fetched_at_utc

    def __enter__(self):
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def snapshot(self, *, include_pending_orders: bool = False) -> dict:
        return {
            "fetched_at_utc": self.fetched_at_utc,
            "account_summary": {
                "id": 101 if self.profile == "invest" else 102,
                "currency": "GBP",
                "totalValue": 100,
                "cash": {"availableToTrade": 100},
                "investments": {
                    "currentValue": 0,
                    "totalCost": 0,
                    "realizedProfitLoss": 0,
                    "unrealizedProfitLoss": 0,
                },
            },
            "positions": [],
        }

    def cash_transactions(self, *, stop_references: frozenset[str] = frozenset()) -> list[dict]:
        return []

    def request_export(self, time_from, time_to) -> int:
        return 11 if self.profile == "invest" else 12

    def wait_for_export(self, report_id: int) -> dict:
        return {"reportId": report_id, "status": "Finished", "downloadLink": "synthetic"}

    def download_export(self, download_link: str, destination):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(_SYNTHETIC_CSV_HEADER, encoding="utf-8")
        return destination


def _real_broker_sync(state_root, credentials, *, synced_profiles: list[str] | None = None):
    def load_credentials(profile: str) -> Trading212Credentials:
        raw = credentials.get(f"trading212:{profile}")
        assert raw is not None
        parsed = json.loads(raw)
        if synced_profiles is not None:
            synced_profiles.append(profile)
        return Trading212Credentials(
            profile=profile,
            api_key=parsed["api_key"],
            api_secret=parsed["api_secret"],
        )

    return Trading212BrokerSync(
        credentials_factory=load_credentials,
        client_factory=lambda creds, _env: _SyntheticBrokerClient(creds.profile),
        store_factory=lambda profile: ManagedAccountStore(
            profile, data_root=state_root / "trading212"
        ),
    )


def _synthetic_broker_result(
    state_root,
    profile: str,
    *,
    credential_fingerprint: str | None,
    total: Decimal = Decimal("100"),
) -> BrokerSyncResult:
    snapshot = BrokerSnapshot(
        profile=profile,
        environment="live",
        fetched_at=datetime.now(UTC),
        account=BrokerAccountSummary(
            currency="GBP",
            total_value=total,
            cash_available=total,
            investments_value=Decimal("0"),
            investments_cost=Decimal("0"),
            realized_profit_loss=Decimal("0"),
            unrealized_profit_loss=Decimal("0"),
        ),
        positions=[],
    )
    return BrokerSyncResult(
        profile=profile,
        environment="live",
        snapshot_path=str(state_root / f"{profile}.json"),
        export_path=str(state_root / f"{profile}.csv"),
        snapshot=snapshot,
        reconciliation=ReconciliationResult(
            status="verified",
            checked_at=datetime.now(UTC),
            tolerance=Decimal("0"),
            ledger_instruments=0,
            api_instruments=0,
        ),
        credential_fingerprint=credential_fingerprint,
    )


def _stub_legacy_keychain(monkeypatch, entries: dict[tuple[str, str], str] | None = None) -> None:
    store = entries if entries is not None else {}

    def lookup(service: str, account: str) -> str | None:
        return store.get((service, account))

    def fake_security(arguments: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 44, "", "item not found")

    monkeypatch.setitem(sys.modules, "keyring", SimpleNamespace(get_password=lookup))
    monkeypatch.setattr(subprocess, "run", fake_security)


def publish_balances(store, profiles, *, source, overrides=None):
    artifacts = store.immutable_artifacts
    stamp = "2026-08-01T12:00:00Z"
    balances = {}
    nav = {}
    payloads = {SELECTION_KEY: {"profiles": list(profiles)}}
    raw = []
    for code, profile in ACCOUNT_PROFILES:
        if profile not in profiles:
            continue
        snapshot = artifacts.put_json(
            key=f"raw/trading212/{profile}.json",
            payload={"profile": profile, "fetched_at": stamp, "account": {"total_value": "100"}},
        )
        raw.append(snapshot)
        account = {
            "profile": profile,
            "fetched_at": stamp,
            "total_value_gbp": "100",
            "source": f"artifact:{snapshot.ref.artifact_id}",
        }
        payloads[f"account/{profile}.json"] = account
        balances[code] = account
        nav[code] = {"status": "current", "asOf": stamp}
    payloads["account/broker_snapshot_metrics.json"] = {"accounts": balances}
    payloads["account/nav/status.json"] = nav
    payloads.update(overrides or {})
    return store.publish_typed(
        scope="accounts",
        source=source,
        artifacts=raw
        + [
            artifacts.put_json(key=key, payload=payload)
            for key, payload in payloads.items()
            if payload is not None
        ],
    )


def _mock_publication(root, job, profiles=("invest",), **overrides):
    store = ArtifactStore(root)
    manifest = publish_balances(
        store, profiles, source=f"{job.trigger}:{job.job_id}", overrides=overrides
    ).model_copy(update={"run_id": job.snapshot_run_id})
    store.latest_manifest = Mock(return_value=manifest)
    store.load_manifest = Mock(return_value=manifest)
    return store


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
    app.state.store = _mock_publication(root, job)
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

    app.state.store = _mock_publication(app.state.settings.data_root, _job, ("invest", "isa"))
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


@pytest.mark.parametrize("change_point", ["before_replace", "after_replace", "new_run"])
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
        if calls == trigger_call and change_point == "new_run":
            app.state.store.latest_manifest.return_value = SimpleNamespace(run_id="later-run")
        elif calls == trigger_call:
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
        app.state.store = _mock_publication(state_root, job)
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


def _account_refresh_stages(store, broker_stage, publish_stage):
    return [
        broker_stage,
        AccountSnapshotStage(store.data_root, store.immutable_artifacts),
        AccountNavStage(store.immutable_artifacts, store.immutable_snapshots),
        publish_stage,
    ]


def test_real_worker_records_synced_fingerprints_and_rejects_stale_confirmations(
    tmp_path, monkeypatch
):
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

    total = Decimal("100")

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
            return _synthetic_broker_result(
                state_root, request.profile, credential_fingerprint=creds.fingerprint(), total=total
            )

    jobs = TypedJobManager(
        store,
        watchlist,
        broker_profiles_loader=broker_profiles_loader(
            preferences, credentials, deployment_mode="local_workstation"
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
                preferences, credentials, deployment_mode="local_workstation"
            ),
            account_fingerprints_loader=broker_account_fingerprints_loader(
                preferences, credentials
            ),
        )
        publish_stage = TypedPublishSnapshotStage(
            store.immutable_artifacts,
            store.immutable_snapshots,
        )
        stages = _account_refresh_stages(store, broker_stage, publish_stage)
        jobs.registry = StageRegistry(stages)
        worker = jobs._build_worker(worker_id="synthetic-worker", lease_seconds=60)

        def run_account_sync() -> str:
            queued = jobs.queue.enqueue(
                "accounts",
                trigger="on_demand",
                skip_sync=False,
                stages=[(stage.name, stage.version) for stage in stages],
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

            def confirm(run_id):
                return client.post(
                    "/v1/local-workspace/confirm",
                    json={"runId": run_id},
                    headers={"Authorization": "Bearer synthetic-token"},
                )

            first_run = run_account_sync()
            assert store.read_json(first_run, SELECTION_KEY) == {"profiles": ["invest", "isa"]}
            status = client.get("/v1/local-workspace").json()
            assert status["connectedAccounts"] == ["invest", "isa"]
            assert status["canConfirm"] and not status["confirmed"]

            total = Decimal("120")
            with monkeypatch.context() as patch:
                patch.setattr(
                    jobs.registry.get("accounts.nav"),
                    "_historical_export",
                    Mock(side_effect=[HistoricalNavError("missing historical FX"), None]),
                )
                partial_run = run_account_sync()

            nav = store.read_json(partial_run, "account/nav/status.json")
            assert [nav[code]["status"] for code in ("A", "B")] == ["retained", "current"]
            balances = store.read_json(partial_run, "account/broker_snapshot_metrics.json")[
                "accounts"
            ]
            assert [Decimal(balances[code]["total_value_gbp"]) for code in ("A", "B")] == [100, 120]
            partial = client.get("/v1/local-workspace").json()
            assert partial["readiness"]["status"] == "ready"
            assert not partial["canConfirm"]
            assert confirm(partial_run).status_code == 409
            assert not (state_root / RECEIPT).exists()

            recovered_run = run_account_sync()
            assert (
                store.read_json(recovered_run, "account/nav/status.json")["A"]["status"]
                == "current"
            )
            assert confirm(first_run).status_code == 409
            confirmed = confirm(recovered_run)
            assert confirmed.status_code == 200 and confirmed.json()["confirmed"]

            preferences.remove_integration(provider="trading212", profile="isa")
            credentials.delete("trading212:isa")
            after_disconnect = client.get("/v1/local-workspace").json()
            assert after_disconnect["connectedAccounts"] == ["invest"]
            assert not after_disconnect["confirmed"]
            assert not after_disconnect["canConfirm"]
            assert confirm(recovered_run).status_code == 409

            second_run = run_account_sync()
            assert client.get("/v1/local-workspace").json()["canConfirm"]
            credentials.put(
                "trading212:invest",
                _t212_secret("synthetic-invest-key", "synthetic-new-secret"),
            )
            assert not client.get("/v1/local-workspace").json()["canConfirm"]
            assert confirm(second_run).status_code == 409

            third_run = run_account_sync()
            final = confirm(third_run)
            assert final.status_code == 200 and final.json()["confirmed"]
    finally:
        jobs.close()
        preferences.close()


@pytest.mark.parametrize(
    "overrides",
    [
        {"account/nav/status.json": None},
        {"account/nav/status.json": {}},
        {"account/nav/status.json": {"A": {"status": "current"}}},
        {"account/nav/status.json": {"A": {"status": "current", "asOf": "2026-07-31T12:00:00Z"}}},
        {"account/nav/status.json": {"A": {"status": "baseline", "asOf": "2026-08-01T12:00:00Z"}}},
        {"account/nav/status.json": {"A": {"status": "unavailable"}}},
        {"account/invest.json": None},
        {"account/broker_snapshot_metrics.json": {"accounts": {}}},
        {"account/broker_snapshot_metrics.json": {"accounts": None}},
        {
            "account/intraday/broker_values.json": {
                "accounts": {"A": {"fetched_at": "2026-08-01T12:00:00Z", "total_value_gbp": "100"}},
                "aligned_totals": {"total_value_gbp": 200},
            }
        },
        {SELECTION_KEY: {"profiles": ["isa"]}},
        {SELECTION_KEY: {"profiles": ["invest"], "sync_errors": {"isa": "broker.sync_failed"}}},
        {
            "account/intraday/broker_values.json": {
                "accounts": {"A": {"fetched_at": "2026-08-01T13:00:00Z", "total_value_gbp": "120"}}
            }
        },
    ],
)
def test_incomplete_publication_cannot_confirm(local_client, overrides):
    client, app, job = local_client
    app.state.store = _mock_publication(app.state.settings.data_root, job, **overrides)
    assert not client.get("/v1/local-workspace").json()["canConfirm"]
    assert (
        client.post(
            "/v1/local-workspace/confirm",
            json={"runId": job.snapshot_run_id},
            headers={"Authorization": "Bearer synthetic-token"},
        ).status_code
        == 409
    )
    assert not (app.state.settings.data_root / RECEIPT).exists()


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


def test_refresh_reports_credential_timeout_during_job_submission(local_client):
    client, app, _ = local_client
    app.state.jobs.submit.side_effect = CredentialReadTimeout("internal detail")
    response = client.post(
        "/v1/local-workspace/refresh", json={}, headers={"Authorization": "Bearer synthetic-token"}
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "credential_store_timeout"
    assert "internal detail" not in response.text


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


def test_personal_tailnet_real_broker_and_publish_stages_omit_fingerprints_and_extra_reads(
    tmp_path,
    monkeypatch,
):
    state_root = tmp_path / "tailnet-state"
    state_root.mkdir()
    invest_secret = _t212_secret("synthetic-invest-key", "synthetic-invest-secret")
    isa_secret = _t212_secret("synthetic-isa-key", "synthetic-isa-secret")
    credentials = _CountingCredentialStore(
        {
            "trading212:invest": invest_secret,
            "trading212:isa": isa_secret,
        }
    )
    preferences = SettingsRepository(state_root)
    try:
        for profile, secret in (("invest", invest_secret), ("isa", isa_secret)):
            preferences.save_integration(
                provider="trading212",
                profile=profile,
                enabled=True,
                model=None,
                base_url=None,
                credential_fingerprint=secret_fingerprint(secret),
                test_status="succeeded",
            )
    finally:
        preferences.close()

    today = datetime.now(UTC).date().isoformat()
    monkeypatch.setenv("TRADING_MAX_BROKER_EXPORT_START", today)
    monkeypatch.setenv("TRADING_MAX_BROKER_EXPORT_FLOOR", today)

    fingerprint_calls = 0
    original_fingerprint = Trading212Credentials.fingerprint

    def counting_fingerprint(self: Trading212Credentials) -> str:
        nonlocal fingerprint_calls
        fingerprint_calls += 1
        return original_fingerprint(self)

    monkeypatch.setattr(Trading212Credentials, "fingerprint", counting_fingerprint)

    app = create_app(
        Settings(
            data_root=state_root,
            deployment_mode="personal_tailnet",
            api_token="synthetic-token",
            embedded_worker=False,
            llm_provider="fake",
            dashboard_prewarm_seconds=0,
        ),
        credential_store=credentials,
    )
    jobs = app.state.jobs
    assert jobs._broker_account_fingerprints_loader is None
    broker_stage = jobs.registry.get("broker.sync")
    publish_stage = jobs.registry.get("snapshot.publish")
    assert isinstance(broker_stage, BrokerSyncStage)
    assert isinstance(publish_stage, TypedPublishSnapshotStage)
    assert broker_stage.account_fingerprints_loader is None

    real_sync = _real_broker_sync(state_root, credentials)
    sync_results: list[BrokerSyncResult] = []
    original_sync = real_sync.sync

    def recording_sync(request, **kwargs):
        result = original_sync(request, **kwargs)
        sync_results.append(result)
        return result

    real_sync.sync = recording_sync
    broker_stage.sync = real_sync
    jobs.registry = StageRegistry([broker_stage, publish_stage])
    worker = jobs._build_worker(worker_id="tailnet-worker", lease_seconds=60)
    assert worker.synced_accounts is None

    credentials.get_calls.clear()
    with TestClient(app) as client:
        queued = jobs.queue.enqueue(
            "accounts",
            trigger="on_demand",
            skip_sync=False,
            stages=[
                ("broker.sync", broker_stage.version),
                ("snapshot.publish", publish_stage.version),
            ],
        )
        assert worker.run_once()
        finished = jobs.get(queued.job_id)
        assert finished.status == JobStatus.SUCCEEDED
        assert finished.snapshot_run_id

        assert fingerprint_calls == 0
        assert len(sync_results) == 2
        assert all(result.credential_fingerprint is None for result in sync_results)
        assert credentials.get_calls == ["trading212:invest", "trading212:isa"]

        domain_finished = jobs.queue.get(queued.job_id)
        broker_record = next(
            stage for stage in domain_finished.stages if stage.name == "broker.sync"
        )
        stage_selection = next(
            app.state.store.immutable_artifacts.get_json(aid).payload
            for aid in broker_record.artifact_ids
            if app.state.store.immutable_artifacts.get_ref(aid).key == SELECTION_KEY
        )
        assert stage_selection == {"profiles": ["invest", "isa"]}

        published_selection = app.state.store.read_json(finished.snapshot_run_id, SELECTION_KEY)
        assert published_selection == {"profiles": ["invest", "isa"]}

        immutable_snapshot = app.state.store.immutable_snapshots.latest()
        assert immutable_snapshot is not None
        assert {ref.key for ref in immutable_snapshot.manifest.artifacts} == {
            SELECTION_KEY,
            "raw/trading212/invest.json",
            "raw/trading212/isa.json",
        }
        for ref in immutable_snapshot.manifest.artifacts:
            payload = app.state.store.read_json(immutable_snapshot.manifest.run_id, ref.key)
            assert "account_fingerprints" not in payload
            assert set(ref.model_dump(mode="json", by_alias=False).keys()) == {
                "schema_version",
                "artifact_id",
                "key",
                "kind",
                "sha256",
                "media_type",
                "as_of",
                "generated_at",
                "producer_version",
                "dependency_artifact_ids",
                "quality",
            }
        assert (
            app.state.store.read_json(finished.snapshot_run_id, "raw/trading212/invest.json")[
                "profile"
            ]
            == "invest"
        )
        assert (
            app.state.store.read_json(finished.snapshot_run_id, "raw/trading212/isa.json")[
                "profile"
            ]
            == "isa"
        )

        artifact_response = client.get("/v1/artifacts/account/selection.json")
        assert artifact_response.status_code == 200
        assert artifact_response.json()["payload"] == {"profiles": ["invest", "isa"]}
        assert "account_fingerprints" not in artifact_response.text

        assert jobs.synced_account_fingerprints(finished.job_id, finished.snapshot_run_id) is None
        with jobs.database.read() as connection:
            count = connection.execute("SELECT COUNT(*) FROM job_sync_accounts").fetchone()[0]
        assert count == 0


def test_local_workstation_real_adapter_computes_fingerprints_and_confirms(tmp_path, monkeypatch):
    state_root = tmp_path / "local-real-adapter"
    state_root.mkdir()
    invest_secret = _t212_secret("synthetic-invest-key", "synthetic-invest-secret")
    isa_secret = _t212_secret("synthetic-isa-key", "synthetic-isa-secret")
    credentials = _CountingCredentialStore(
        {
            "trading212:invest": invest_secret,
            "trading212:isa": isa_secret,
        }
    )
    preferences = SettingsRepository(state_root)
    try:
        for profile, secret in (("invest", invest_secret), ("isa", isa_secret)):
            preferences.save_integration(
                provider="trading212",
                profile=profile,
                enabled=True,
                model=None,
                base_url=None,
                credential_fingerprint=secret_fingerprint(secret),
                test_status="succeeded",
            )
    finally:
        preferences.close()

    today = datetime.now(UTC).date().isoformat()
    monkeypatch.setenv("TRADING_MAX_BROKER_EXPORT_START", today)
    monkeypatch.setenv("TRADING_MAX_BROKER_EXPORT_FLOOR", today)

    fingerprint_calls = 0
    original_fingerprint = Trading212Credentials.fingerprint

    def counting_fingerprint(self: Trading212Credentials) -> str:
        nonlocal fingerprint_calls
        fingerprint_calls += 1
        return original_fingerprint(self)

    monkeypatch.setattr(Trading212Credentials, "fingerprint", counting_fingerprint)

    app = create_app(
        Settings(
            data_root=state_root,
            deployment_mode="local_workstation",
            api_token="synthetic-token",
            embedded_worker=False,
            llm_provider="fake",
            dashboard_prewarm_seconds=0,
        ),
        credential_store=credentials,
    )
    jobs = app.state.jobs
    broker_stage = jobs.registry.get("broker.sync")
    publish_stage = jobs.registry.get("snapshot.publish")
    assert isinstance(broker_stage, BrokerSyncStage)
    assert isinstance(publish_stage, TypedPublishSnapshotStage)

    real_sync = _real_broker_sync(state_root, credentials)
    sync_results: list[BrokerSyncResult] = []
    original_sync = real_sync.sync

    def recording_sync(request, **kwargs):
        result = original_sync(request, **kwargs)
        sync_results.append(result)
        return result

    real_sync.sync = recording_sync
    broker_stage.sync = real_sync
    stages = _account_refresh_stages(app.state.store, broker_stage, publish_stage)
    jobs.registry = StageRegistry(stages)
    worker = jobs._build_worker(worker_id="local-real-worker", lease_seconds=60)

    with TestClient(app) as client:
        queued = jobs.queue.enqueue(
            "accounts",
            trigger="on_demand",
            skip_sync=False,
            stages=[(stage.name, stage.version) for stage in stages],
        )
        assert worker.run_once()
        finished = jobs.get(queued.job_id)
        assert finished.status == JobStatus.SUCCEEDED
        assert finished.snapshot_run_id

        assert fingerprint_calls == 2
        assert [result.credential_fingerprint for result in sync_results] == [
            broker_secret_fingerprint(invest_secret),
            broker_secret_fingerprint(isa_secret),
        ]
        assert app.state.store.read_json(finished.snapshot_run_id, SELECTION_KEY) == {
            "profiles": ["invest", "isa"]
        }

        status = client.get("/v1/local-workspace").json()
        assert status["connectedAccounts"] == ["invest", "isa"]
        assert status["canConfirm"] and not status["confirmed"]
        confirmed = client.post(
            "/v1/local-workspace/confirm",
            json={"runId": finished.snapshot_run_id},
            headers={"Authorization": "Bearer synthetic-token"},
        )
        assert confirmed.status_code == 200 and confirmed.json()["confirmed"]


def test_worker_main_installs_fingerprint_loader_only_in_local_workstation(tmp_path, monkeypatch):
    captured: list[dict[str, object]] = []

    class StopAfterInit(Exception):
        pass

    class CapturingJobManager:
        def __init__(self, *_args, **kwargs):
            captured.append(
                {
                    "profiles": kwargs.get("broker_profiles_loader"),
                    "recompute_profiles": kwargs.get("recompute_broker_profiles_loader"),
                    "fingerprints": kwargs.get("broker_account_fingerprints_loader"),
                }
            )
            raise StopAfterInit()

    monkeypatch.setattr(worker_main, "TypedJobManager", CapturingJobManager)
    monkeypatch.setattr(worker_main, "default_credential_store", InMemoryCredentialStore)

    for mode in ("personal_tailnet", "local_workstation"):
        root = tmp_path / mode
        root.mkdir()
        with pytest.raises(StopAfterInit):
            worker_main._run_typed_worker(
                Settings(
                    data_root=root,
                    deployment_mode=mode,
                    api_token="synthetic-token",
                    llm_provider="fake",
                )
            )

    assert captured[0]["fingerprints"] is None
    assert callable(captured[0]["profiles"])
    assert callable(captured[0]["recompute_profiles"])
    assert callable(captured[1]["fingerprints"])
    assert callable(captured[1]["profiles"])
    assert callable(captured[1]["recompute_profiles"])


@pytest.mark.parametrize("mode", ["all_missing", "partial_missing", "blank_fingerprint"])
def test_missing_or_partial_sync_fingerprints_preserve_refresh_but_return_409_on_confirm(
    tmp_path, mode
):
    state_root = tmp_path / f"missing-fp-{mode}"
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
    for profile, secret in (("invest", invest_secret), ("isa", isa_secret)):
        preferences.save_integration(
            provider="trading212",
            profile=profile,
            enabled=True,
            model=None,
            base_url=None,
            credential_fingerprint=secret_fingerprint(secret),
            test_status="succeeded",
        )

    class IncompleteFingerprintSync:
        def sync(self, request):
            if mode == "all_missing":
                fp = None
            elif mode == "partial_missing":
                fp = (
                    broker_secret_fingerprint(invest_secret)
                    if request.profile == "invest"
                    else None
                )
            else:
                fp = (
                    broker_secret_fingerprint(invest_secret)
                    if request.profile == "invest"
                    else "   "
                )
            return _synthetic_broker_result(
                state_root,
                request.profile,
                credential_fingerprint=fp,
            )

    jobs = TypedJobManager(
        store,
        watchlist,
        broker_profiles_loader=broker_profiles_loader(
            preferences, credentials, deployment_mode="local_workstation"
        ),
        broker_account_fingerprints_loader=broker_account_fingerprints_loader(
            preferences, credentials, deployment_mode="local_workstation"
        ),
    )
    try:
        broker_stage = BrokerSyncStage(
            state_root,
            store.immutable_artifacts,
            sync=IncompleteFingerprintSync(),
            profiles_loader=broker_profiles_loader(
                preferences, credentials, deployment_mode="local_workstation"
            ),
            account_fingerprints_loader=broker_account_fingerprints_loader(
                preferences, credentials, deployment_mode="local_workstation"
            ),
        )
        publish_stage = TypedPublishSnapshotStage(
            store.immutable_artifacts,
            store.immutable_snapshots,
        )
        jobs.registry = StageRegistry([broker_stage, publish_stage])
        worker = jobs._build_worker(worker_id="incomplete-fp-worker", lease_seconds=60)

        queued = jobs.queue.enqueue(
            "accounts",
            trigger="on_demand",
            skip_sync=False,
            stages=[
                ("broker.sync", broker_stage.version),
                ("snapshot.publish", publish_stage.version),
            ],
        )
        assert worker.run_once()
        finished = jobs.get(queued.job_id)
        assert finished.status == JobStatus.SUCCEEDED
        assert finished.snapshot_run_id

        assert store.read_json(finished.snapshot_run_id, "raw/trading212/invest.json")
        assert store.read_json(finished.snapshot_run_id, "raw/trading212/isa.json")
        assert store.read_json(finished.snapshot_run_id, SELECTION_KEY) == {
            "profiles": ["invest", "isa"]
        }
        assert jobs.synced_account_fingerprints(finished.job_id, finished.snapshot_run_id) is None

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
            status = client.get("/v1/local-workspace").json()
            assert status["connectedAccounts"] == ["invest", "isa"]
            assert not status["canConfirm"]
            assert not status["confirmed"]

            confirm = client.post(
                "/v1/local-workspace/confirm",
                json={"runId": finished.snapshot_run_id},
                headers={"Authorization": "Bearer synthetic-token"},
            )
            assert confirm.status_code == 409
            assert not (state_root / RECEIPT).exists()
    finally:
        jobs.close()
        preferences.close()


@pytest.mark.parametrize(
    "selection_payload",
    [
        {"profiles": ["invest", "isa"], "account_fingerprints": {"invest": "fp:1:abc"}},
        {
            "profiles": ["invest"],
            "account_fingerprints": {"invest": "fp:1:abc", "isa": "fp:1:def"},
        },
        {"profiles": ["invest"], "account_fingerprints": {"invest": "   "}},
    ],
)
def test_synced_account_fingerprints_requires_exact_selected_profile_key_set(
    tmp_path, selection_payload
):
    store = ArtifactStore(tmp_path)
    artifact = store.immutable_artifacts.put_json(
        key=SELECTION_KEY,
        payload=selection_payload,
        kind="account_selection",
        producer_version="broker-sync-v4",
    )
    job = SimpleNamespace(trigger="on_demand", scope="accounts", skip_sync=False)
    assert _synced_account_fingerprints(store, job, (artifact.ref.artifact_id,)) is None


def test_scoped_keychain_source_install_refreshes_and_confirms_with_worker_accounts(
    tmp_path, monkeypatch
):
    state_root = tmp_path / "legacy-keychain-workspace"
    state_root.mkdir()
    for profile in ("invest", "isa"):
        snapshots = state_root / "trading212" / profile / "snapshots"
        snapshots.mkdir(parents=True)
        (snapshots / "snapshot_20260101T000000Z.json").write_text(
            json.dumps(
                {
                    "fetched_at_utc": "2026-01-01T00:00:00Z",
                    "account_summary": {
                        "currency": "GBP",
                        "totalValue": 100,
                        "cash": {"availableToTrade": 100},
                        "investments": {
                            "currentValue": 0,
                            "totalCost": 0,
                            "realizedProfitLoss": 0,
                            "unrealizedProfitLoss": 0,
                        },
                    },
                    "positions": [],
                }
            ),
            encoding="utf-8",
        )

    monkeypatch.setenv("TRADING_MAX_CREDENTIAL_SERVICE", DEFAULT_CREDENTIAL_SERVICE)
    monkeypatch.delenv("TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP", raising=False)
    monkeypatch.delenv("T212_INVEST_API_KEY", raising=False)
    monkeypatch.delenv("T212_INVEST_API_SECRET", raising=False)
    monkeypatch.delenv("T212_ISA_API_KEY", raising=False)
    monkeypatch.delenv("T212_ISA_API_SECRET", raising=False)

    legacy_entries = {
        (DEFAULT_CREDENTIAL_SERVICE, "trading212:invest"): _t212_secret(
            "synthetic-legacy-invest-key", "synthetic-legacy-invest-secret"
        ),
        (DEFAULT_CREDENTIAL_SERVICE, "trading212:isa"): _t212_secret(
            "synthetic-legacy-isa-key", "synthetic-legacy-isa-secret"
        ),
    }
    _stub_legacy_keychain(monkeypatch, legacy_entries)

    store = ArtifactStore(state_root)
    watchlist = WatchlistStore(state_root)
    preferences = SettingsRepository(state_root)
    credentials = InMemoryCredentialStore()
    profiles_loader = broker_profiles_loader(
        preferences, credentials, deployment_mode="local_workstation"
    )
    fingerprints_loader = broker_account_fingerprints_loader(
        preferences, credentials, deployment_mode="local_workstation"
    )

    class LegacyBrokerSync:
        def sync(self, request):
            creds = Trading212Credentials.from_sources(request.profile)
            return _synthetic_broker_result(
                state_root,
                request.profile,
                credential_fingerprint=creds.fingerprint(),
            )

    jobs = TypedJobManager(
        store,
        watchlist,
        broker_profiles_loader=profiles_loader,
        broker_account_fingerprints_loader=fingerprints_loader,
    )
    try:
        broker_stage = BrokerSyncStage(
            state_root,
            store.immutable_artifacts,
            sync=LegacyBrokerSync(),
            profiles_loader=profiles_loader,
            account_fingerprints_loader=fingerprints_loader,
        )
        publish_stage = TypedPublishSnapshotStage(
            store.immutable_artifacts,
            store.immutable_snapshots,
        )
        stages = _account_refresh_stages(store, broker_stage, publish_stage)
        jobs.registry = StageRegistry(stages)
        worker = jobs._build_worker(worker_id="legacy-keychain-worker", lease_seconds=60)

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
            assert profiles_loader() == ("invest", "isa")
            initial = client.get("/v1/local-workspace").json()
            assert initial["connectedAccounts"] == ["invest", "isa"]
            assert not initial["canConfirm"]
            assert not initial["confirmed"]

            original_stage_specs = jobs._stage_specs
            jobs._stage_specs = lambda scope, *, skip_sync, trigger="on_demand": [
                (stage.name, stage.version, stage.name) for stage in stages
            ]
            try:
                refresh = client.post(
                    "/v1/local-workspace/refresh",
                    json={},
                    headers={"Authorization": "Bearer synthetic-token"},
                )
            finally:
                jobs._stage_specs = original_stage_specs
            assert refresh.status_code == 202
            job_id = refresh.json()["jobId"]

            assert worker.run_once()
            finished = jobs.get(job_id)
            assert finished.status == JobStatus.SUCCEEDED
            assert finished.snapshot_run_id

            assert store.read_json(finished.snapshot_run_id, SELECTION_KEY) == {
                "profiles": ["invest", "isa"]
            }

            after_sync = client.get("/v1/local-workspace").json()
            assert after_sync["connectedAccounts"] == ["invest", "isa"]
            assert after_sync["canConfirm"]
            assert not after_sync["confirmed"]

            confirmed = client.post(
                "/v1/local-workspace/confirm",
                json={"runId": finished.snapshot_run_id},
                headers={"Authorization": "Bearer synthetic-token"},
            )
            assert confirmed.status_code == 200
            assert confirmed.json()["confirmed"]
            assert client.get("/v1/local-workspace").json()["confirmed"]

            legacy_entries[(DEFAULT_CREDENTIAL_SERVICE, "trading212:invest")] = _t212_secret(
                "synthetic-legacy-invest-key", "synthetic-rotated-secret"
            )
            after_rotation = client.get("/v1/local-workspace").json()
            assert not after_rotation["confirmed"]
            assert not after_rotation["canConfirm"]
            assert (
                client.post(
                    "/v1/local-workspace/confirm",
                    json={"runId": finished.snapshot_run_id},
                    headers={"Authorization": "Bearer synthetic-token"},
                ).status_code
                == 409
            )
    finally:
        jobs.close()
        preferences.close()


def test_ambient_broker_credentials_leave_a_fresh_workspace_unconnected(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_MAX_CREDENTIAL_SERVICE", DEFAULT_CREDENTIAL_SERVICE)
    monkeypatch.delenv("TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP", raising=False)
    monkeypatch.setenv("T212_INVEST_API_KEY", "synthetic-env-key")
    monkeypatch.setenv("T212_INVEST_API_SECRET", "synthetic-env-secret")
    monkeypatch.delenv("T212_ISA_API_KEY", raising=False)
    monkeypatch.delenv("T212_ISA_API_SECRET", raising=False)
    _stub_legacy_keychain(monkeypatch)

    empty_root = tmp_path / "fresh-empty-workspace"
    empty_root.mkdir()
    empty_store = ArtifactStore(empty_root)
    empty_prefs = SettingsRepository(empty_root)
    empty_jobs = TypedJobManager(
        empty_store,
        WatchlistStore(empty_root),
        broker_profiles_loader=broker_profiles_loader(
            empty_prefs, InMemoryCredentialStore(), deployment_mode="local_workstation"
        ),
    )
    try:
        empty_app = FastAPI()
        empty_app.include_router(router)
        empty_app.state.settings = SimpleNamespace(
            data_root=empty_root,
            deployment_mode="local_workstation",
            api_token="synthetic-token",
        )
        empty_app.state.settings_repository = empty_prefs
        empty_app.state.credential_store = InMemoryCredentialStore()
        empty_app.state.store = empty_store
        empty_app.state.bootstrap_error = None
        empty_app.state.jobs = empty_jobs

        with TestClient(empty_app) as client:
            state = client.get("/v1/local-workspace").json()
            assert state["connectedAccounts"] == []
            assert not state["canConfirm"]
            assert not state["confirmed"]
            assert (
                client.post(
                    "/v1/local-workspace/refresh",
                    json={},
                    headers={"Authorization": "Bearer synthetic-token"},
                ).status_code
                == 409
            )
    finally:
        empty_jobs.close()
        empty_prefs.close()


def test_local_workstation_partial_keychain_syncs_and_confirms_only_verified_account(
    tmp_path, monkeypatch
):
    state_root = tmp_path / "partial-keychain-e2e"
    state_root.mkdir()
    invest_secret = _t212_secret("synthetic-invest-key", "synthetic-invest-secret")
    isa_secret = _t212_secret("synthetic-isa-key", "synthetic-isa-secret")
    credentials = _CountingCredentialStore({"trading212:invest": invest_secret})
    preferences = SettingsRepository(state_root)
    try:
        for profile, secret in (("invest", invest_secret), ("isa", isa_secret)):
            preferences.save_integration(
                provider="trading212",
                profile=profile,
                enabled=True,
                model=None,
                base_url=None,
                credential_fingerprint=secret_fingerprint(secret),
                test_status="succeeded",
            )
    finally:
        preferences.close()

    today = datetime.now(UTC).date().isoformat()
    monkeypatch.setenv("TRADING_MAX_BROKER_EXPORT_START", today)
    monkeypatch.setenv("TRADING_MAX_BROKER_EXPORT_FLOOR", today)

    app = create_app(
        Settings(
            data_root=state_root,
            deployment_mode="local_workstation",
            api_token="synthetic-token",
            embedded_worker=False,
            llm_provider="fake",
            dashboard_prewarm_seconds=0,
        ),
        credential_store=credentials,
    )
    jobs = app.state.jobs
    broker_stage = jobs.registry.get("broker.sync")
    publish_stage = jobs.registry.get("snapshot.publish")
    assert isinstance(broker_stage, BrokerSyncStage)
    assert isinstance(publish_stage, TypedPublishSnapshotStage)

    synced_profiles: list[str] = []
    broker_stage.sync = _real_broker_sync(state_root, credentials, synced_profiles=synced_profiles)
    stages = _account_refresh_stages(app.state.store, broker_stage, publish_stage)
    jobs.registry = StageRegistry(stages)
    worker = jobs._build_worker(worker_id="partial-keychain-worker", lease_seconds=60)

    with TestClient(app) as client:
        initial = client.get("/v1/local-workspace").json()
        assert initial["connectedAccounts"] == ["invest"]
        assert not initial["canConfirm"]
        assert not initial["confirmed"]

        original_stage_specs = jobs._stage_specs
        jobs._stage_specs = lambda scope, *, skip_sync, trigger="on_demand": [
            (stage.name, stage.version, stage.name) for stage in stages
        ]
        try:
            refresh = client.post(
                "/v1/local-workspace/refresh",
                json={},
                headers={"Authorization": "Bearer synthetic-token"},
            )
        finally:
            jobs._stage_specs = original_stage_specs
        assert refresh.status_code == 202
        job_id = refresh.json()["jobId"]

        assert worker.run_once()
        finished = jobs.get(job_id)
        assert finished.status == JobStatus.SUCCEEDED
        assert finished.snapshot_run_id
        assert synced_profiles == ["invest"]
        assert app.state.store.read_json(finished.snapshot_run_id, SELECTION_KEY) == {
            "profiles": ["invest"]
        }

        after_sync = client.get("/v1/local-workspace").json()
        assert after_sync["connectedAccounts"] == ["invest"]
        assert after_sync["canConfirm"]
        assert not after_sync["confirmed"]

        confirm = client.post(
            "/v1/local-workspace/confirm",
            json={"runId": finished.snapshot_run_id},
            headers={"Authorization": "Bearer synthetic-token"},
        )
        assert confirm.status_code == 200 and confirm.json()["confirmed"]


def test_local_workstation_retained_snapshot_only_aligns_panel_and_online_sync_while_offline_recomputes(
    tmp_path, monkeypatch
):
    state_root = tmp_path / "retained-isa-only-e2e"
    snapshots = state_root / "trading212" / "isa" / "snapshots"
    snapshots.mkdir(parents=True)
    (snapshots / "snapshot_20260101T000000Z.json").write_text(
        json.dumps(
            {
                "fetched_at_utc": "2026-01-01T00:00:00Z",
                "account_summary": {
                    "currency": "GBP",
                    "totalValue": 100,
                    "cash": {"availableToTrade": 100},
                    "investments": {
                        "currentValue": 0,
                        "totalCost": 0,
                        "realizedProfitLoss": 0,
                        "unrealizedProfitLoss": 0,
                    },
                },
                "positions": [],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("TRADING_MAX_CREDENTIAL_SERVICE", DEFAULT_CREDENTIAL_SERVICE)
    monkeypatch.delenv("TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP", raising=False)
    monkeypatch.delenv("T212_INVEST_API_KEY", raising=False)
    monkeypatch.delenv("T212_INVEST_API_SECRET", raising=False)
    monkeypatch.delenv("T212_ISA_API_KEY", raising=False)
    monkeypatch.delenv("T212_ISA_API_SECRET", raising=False)
    _stub_legacy_keychain(monkeypatch)

    app = create_app(
        Settings(
            data_root=state_root,
            deployment_mode="local_workstation",
            api_token="synthetic-token",
            embedded_worker=False,
            llm_provider="fake",
            dashboard_prewarm_seconds=0,
        ),
        credential_store=InMemoryCredentialStore(),
    )
    broker_stage = app.state.jobs.registry.get("broker.sync")
    snapshot_stage = app.state.jobs.registry.get("accounts.snapshot")
    assert isinstance(broker_stage, BrokerSyncStage)
    assert isinstance(snapshot_stage, AccountSnapshotStage)

    with TestClient(app) as client:
        status = client.get("/v1/local-workspace").json()
        assert status["connectedAccounts"] == []
        assert not status["canConfirm"]
        assert not status["confirmed"]
        assert (
            client.post(
                "/v1/local-workspace/refresh",
                json={},
                headers={"Authorization": "Bearer synthetic-token"},
            ).status_code
            == 409
        )

        with pytest.raises(StageExecutionError) as exc_info:
            broker_stage.run(StageContext(job_id="online-retained-only", scope="accounts"))
        assert exc_info.value.code == "broker.no_accounts"

        recompute = snapshot_stage.run(
            StageContext(job_id="offline-retained-only", scope="accounts", skip_sync=True)
        )
        assert "account/isa.json" in {ref.key for ref in recompute.artifacts}
        assert "account/invest.json" not in {ref.key for ref in recompute.artifacts}


@pytest.mark.parametrize("configured", [False, True])
def test_credential_timeout_does_not_report_disconnected(local_client, monkeypatch, configured):
    from trading_max_api.credentials import default_credential_store

    client, app, _job = local_client
    monkeypatch.setenv("TRADING_MAX_CREDENTIAL_SERVICE", DEFAULT_CREDENTIAL_SERVICE)
    monkeypatch.setenv("TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP", "true")
    lookup = Mock(side_effect=TimeoutError("synthetic-secret"))
    monkeypatch.setattr("keyring.get_password", lookup)
    app.state.credential_store = default_credential_store()
    if not configured:
        app.state.settings_repository.list_integrations.return_value = []
        app.state.settings_repository.has_broker_settings_history.return_value = False
    response = client.get("/v1/local-workspace")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "credential_store_timeout"
    assert "synthetic-secret" not in response.text
    assert lookup.call_count == 1
