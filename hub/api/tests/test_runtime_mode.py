from __future__ import annotations

from pathlib import Path

import pytest
from trading_max_api.app import create_app
from trading_max_api.config import APP_ROOT, Settings, default_data_root
from trading_max_api.typed_analysis import TypedAnalysisManager
from trading_max_api.typed_jobs import TypedJobManager


def test_default_schedules_are_four_full_refreshes_and_24_7_intraday(tmp_path) -> None:
    settings = Settings(data_root=tmp_path)

    assert settings.full_refresh_times == ("06:30", "12:00", "17:30", "22:30")
    assert settings.intraday_interval_seconds == 600
    assert settings.intraday_window_start == "00:00"
    assert settings.intraday_window_end == "00:00"
    assert settings.intraday_weekdays == (1, 2, 3, 4, 5, 6, 7)
    assert settings.intraday_retention_days == 210


def test_legacy_single_nightly_time_remains_a_supported_environment_fallback(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(tmp_path))
    monkeypatch.delenv("TRADING_MAX_FULL_REFRESH_TIMES", raising=False)
    monkeypatch.setenv("TRADING_MAX_NIGHTLY_HOUR", "9")
    monkeypatch.setenv("TRADING_MAX_NIGHTLY_MINUTE", "15")

    assert Settings.from_env().full_refresh_times == ("09:15",)


def test_production_rejects_embedded_worker(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("TRADING_MAX_ENV", "production")
    settings = Settings(
        data_root=tmp_path,
        embedded_worker=True,
    )

    with pytest.raises(RuntimeError, match="EMBEDDED_WORKER"):
        settings.validate_runtime_mode()


def test_development_uses_typed_runtime_by_default(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("TRADING_MAX_ENV", raising=False)
    settings = Settings(
        data_root=tmp_path,
    )

    settings.validate_runtime_mode()


def test_production_requires_external_absolute_data_root(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("TRADING_MAX_ENV", "production")
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", "relative-state")

    with pytest.raises(RuntimeError, match="absolute path"):
        default_data_root()

    checkout_state = APP_ROOT / "runtime"
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(checkout_state))
    with pytest.raises(RuntimeError, match="outside the application checkout"):
        default_data_root()

    external_state = tmp_path / "checkout"
    settings = Settings(data_root=external_state, api_token="test-token")
    settings.validate_runtime_mode()


def test_typed_app_wires_typed_analysis_and_job_control_planes(tmp_path: Path) -> None:
    app = create_app(
        Settings(
            data_root=tmp_path / "state",
            llm_provider="fake",
            embedded_worker=False,
        )
    )

    assert isinstance(app.state.analysis, TypedAnalysisManager)
    assert isinstance(app.state.jobs, TypedJobManager)
    app.state.jobs.close()
    app.state.analysis.close()


@pytest.mark.parametrize("times", [None, "09:15,17:00"])
def test_legacy_or_custom_schedule_uses_its_final_slot_for_reconciliation(
    monkeypatch, tmp_path, times
):
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(tmp_path))
    monkeypatch.delenv("TRADING_MAX_DAILY_RECONCILIATION_TIME", raising=False)
    monkeypatch.setenv("TRADING_MAX_NIGHTLY_HOUR", "9")
    monkeypatch.setenv("TRADING_MAX_NIGHTLY_MINUTE", "15")
    if times is None:
        monkeypatch.delenv("TRADING_MAX_FULL_REFRESH_TIMES", raising=False)
    else:
        monkeypatch.setenv("TRADING_MAX_FULL_REFRESH_TIMES", times)
    settings = Settings.from_env()
    settings.validate()
    assert settings.daily_reconciliation_time == ("09:15" if times is None else "17:00")


def test_api_modules_share_single_source_migrations_and_repository_root(
    monkeypatch, tmp_path: Path
) -> None:
    from trading_max.infrastructure import default_migrations_dir, repository_root
    from trading_max_api import (
        analysis_repository,
        config,
        settings,
        typed_analysis,
    )

    expected_migrations = default_migrations_dir()
    assert (expected_migrations / "0001_initial.sql").is_file()
    assert expected_migrations == settings.MIGRATIONS
    assert expected_migrations == analysis_repository.MIGRATIONS
    assert expected_migrations == typed_analysis.MIGRATIONS
    assert repository_root() == APP_ROOT

    monkeypatch.setattr(config, "APP_ROOT", None)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TRADING_MAX_ENV", raising=False)
    monkeypatch.delenv("TRADING_MAX_STATE_ROOT", raising=False)
    assert config.default_data_root() == (tmp_path / "runtime").resolve()

    monkeypatch.setenv("TRADING_MAX_ENV", "production")
    external_state = tmp_path / "prod-state"
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(external_state))
    assert config.default_data_root() == external_state.resolve()
    prod_settings = Settings(data_root=external_state, api_token="synthetic-secret")
    prod_settings.validate_runtime_mode()


@pytest.mark.parametrize("value", ["off", "0", "No", "false", "1", "TRUE", " yes ", "on"])
def test_boolean_switches_accept_explicit_values(tmp_path, monkeypatch, value):
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(tmp_path))
    monkeypatch.setenv("TRADING_MAX_DIAGNOSTICS_ENABLED", value)
    assert Settings.from_env().diagnostics_enabled is (value in {"1", "TRUE", " yes ", "on"})


@pytest.mark.parametrize("value", ["", "treu"])
def test_boolean_switches_reject_ambiguous_values(tmp_path, monkeypatch, value):
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(tmp_path))
    monkeypatch.setenv("TRADING_MAX_DIAGNOSTICS_ENABLED", value)
    with pytest.raises(ValueError, match="TRADING_MAX_DIAGNOSTICS_ENABLED"):
        Settings.from_env()
