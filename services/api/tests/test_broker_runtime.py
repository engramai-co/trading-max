from services.api.trading_max_api.broker_runtime import broker_profiles_loader
from services.api.trading_max_api.settings import SettingsRepository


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
