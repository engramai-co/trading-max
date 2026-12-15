import json
import subprocess
import sys
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from trading_max.application.account_stages import AccountSnapshotStage
from trading_max.application.broker_stages import BrokerSyncStage
from trading_max.application.broker_sync import BrokerSyncResult
from trading_max.application.errors import StageExecutionError
from trading_max.application.stages import StageContext
from trading_max.credentials import DEFAULT_CREDENTIAL_SERVICE
from trading_max.infrastructure import ContentAddressedArtifactStore
from trading_max.ingestion.brokers import trading212
from trading_max.ingestion.brokers.trading212 import (
    BrokerAccountSummary,
    BrokerSnapshot,
    ReconciliationResult,
)
from trading_max_api.broker_runtime import (
    broker_profiles_loader,
    connected_broker_accounts,
)
from trading_max_api.credentials import InMemoryCredentialStore
from trading_max_api.settings import SettingsRepository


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
    credentials = InMemoryCredentialStore()
    try:
        load = broker_profiles_loader(settings, credentials, deployment_mode="local_workstation")
        assert load() == ()
        for profile in ("invest", "isa"):
            credentials.put(f"trading212:{profile}", f"synthetic-{profile}-secret")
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
        credentials.delete("trading212:isa")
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


def test_tailnet_disconnect_does_not_reenable_legacy_profiles_after_restart(tmp_path):
    for _ in range(2):
        settings = SettingsRepository(tmp_path)
        try:
            settings.remove_integration(provider="trading212", profile="invest")
        finally:
            settings.close()
        settings = SettingsRepository(tmp_path)
        try:
            assert broker_profiles_loader(settings, deployment_mode="personal_tailnet")() == ()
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
        empty_credentials = InMemoryCredentialStore()
        assert (
            broker_profiles_loader(
                disconnected, empty_credentials, deployment_mode="local_workstation"
            )()
            == ()
        )
        assert (
            broker_profiles_loader(
                disconnected,
                empty_credentials,
                deployment_mode="local_workstation",
                include_retained_snapshots=True,
            )()
            == ()
        )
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
        empty_credentials = InMemoryCredentialStore()
        assert (
            broker_profiles_loader(
                retained, empty_credentials, deployment_mode="local_workstation"
            )()
            == ()
        )
        assert broker_profiles_loader(
            retained,
            empty_credentials,
            deployment_mode="local_workstation",
            include_retained_snapshots=True,
        )() == ("invest",)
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
    credentials = InMemoryCredentialStore()
    try:
        worker_profiles = broker_profiles_loader(
            settings, credentials, deployment_mode="local_workstation"
        )()
        panel_accounts, fingerprints, updated_at = connected_broker_accounts(
            settings,
            credentials,
            deployment_mode="local_workstation",
        )
        assert worker_profiles == ("invest",)
        assert panel_accounts == ["invest"]
        assert list(fingerprints) == ["invest"]
        assert fingerprints["invest"].startswith("legacy:0:")
        assert updated_at is None
    finally:
        settings.close()


def test_missing_keychain_secret_aligns_worker_and_panel_in_local_workstation(tmp_path):
    class CountingCredentialStore(InMemoryCredentialStore):
        def __init__(self, values):
            super().__init__(values)
            self.get_calls: list[str] = []

        def get(self, reference: str) -> str | None:
            self.get_calls.append(reference)
            return super().get(reference)

    settings = SettingsRepository(tmp_path)
    credentials = CountingCredentialStore(
        {
            "trading212:invest": json.dumps(
                {"api_key": "synthetic-invest-key", "api_secret": "synthetic-invest-secret"}
            )
        }
    )
    try:
        for profile in ("invest", "isa"):
            settings.save_integration(
                provider="trading212",
                profile=profile,
                enabled=True,
                model=None,
                base_url="https://live.trading212.com/api/v0",
                credential_fingerprint=f"synthetic-{profile}-fp",
                test_status="succeeded",
            )

        panel_accounts, fingerprints, _ = connected_broker_accounts(
            settings,
            credentials,
            deployment_mode="local_workstation",
        )
        worker_profiles = broker_profiles_loader(
            settings,
            credentials,
            deployment_mode="local_workstation",
        )()
        recompute_profiles = broker_profiles_loader(
            settings,
            credentials,
            deployment_mode="local_workstation",
            include_retained_snapshots=True,
        )()

        assert panel_accounts == ["invest"]
        assert list(fingerprints) == ["invest"]
        assert worker_profiles == ("invest",)
        assert recompute_profiles == ("invest",)

        credentials.get_calls.clear()
        tailnet_profiles = broker_profiles_loader(
            settings,
            credentials,
            deployment_mode="personal_tailnet",
        )()
        assert tailnet_profiles == ("invest", "isa")
        assert credentials.get_calls == []
    finally:
        settings.close()


def test_retained_snapshot_only_stays_empty_for_online_sync_but_recomputes_offline(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TRADING_MAX_CREDENTIAL_SERVICE", DEFAULT_CREDENTIAL_SERVICE)
    monkeypatch.delenv("TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP", raising=False)
    monkeypatch.delenv("T212_INVEST_API_KEY", raising=False)
    monkeypatch.delenv("T212_INVEST_API_SECRET", raising=False)
    monkeypatch.delenv("T212_ISA_API_KEY", raising=False)
    monkeypatch.delenv("T212_ISA_API_SECRET", raising=False)
    _stub_empty_keychain(monkeypatch)

    state_root = tmp_path / "retained-isa-only"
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

    settings = SettingsRepository(state_root)
    credentials = InMemoryCredentialStore()
    try:
        panel_accounts, fingerprints, updated_at = connected_broker_accounts(
            settings,
            credentials,
            deployment_mode="local_workstation",
        )
        online_loader = broker_profiles_loader(
            settings,
            credentials,
            deployment_mode="local_workstation",
        )
        recompute_loader = broker_profiles_loader(
            settings,
            credentials,
            deployment_mode="local_workstation",
            include_retained_snapshots=True,
        )

        assert panel_accounts == []
        assert fingerprints == {}
        assert updated_at is None
        assert online_loader() == ()
        assert recompute_loader() == ("isa",)
        assert broker_profiles_loader(
            settings,
            credentials,
            deployment_mode="personal_tailnet",
        )() == ("invest", "isa")

        artifacts = ContentAddressedArtifactStore(state_root / "artifacts")
        synced: list[str] = []
        sync_stage = BrokerSyncStage(
            state_root,
            artifacts,
            sync=_fake_sync(state_root, synced),
            profiles_loader=online_loader,
        )
        with pytest.raises(StageExecutionError) as exc_info:
            sync_stage.run(StageContext(job_id="online-no-creds", scope="accounts"))
        assert exc_info.value.code == "broker.no_accounts"
        assert synced == []

        snapshot_stage = AccountSnapshotStage(
            state_root,
            artifacts,
            profiles_loader=recompute_loader,
        )
        recompute_result = snapshot_stage.run(
            StageContext(job_id="offline-recompute", scope="accounts", skip_sync=True)
        )
        artifact_keys = {ref.key for ref in recompute_result.artifacts}
        assert "account/isa.json" in artifact_keys
        assert "account/invest.json" not in artifact_keys
    finally:
        settings.close()
