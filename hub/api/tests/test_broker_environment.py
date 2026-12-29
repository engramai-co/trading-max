import json
from datetime import date

import pytest
from fastapi.testclient import TestClient
from trading_max.application.broker_stages import BrokerSyncStage
from trading_max.application.errors import StageExecutionError
from trading_max.application.stages import StageContext
from trading_max.infrastructure import ContentAddressedArtifactStore
from trading_max.ingestion.brokers.trading212 import (
    ManagedAccountStore,
    Trading212Credentials,
    Trading212CredentialsError,
)
from trading_max_api.app import create_app
from trading_max_api.broker_runtime import (
    broker_account_fingerprints_loader,
    broker_profiles_loader,
)
from trading_max_api.config import Settings
from trading_max_api.credentials import InMemoryCredentialStore
from trading_max_api.settings import SettingsRepository

from .counterexample_harness import FULL_INVEST_COLUMNS, FakeSyncClient, snapshot_payload

DAY = date(2026, 1, 1)


@pytest.fixture(autouse=True)
def fixed_export_window(monkeypatch):
    monkeypatch.setenv("TRADING_MAX_BROKER_EXPORT_FLOOR", DAY.isoformat())
    monkeypatch.setattr(BrokerSyncStage, "_window", staticmethod(lambda: (DAY, DAY)))


def _client(credentials, environment, **_kwargs):
    payload = snapshot_payload(
        fetched_at_utc="2026-01-01T12:00:00Z", cash_gbp="100", investments_gbp="0"
    )
    payload["environment"] = environment
    payload["account_summary"]["id"] = 101 if credentials.profile == "invest" else 102
    return FakeSyncClient(columns=FULL_INVEST_COLUMNS, rows=[], snapshot_payload=payload)


@pytest.mark.parametrize("process_environment", [None, "demo"])
def test_restarted_worker_uses_the_environment_verified_in_settings(
    tmp_path, monkeypatch, process_environment
):
    store = InMemoryCredentialStore()
    monkeypatch.setattr("keyring.get_password", lambda _service, slot: store.get(slot))
    calls = []

    def record(credentials, *, environment, **_kwargs):
        calls.append((credentials.profile, environment))
        return _client(credentials, environment)

    monkeypatch.setattr("trading_max_api.routes.settings.Trading212Client", record)
    monkeypatch.setattr("trading_max.application.broker_sync.Trading212Client", record)
    settings = Settings(data_root=tmp_path, api_token="synthetic-secret", embedded_worker=False)
    expected = [("invest", "live"), ("isa", "demo")]
    with TestClient(create_app(settings, credential_store=store)) as client:
        client.headers["Authorization"] = "Bearer synthetic-secret"
        for profile, environment in expected:
            url = f"/v1/settings/integrations/trading212/{profile}"
            candidate = {
                "apiKeyId": f"synthetic-{profile}",
                "secretKey": "synthetic-secret",
                "environment": environment,
            }
            tested = client.post(f"{url}/test", json=candidate)
            assert tested.status_code == 200
            candidate["validationToken"] = tested.json()["validationToken"]
            assert client.put(url, json=candidate).status_code == 200

    monkeypatch.delenv("T212_ENVIRONMENT", raising=False)
    if process_environment:
        monkeypatch.setenv("T212_ENVIRONMENT", process_environment)
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    preferences = SettingsRepository(tmp_path)
    try:
        fingerprints = broker_account_fingerprints_loader(preferences, store)
        stage = BrokerSyncStage(
            tmp_path,
            artifacts,
            profiles_loader=broker_profiles_loader(preferences, store),
            account_fingerprints_loader=fingerprints,
        )
        full = stage.run(StageContext(job_id="full", scope="accounts"))
        live = stage.run(StageContext(job_id="live", scope="intraday", trigger="intraday"))
        assert calls == expected * 3
        for result in (full, live):
            assert [
                artifacts.get_json(ref.artifact_id).payload["environment"]
                for ref in result.artifacts[:-1]
            ] == ["live", "demo"]
        assert (
            artifacts.get_json(full.artifacts[-1].artifact_id).payload["account_fingerprints"]
            == fingerprints()
        )
    finally:
        preferences.close()


@pytest.mark.parametrize("environment", ["", "test", None, []])
def test_malformed_stored_environment_never_falls_back(monkeypatch, environment):
    secret = json.dumps(
        {"api_key": "synthetic", "api_secret": "synthetic-secret", "environment": environment}
    )
    monkeypatch.setattr("keyring.get_password", lambda *_: secret)
    with pytest.raises(Trading212CredentialsError, match="environment"):
        Trading212Credentials.from_sources("invest")


@pytest.mark.parametrize("intraday", [True, False])
def test_changed_environment_cannot_reuse_history_or_publish_a_partial_sync(
    tmp_path, monkeypatch, intraday
):
    secret = {"api_key": "synthetic", "api_secret": "synthetic-secret", "environment": "live"}
    monkeypatch.setattr("keyring.get_password", lambda *_: json.dumps(secret))
    monkeypatch.setattr("trading_max.application.broker_sync.Trading212Client", _client)
    stage = BrokerSyncStage(tmp_path, ContentAddressedArtifactStore(tmp_path / "artifacts"))
    full = StageContext(job_id="full", scope="accounts")
    stage.run(full)
    store = ManagedAccountStore("isa", data_root=tmp_path / "trading212")
    store.write_cash_transactions([{"reference": "live-only"}])
    before = {p: p.read_bytes() for p in store.root.rglob("*") if p.is_file()}
    monkeypatch.setattr(
        "keyring.get_password",
        lambda _, slot: json.dumps(
            {**secret, "environment": "demo"} if slot == "trading212:isa" else secret
        ),
    )
    context = (
        StageContext(job_id="live", scope="intraday", trigger="intraday") if intraday else full
    )
    with pytest.raises(StageExecutionError) as error:
        stage.run(context)
    assert error.value.code == "broker.account_changed"
    assert before == {p: p.read_bytes() for p in store.root.rglob("*") if p.is_file()}


@pytest.mark.parametrize(("process", "expected"), [(None, "live"), ("demo", "demo")])
def test_legacy_keyring_pair_honours_process_default(tmp_path, monkeypatch, process, expected):
    secret = json.dumps({"api_key": "synthetic", "api_secret": "synthetic-secret"})
    monkeypatch.setattr("keyring.get_password", lambda *_: secret)
    monkeypatch.setattr("trading_max.application.broker_sync.Trading212Client", _client)
    monkeypatch.delenv("T212_ENVIRONMENT", raising=False)
    if process:
        monkeypatch.setenv("T212_ENVIRONMENT", process)
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    stage = BrokerSyncStage(tmp_path, artifacts, profiles=("isa",))
    for scope in ("accounts", "intraday"):
        result = stage.run(StageContext(job_id=scope, scope=scope, trigger=scope))
        assert (
            artifacts.get_json(result.artifacts[0].artifact_id).payload["environment"] == expected
        )
