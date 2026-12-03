"""Verify CORS and origin enforcement across web, desktop, workspace, demo, and dev modes."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from trading_max.cli import _bootstrap_defaults

from services.api.trading_max_api.app import create_app
from services.api.trading_max_api.config import DEFAULT_ALLOWED_ORIGINS, Settings
from services.api.trading_max_api.credentials import InMemoryCredentialStore

ROOT = Path(__file__).resolve().parents[3]


def _load_supervisor():
    spec = importlib.util.spec_from_file_location(
        "desktop_supervisor_cors_test",
        ROOT / "apps/desktop/scripts/supervisor.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _assert_origin_allowed(client: TestClient, auth: dict[str, str], origin: str) -> None:
    headers = {**auth, "Origin": origin}
    get_resp = client.get("/health", headers=headers)
    assert get_resp.status_code == 200, origin
    assert get_resp.headers.get("access-control-allow-origin") == origin

    patch_resp = client.patch("/v1/profile", headers=headers, json={"displayName": "Local"})
    assert patch_resp.status_code == 200, origin
    assert patch_resp.headers.get("access-control-allow-origin") == origin

    preflight = client.options(
        "/v1/profile",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "Authorization, Content-Type",
        },
    )
    assert preflight.status_code == 200, origin
    assert preflight.headers.get("access-control-allow-origin") == origin


def _assert_origin_rejected_in_production(
    client: TestClient,
    auth: dict[str, str],
    origin: str,
) -> None:
    headers = {**auth, "Origin": origin}
    get_resp = client.get("/health", headers=headers)
    assert get_resp.status_code == 403, origin
    assert get_resp.json()["code"] == "origin_not_allowed"
    assert "access-control-allow-origin" not in get_resp.headers

    patch_resp = client.patch("/v1/profile", headers=headers, json={"displayName": "Local"})
    assert patch_resp.status_code == 403, origin
    assert patch_resp.json()["code"] == "origin_not_allowed"
    assert "access-control-allow-origin" not in patch_resp.headers

    preflight = client.options(
        "/v1/profile",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "Authorization, Content-Type",
        },
    )
    assert preflight.status_code == 403, origin
    assert preflight.json()["code"] == "origin_not_allowed"
    assert "access-control-allow-origin" not in preflight.headers


def test_default_settings_preserve_1978_allowed_origins_and_custom_precedence(
    tmp_path: Path,
    monkeypatch,
) -> None:
    expected = ("http://127.0.0.1:3412", "http://localhost:3412")
    assert expected == DEFAULT_ALLOWED_ORIGINS

    monkeypatch.setenv("TRADING_MAX_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("TRADING_MAX_ALLOWED_ORIGINS", raising=False)
    assert Settings(data_root=tmp_path).allowed_origins == expected
    assert Settings.from_env().allowed_origins == expected

    for blank_value in ("", "   ", " , "):
        monkeypatch.setenv("TRADING_MAX_ALLOWED_ORIGINS", blank_value)
        assert Settings.from_env().allowed_origins == expected

    monkeypatch.setenv(
        "TRADING_MAX_ALLOWED_ORIGINS",
        "http://127.0.0.1:3413, http://localhost:3413",
    )
    assert Settings.from_env().allowed_origins == (
        "http://127.0.0.1:3413",
        "http://localhost:3413",
    )


@pytest.mark.parametrize("configured_origins", [None, "", "   ", " , ", "direct"])
def test_production_mode_keeps_default_3412_origins_working(
    tmp_path: Path,
    monkeypatch,
    configured_origins: str | None,
) -> None:
    state_root = tmp_path / "state"
    monkeypatch.setenv("TRADING_MAX_ENV", "production")
    monkeypatch.setenv("TRADING_MAX_DATA_ROOT", str(state_root))
    monkeypatch.setenv("TRADING_MAX_API_TOKEN", "synthetic-token")
    if configured_origins == "direct":
        monkeypatch.delenv("TRADING_MAX_ALLOWED_ORIGINS", raising=False)
        settings = Settings(data_root=state_root, api_token="synthetic-token")
    else:
        if configured_origins is None:
            monkeypatch.delenv("TRADING_MAX_ALLOWED_ORIGINS", raising=False)
        else:
            monkeypatch.setenv("TRADING_MAX_ALLOWED_ORIGINS", configured_origins)
        settings = Settings.from_env()

    settings.validate_runtime_mode()
    assert settings.allowed_origins == DEFAULT_ALLOWED_ORIGINS

    app = create_app(settings, credential_store=InMemoryCredentialStore())
    auth = {"Authorization": "Bearer synthetic-token"}
    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        health = client.get("/health", headers=auth)
        assert health.status_code == 200
        assert "access-control-allow-origin" not in health.headers

        proxied_write = client.patch("/v1/profile", headers=auth, json={"displayName": "Local"})
        assert proxied_write.status_code == 200
        assert "access-control-allow-origin" not in proxied_write.headers

        for origin in DEFAULT_ALLOWED_ORIGINS:
            _assert_origin_allowed(client, auth, origin)

        for disallowed in (
            "http://127.0.0.1:3413",
            "http://localhost:3000",
            "tauri://localhost",
            "https://workspace.example.net",
        ):
            _assert_origin_rejected_in_production(client, auth, disallowed)

    with TestClient(
        create_app(settings, credential_store=InMemoryCredentialStore()),
        base_url="http://127.0.0.1:3412",
    ) as docs_client:
        assert docs_client.get("/docs").status_code == 200
        assert docs_client.get("/openapi.json").status_code == 200
        _assert_origin_allowed(docs_client, auth, "http://127.0.0.1:3412")


def test_production_mode_explicit_custom_list_takes_precedence_over_3412(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("TRADING_MAX_ENV", "production")
    monkeypatch.setenv("TRADING_MAX_DATA_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("TRADING_MAX_API_TOKEN", "synthetic-token")
    monkeypatch.setenv(
        "TRADING_MAX_ALLOWED_ORIGINS",
        "https://custom.example.net, http://127.0.0.1:3413",
    )

    settings = Settings.from_env()
    settings.validate_runtime_mode()
    assert settings.allowed_origins == ("https://custom.example.net", "http://127.0.0.1:3413")

    app = create_app(settings, credential_store=InMemoryCredentialStore())
    auth = {"Authorization": "Bearer synthetic-token"}
    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        assert client.get("/health", headers=auth).status_code == 200

        for allowed in settings.allowed_origins:
            _assert_origin_allowed(client, auth, allowed)

        for overridden_default in DEFAULT_ALLOWED_ORIGINS:
            _assert_origin_rejected_in_production(client, auth, overridden_default)


def test_cli_bootstrap_preserves_explicit_3413_while_rejecting_3412(
    tmp_path: Path,
    monkeypatch,
) -> None:
    bootstrap = _bootstrap_defaults(
        tmp_path / "state",
        token="synthetic-token",
        credential_service="com.engram.trading-max.credentials.synthetic",
    )
    for key, value in bootstrap.items():
        monkeypatch.setenv(key, value)

    settings = Settings.from_env()
    settings.validate_runtime_mode()
    app = create_app(settings, credential_store=InMemoryCredentialStore())
    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        auth = {"Authorization": "Bearer synthetic-token"}
        assert client.get("/health", headers=auth).status_code == 200

        for allowed in ("http://127.0.0.1:3413", "http://localhost:3413"):
            _assert_origin_allowed(client, auth, allowed)

        for rejected in DEFAULT_ALLOWED_ORIGINS:
            _assert_origin_rejected_in_production(client, auth, rejected)


@pytest.mark.parametrize("workspace_id", [None, "synthetic-workspace-id"])
def test_desktop_demo_and_local_workspace_modes(
    tmp_path: Path,
    monkeypatch,
    workspace_id: str | None,
) -> None:
    supervisor = _load_supervisor()
    env = supervisor.clean_environment(
        tmp_path / "state",
        42100,
        42101,
        "synthetic-token",
        workspace_id=workspace_id,
    )
    for key in (
        "TRADING_MAX_ENV",
        "TRADING_MAX_DATA_ROOT",
        "TRADING_MAX_API_TOKEN",
        "TRADING_MAX_ALLOWED_ORIGINS",
    ):
        monkeypatch.setenv(key, env[key])

    supervised_settings = Settings.from_env()
    supervised_app = create_app(supervised_settings, credential_store=InMemoryCredentialStore())
    with TestClient(supervised_app, base_url="http://127.0.0.1:42100") as client:
        auth = {"Authorization": "Bearer synthetic-token"}
        assert client.get("/health", headers=auth).status_code == 200

        web_origin = "http://127.0.0.1:42101"
        _assert_origin_allowed(client, auth, web_origin)

        for disallowed in (*DEFAULT_ALLOWED_ORIGINS, "tauri://localhost"):
            resp = client.get("/health", headers={**auth, "Origin": disallowed})
            assert resp.status_code == 200
            assert "access-control-allow-origin" not in resp.headers


def test_dev_server_mode_preserves_3412_cors_while_serving_proxy_requests(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("TRADING_MAX_ENV", "development")
    monkeypatch.setenv("TRADING_MAX_DATA_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("TRADING_MAX_API_TOKEN", "synthetic-token")
    monkeypatch.delenv("TRADING_MAX_ALLOWED_ORIGINS", raising=False)

    settings = Settings.from_env()
    assert settings.allowed_origins == DEFAULT_ALLOWED_ORIGINS
    app = create_app(settings, credential_store=InMemoryCredentialStore())
    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        auth = {"Authorization": "Bearer synthetic-token"}
        assert client.get("/health", headers=auth).status_code == 200
        assert (
            client.patch("/v1/profile", headers=auth, json={"displayName": "Dev"}).status_code
            == 200
        )

        for default_origin in DEFAULT_ALLOWED_ORIGINS:
            _assert_origin_allowed(client, auth, default_origin)

        for dev_origin in ("http://localhost:3000", "http://127.0.0.1:3000"):
            resp = client.get("/health", headers={**auth, "Origin": dev_origin})
            assert resp.status_code == 200
            assert "access-control-allow-origin" not in resp.headers
            preflight = client.options(
                "/v1/profile",
                headers={
                    "Origin": dev_origin,
                    "Access-Control-Request-Method": "PATCH",
                    "Access-Control-Request-Headers": "Authorization, Content-Type",
                },
            )
            assert preflight.status_code == 400
            assert "access-control-allow-origin" not in preflight.headers


def test_desktop_tauri_csp_restricts_native_webview_connections_to_ipc() -> None:
    tauri_config = json.loads((ROOT / "apps/desktop/src-tauri/tauri.conf.json").read_text())
    csp = tauri_config["app"]["security"]["csp"]
    assert "connect-src ipc: http://ipc.localhost" in csp
