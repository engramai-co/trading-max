import json
import subprocess
import sys
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

from trading_max.application.broker_stages import BrokerSyncStage
from trading_max.application.broker_sync import BrokerSyncResult
from trading_max.application.stages import StageContext
from trading_max.credentials import DEFAULT_CREDENTIAL_SERVICE
from trading_max.infrastructure import ContentAddressedArtifactStore
from trading_max.ingestion.brokers import trading212
from trading_max.ingestion.brokers.trading212 import (
    BrokerAccountSummary,
    BrokerSnapshot,
    ReconciliationResult,
)

from services.api.trading_max_api.broker_runtime import (
    broker_profiles_loader,
    connected_broker_accounts,
)
from services.api.trading_max_api.credentials import InMemoryCredentialStore
from services.api.trading_max_api.settings import SettingsRepository


def _stub_empty_keychain(monkeypatch, entries: dict[tuple[str, str], str] | None = None) -> None:
    store = entries or {}

    def lookup(service: str, account: str) -> str | None:
        return store.get((service, account))

    def fake_security(arguments: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 44, "", "item not found")

    monkeypatch.setitem(sys.modules, "keyring", SimpleNamespace(get_password=lookup))
    monkeypatch.setattr(trading212.subprocess, "run", fake_security)


def _fake_sync(tmp_path, synced_profiles: list[str]):
    class FakeSync:
        def sync(self, request):
            creds = trading212.Trading212Credentials.from_sources(request.profile)
            synced_profiles.append(request.profile)
            snapshot = BrokerSnapshot(
                profile=request.profile,
                environment="live",
                fetched_at=datetime.now(UTC),
                account=BrokerAccountSummary(
                    currency="GBP",
                    total_value=Decimal("50"),
                    cash_available=Decimal("50"),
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
                snapshot_path=str(tmp_path / f"{request.profile}.json"),
                export_path=str(tmp_path / f"{request.profile}.csv"),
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

    return FakeSync()


def test_local_workstation_profiles_are_resolved_after_connection_is_saved(tmp_path):
    settings = SettingsRepository(tmp_path)
    try:
        load = broker_profiles_loader(settings, deployment_mode="local_workstation")
        assert load() == ()
        for profile in ("invest", "isa"):
            settings.save_integration(
                provider="trading212",
                profile=profile,
                enabled=True,
                model=None,
                base_url="https://live.trading212.com/api/v0",
                credential_fingerprint="synthetic-fingerprint",
                test_status="succeeded",
            )
            assert load() == (("invest",) if profile == "invest" else ("invest", "isa"))
        settings.remove_integration(provider="trading212", profile="isa")
        assert load() == ("invest",)
    finally:
        settings.close()


def test_personal_tailnet_profiles_remain_compatible(tmp_path):
    settings = SettingsRepository(tmp_path)
    try:
        assert broker_profiles_loader(settings, deployment_mode="personal_tailnet")() == (
            "invest",
            "isa",
        )
    finally:
        settings.close()


def test_legacy_keychain_source_install_continues_refreshing_after_upgrade(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_MAX_CREDENTIAL_SERVICE", DEFAULT_CREDENTIAL_SERVICE)
    monkeypatch.delenv("TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP", raising=False)
    monkeypatch.delenv("T212_INVEST_API_KEY", raising=False)
    monkeypatch.delenv("T212_INVEST_API_SECRET", raising=False)
    monkeypatch.delenv("T212_ISA_API_KEY", raising=False)
    monkeypatch.delenv("T212_ISA_API_SECRET", raising=False)
    _stub_empty_keychain(
        monkeypatch,
        {
            (
                trading212.KEYCHAIN_SERVICE,
                "invest",
            ): json.dumps({"api_key": "synthetic-key", "api_secret": "synthetic-secret"}),
            (
                trading212.LEGACY_KEYCHAIN_SERVICE,
                "isa",
            ): json.dumps({"api_key": "synthetic-isa-key", "api_secret": "synthetic-isa-secret"}),
        },
    )

    settings = SettingsRepository(tmp_path)
    try:
        load = broker_profiles_loader(settings, deployment_mode="local_workstation")
        assert load() == ("invest", "isa")

        synced: list[str] = []
        stage = BrokerSyncStage(
            tmp_path,
            ContentAddressedArtifactStore(tmp_path / "artifacts"),
            sync=_fake_sync(tmp_path, synced),
            profiles_loader=load,
        )
        result = stage.run(StageContext(job_id="legacy-keychain-job", scope="accounts"))
        assert synced == ["invest", "isa"]
        assert result.artifacts
    finally:
        settings.close()


def test_legacy_env_source_install_continues_refreshing_after_upgrade(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_MAX_CREDENTIAL_SERVICE", DEFAULT_CREDENTIAL_SERVICE)
    monkeypatch.delenv("TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP", raising=False)
    monkeypatch.setenv("T212_INVEST_API_KEY", "synthetic-env-key")
    monkeypatch.setenv("T212_INVEST_API_SECRET", "synthetic-env-secret")
    monkeypatch.delenv("T212_ISA_API_KEY", raising=False)
    monkeypatch.delenv("T212_ISA_API_SECRET", raising=False)
    _stub_empty_keychain(monkeypatch)

    settings = SettingsRepository(tmp_path)
    try:
        load = broker_profiles_loader(settings, deployment_mode="local_workstation")
        assert load() == ("invest",)

        synced: list[str] = []
        stage = BrokerSyncStage(
            tmp_path,
            ContentAddressedArtifactStore(tmp_path / "artifacts"),
            sync=_fake_sync(tmp_path, synced),
            profiles_loader=load,
        )
        stage.run(StageContext(job_id="legacy-env-job", scope="accounts"))
        assert synced == ["invest"]
    finally:
        settings.close()


def test_fresh_empty_workspace_and_disconnected_settings_keep_empty_profile_list(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TRADING_MAX_CREDENTIAL_SERVICE", DEFAULT_CREDENTIAL_SERVICE)
    monkeypatch.delenv("TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP", raising=False)
    monkeypatch.delenv("T212_INVEST_API_KEY", raising=False)
    monkeypatch.delenv("T212_INVEST_API_SECRET", raising=False)
    monkeypatch.delenv("T212_ISA_API_KEY", raising=False)
    monkeypatch.delenv("T212_ISA_API_SECRET", raising=False)
    _stub_empty_keychain(monkeypatch)

    fresh = SettingsRepository(tmp_path / "fresh")
    try:
        assert broker_profiles_loader(fresh, deployment_mode="local_workstation")() == ()
    finally:
        fresh.close()

    monkeypatch.setenv("T212_INVEST_API_KEY", "synthetic-env-key")
    monkeypatch.setenv("T212_INVEST_API_SECRET", "synthetic-env-secret")

    isolated = SettingsRepository(tmp_path / "isolated")
    try:
        monkeypatch.setenv(
            "TRADING_MAX_CREDENTIAL_SERVICE", f"{DEFAULT_CREDENTIAL_SERVICE}.isolated"
        )
        assert broker_profiles_loader(isolated, deployment_mode="local_workstation")() == ()
    finally:
        isolated.close()

    disconnected = SettingsRepository(tmp_path / "disconnected")
    try:
        monkeypatch.setenv("TRADING_MAX_CREDENTIAL_SERVICE", DEFAULT_CREDENTIAL_SERVICE)
        snapshots = tmp_path / "disconnected" / "trading212" / "invest" / "snapshots"
        snapshots.mkdir(parents=True)
        (snapshots / "snapshot_20260101T000000Z.json").write_text("{}", encoding="utf-8")
        disconnected.save_integration(
            provider="trading212",
            profile="invest",
            enabled=True,
            model=None,
            base_url=None,
            credential_fingerprint="synthetic-fingerprint",
            test_status="succeeded",
        )
        disconnected.remove_integration(provider="trading212", profile="invest")
        assert broker_profiles_loader(disconnected, deployment_mode="local_workstation")() == ()
    finally:
        disconnected.close()

    retained = SettingsRepository(tmp_path / "retained")
    try:
        monkeypatch.setenv(
            "TRADING_MAX_CREDENTIAL_SERVICE", f"{DEFAULT_CREDENTIAL_SERVICE}.isolated"
        )
        snapshots = tmp_path / "retained" / "trading212" / "invest" / "snapshots"
        snapshots.mkdir(parents=True)
        (snapshots / "snapshot_20260101T000000Z.json").write_text("{}", encoding="utf-8")
        assert broker_profiles_loader(retained, deployment_mode="local_workstation")() == (
            "invest",
        )
    finally:
        retained.close()


def test_legacy_verified_accounts_align_worker_and_panel_when_only_one_profile_has_credentials(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TRADING_MAX_CREDENTIAL_SERVICE", DEFAULT_CREDENTIAL_SERVICE)
    monkeypatch.delenv("TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP", raising=False)
    monkeypatch.delenv("T212_INVEST_API_KEY", raising=False)
    monkeypatch.delenv("T212_INVEST_API_SECRET", raising=False)
    monkeypatch.delenv("T212_ISA_API_KEY", raising=False)
    monkeypatch.delenv("T212_ISA_API_SECRET", raising=False)
    _stub_empty_keychain(
        monkeypatch,
        {
            (trading212.KEYCHAIN_SERVICE, "invest"): json.dumps(
                {"api_key": "synthetic-key", "api_secret": "synthetic-secret"}
            ),
        },
    )

    state_root = tmp_path / "partial-legacy"
    for profile in ("invest", "isa"):
        snapshots = state_root / "trading212" / profile / "snapshots"
        snapshots.mkdir(parents=True)
        (snapshots / "snapshot_20260101T000000Z.json").write_text("{}", encoding="utf-8")

    settings = SettingsRepository(state_root)
    try:
        worker_profiles = broker_profiles_loader(settings, deployment_mode="local_workstation")()
        panel_accounts, fingerprints, updated_at = connected_broker_accounts(
            settings,
            InMemoryCredentialStore(),
            deployment_mode="local_workstation",
        )
        assert worker_profiles == ("invest",)
        assert panel_accounts == ["invest"]
        assert list(fingerprints) == ["invest"]
        assert fingerprints["invest"].startswith("legacy:0:")
        assert updated_at is None
    finally:
        settings.close()
