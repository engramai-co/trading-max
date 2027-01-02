from __future__ import annotations

import json
import subprocess
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import trading_max.onboarding as onboarding
from trading_max.onboarding import (
    OnboardingError,
    _configure_trading212_profile,
    _request,
    configure_integrations,
)
from trading_max.source_checkout import SourceCheckout


@pytest.mark.parametrize("node_version", ["v20.19.0", "v22.18.0", "v18.20.8"])
def test_preflight_enforces_the_declared_minimum_node_release(
    tmp_path: Path,
    monkeypatch,
    node_version: str,
) -> None:
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    monkeypatch.setattr(
        onboarding,
        "_tool_version",
        lambda command, *_args: node_version if command == "node" else "fixture",
    )
    monkeypatch.setattr(
        onboarding,
        "inspect_source_checkout",
        lambda root: SourceCheckout(root, "a" * 40, "main", False, "origin"),
    )

    with pytest.raises(OnboardingError, match=r"22\.19"):
        onboarding.preflight(tmp_path)


@pytest.mark.parametrize("node_version", ["v22.19.0", "v22.22.2", "v24.1.0"])
def test_preflight_accepts_supported_node_releases(
    tmp_path: Path,
    monkeypatch,
    node_version: str,
) -> None:
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    monkeypatch.setattr(
        onboarding,
        "_tool_version",
        lambda command, *_args: node_version if command == "node" else "fixture",
    )
    monkeypatch.setattr(
        onboarding,
        "inspect_source_checkout",
        lambda root: SourceCheckout(root, "a" * 40, "main", False, "origin"),
    )

    onboarding.preflight(tmp_path)


@pytest.mark.parametrize("node_version", ["v20", "v20.19", "v20.19.0-rc.1", "unknown"])
def test_preflight_reports_malformed_node_versions(
    tmp_path: Path,
    monkeypatch,
    node_version: str,
) -> None:
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    monkeypatch.setattr(
        onboarding,
        "_tool_version",
        lambda command, *_args: node_version if command == "node" else "fixture",
    )

    with pytest.raises(OnboardingError, match="could not parse Node version"):
        onboarding.preflight(tmp_path)


def test_empty_tool_version_is_a_controlled_onboarding_error(monkeypatch) -> None:
    monkeypatch.setattr(onboarding.shutil, "which", lambda command: command)
    monkeypatch.setattr(
        onboarding.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, "", ""),
    )

    with pytest.raises(OnboardingError, match="returned no version information"):
        onboarding._tool_version("node", "--version")


def test_request_reports_malformed_local_api_json() -> None:
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda _request: httpx.Response(200, text="not JSON"))
        ) as client,
        pytest.raises(OnboardingError, match="unexpected response"),
    ):
        _request(client, "GET", "http://127.0.0.1:8421/v1/settings/integrations", token="synthetic")


def test_request_reports_connection_failure_without_transport_detail() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("synthetic-sensitive-transport-detail")

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(OnboardingError, match="could not reach the local API") as error,
    ):
        _request(client, "GET", "http://127.0.0.1:8421/v1/settings/integrations", token="synthetic")
    assert "synthetic-sensitive" not in str(error.value)


def test_preserving_analysis_configuration_does_not_claim_fake_provider_or_no_egress(
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setattr(onboarding, "_choose", lambda *_args, **_kwargs: 0)
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: pytest.fail("keeping configuration must not query providers")
        )
    ) as client:
        assert not onboarding._configure_llm(client, token="synthetic")
    output = capsys.readouterr().out
    assert "current analysis configuration kept" in output
    assert "fake provider kept" not in output
    assert "no portfolio data will leave" not in output


def test_foreground_onboarding_start_command_preserves_the_selected_state_root(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    app_root = tmp_path / "checkout"
    build = app_root / "apps" / "web" / ".next"
    build.mkdir(parents=True)
    (build / "BUILD_ID").write_text("synthetic-build", encoding="utf-8")
    state_root = tmp_path / "isolated state"
    monkeypatch.setattr(onboarding, "preflight", lambda _root: None)
    monkeypatch.setattr(
        onboarding,
        "_load_bootstrap",
        lambda _path: {
            "TRADING_MAX_API_TOKEN": "synthetic",
            "PORTFOLIO_BACKEND_TOKEN": "synthetic",
        },
    )
    monkeypatch.setattr(onboarding, "configure_integrations", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(onboarding, "install_macos_service", lambda _options: False)

    @contextmanager
    def fake_api(**_kwargs):
        yield None

    monkeypatch.setattr(onboarding, "temporary_api", fake_api)
    options = onboarding.OnboardingOptions(app_root, state_root, False, False, "skip", False)

    assert onboarding.onboard(options, initialize=lambda _root: 0) == 0
    assert f"TRADING_MAX_STATE_ROOT='{state_root}' deploy/local/start.sh" in capsys.readouterr().out


def test_supported_web_start_is_loopback_only() -> None:
    repository = Path(__file__).resolve().parents[4]
    package = json.loads((repository / "apps" / "web" / "package.json").read_text(encoding="utf-8"))

    start = package["scripts"]["start"]
    assert "--hostname 127.0.0.1" in start
    assert "--port 3413" in start


def test_request_redacts_provider_failure_detail() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer internal-token"
        return httpx.Response(
            422,
            json={
                "detail": {
                    "code": "provider_auth_failed",
                    "message": "integration test failed; no secret was returned",
                }
            },
        )

    with (
        httpx.Client(
            base_url="http://127.0.0.1:8421",
            transport=httpx.MockTransport(handler),
        ) as client,
        pytest.raises(
            OnboardingError,
            match="integration test failed; no secret was returned",
        ),
    ):
        _request(
            client,
            "POST",
            "/v1/settings/llm/providers/opencode/test",
            token="internal-token",
            payload={"apiKey": "not-logged", "model": "deepseek-v4-flash"},
        )


def test_noninteractive_integration_setup_makes_no_requests() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    with httpx.Client(
        base_url="http://127.0.0.1:8421",
        transport=httpx.MockTransport(handler),
    ) as client:
        assert (
            configure_integrations(
                client,
                token="internal-token",
                interactive=False,
            )
            is False
        )
    assert requests == []


def test_broker_connection_is_tested_before_it_is_saved(monkeypatch) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/test"):
            return httpx.Response(
                200,
                json={
                    "integrationId": "trading212:invest",
                    "status": "succeeded",
                    "testedAt": "2026-08-12T00:00:00Z",
                    "message": "ok",
                    "validationToken": "short-lived-receipt",
                },
            )
        return httpx.Response(
            200,
            json={
                "integrationId": "trading212:invest",
                "provider": "trading212",
                "profile": "invest",
                "enabled": True,
                "configured": True,
                "needsSecret": False,
                "lastTestStatus": "succeeded",
                "revision": 1,
                "updatedAt": "2026-08-12T00:00:00Z",
            },
        )

    answers = iter(["key-id", "secret-value"])
    monkeypatch.setattr("trading_max.onboarding._confirm", lambda *_args, **_kwargs: True)
    with httpx.Client(
        base_url="http://127.0.0.1:8421",
        transport=httpx.MockTransport(handler),
    ) as client:
        assert _configure_trading212_profile(
            client,
            token="internal-token",
            profile="invest",
            secret_reader=lambda _prompt: next(answers),
        )

    assert [request.method for request in requests] == ["POST", "PUT"]
    tested = json.loads(requests[0].content)
    saved = json.loads(requests[1].content)
    assert tested["secretKey"] == "secret-value"
    assert saved["validationToken"] == "short-lived-receipt"
    assert all(request.headers["authorization"] == "Bearer internal-token" for request in requests)


def test_strict_setup_uses_a_temporary_session_and_revokes_on_failure():
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "POST":
            assert "authorization" not in request.headers
            return httpx.Response(201, json={"id": "setup", "token": "synthetic-device"})
        assert request.headers["authorization"] == "Bearer synthetic-device"
        return httpx.Response(204)

    bootstrap = {
        "TRADING_MAX_API_TOKEN": "synthetic-secret",
        "TRADING_MAX_REQUIRE_DEVICE_SESSIONS": "true",
    }
    with (
        httpx.Client(base_url=onboarding.API_URL, transport=httpx.MockTransport(handle)) as client,
        pytest.raises(RuntimeError, match="setup failed"),
        onboarding.setup_session(client, bootstrap) as token,
    ):
        assert token == "synthetic-device"
        raise RuntimeError("setup failed")
    assert seen == [("POST", "/v1/device-sessions"), ("DELETE", "/v1/device-sessions/setup")]


def _mock_httpx_client(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    real_client = httpx.Client

    def make_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(onboarding.httpx, "Client", make_client)


@pytest.mark.parametrize(
    ("health_payload", "ready_payload", "web_status", "expected_reason"),
    [
        (
            {"status": "degraded", "latestRunId": None, "worker": None, "web": None},
            {"status": "not_ready", "latestRunId": None, "worker": None},
            200,
            "worker is not healthy",
        ),
        (
            {
                "status": "degraded",
                "latestRunId": None,
                "worker": {"healthy": False},
                "web": {"buildId": "b1"},
            },
            {"status": "not_ready", "latestRunId": None, "worker": {"healthy": False}},
            200,
            "worker is not healthy",
        ),
        (
            {"status": "degraded", "latestRunId": None, "worker": {"healthy": True}, "web": None},
            {"status": "not_ready", "latestRunId": None, "worker": {"healthy": True}},
            200,
            "web runtime heartbeat is unavailable",
        ),
        (
            {
                "status": "degraded",
                "latestRunId": None,
                "worker": {"healthy": True},
                "web": {"buildId": "b1"},
            },
            {
                "status": "not_ready",
                "latestRunId": None,
                "bootstrapError": onboarding._EMPTY_STORE_BOOTSTRAP_ERROR,
                "worker": {"healthy": True},
            },
            503,
            "web UI returned HTTP 503",
        ),
        (
            {
                "status": "degraded",
                "latestRunId": None,
                "worker": {"healthy": True},
                "web": {"buildId": "b1"},
            },
            {
                "status": "not_ready",
                "latestRunId": None,
                "bootstrapError": onboarding._EMPTY_STORE_BOOTSTRAP_ERROR,
                "worker": {"healthy": True},
            },
            307,
            "web UI returned HTTP 307",
        ),
        (
            {
                "status": "degraded",
                "latestRunId": None,
                "bootstrapError": "RuntimeError: failed to open store",
                "worker": {"healthy": True},
                "web": {"buildId": "b1"},
            },
            {
                "status": "not_ready",
                "latestRunId": None,
                "bootstrapError": "RuntimeError: failed to open store",
                "worker": {"healthy": True},
            },
            200,
            "API bootstrap error",
        ),
        (
            {
                "status": "degraded",
                "latestRunId": None,
                "bootstrapError": None,
                "worker": {"healthy": True},
                "web": {"buildId": "b1"},
            },
            {
                "status": "not_ready",
                "latestRunId": None,
                "bootstrapError": "RuntimeError: synthetic-secret-bootstrap-error",
                "worker": {"healthy": True},
            },
            200,
            "API bootstrap error",
        ),
        (
            {
                "status": "degraded",
                "latestRunId": None,
                "worker": {"healthy": True},
                "web": {"buildId": "b1"},
            },
            {
                "status": "not_ready",
                "latestRunId": None,
                "worker": {"healthy": False},
            },
            200,
            "worker is not healthy",
        ),
    ],
)
def test_wait_for_service_rejects_partial_or_degraded_startup(
    monkeypatch: pytest.MonkeyPatch,
    health_payload: dict[str, object],
    ready_payload: dict[str, object],
    web_status: int,
    expected_reason: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json=health_payload)
        if request.url.path == "/ready":
            return httpx.Response(200, json=ready_payload)
        return httpx.Response(web_status, text="synthetic web")

    _mock_httpx_client(monkeypatch, handler)
    with pytest.raises(OnboardingError, match=expected_reason) as error:
        onboarding._wait_for_service(timeout_seconds=0.05, poll_interval=0.0)
    assert "RuntimeError" not in str(error.value)
    assert "synthetic-secret" not in str(error.value)
    assert "failed to open store" not in str(error.value)


@pytest.mark.parametrize(
    ("snapshot_ready", "broker_configured"),
    [
        (False, False),
        (False, True),
        (True, False),
    ],
)
def test_service_onboarding_separates_running_services_from_first_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    snapshot_ready: bool,
    broker_configured: bool,
) -> None:
    app_root = tmp_path / "checkout"
    build = app_root / "apps" / "web" / ".next"
    build.mkdir(parents=True)
    (build / "BUILD_ID").write_text("synthetic-build", encoding="utf-8")
    state_root = tmp_path / "state"
    monkeypatch.setattr(onboarding, "preflight", lambda _root: None)
    monkeypatch.setattr(
        onboarding,
        "_load_bootstrap",
        lambda _path: {
            "TRADING_MAX_API_TOKEN": "synthetic-secret",
            "PORTFOLIO_BACKEND_TOKEN": "synthetic-secret",
        },
    )
    monkeypatch.setattr(
        onboarding,
        "configure_integrations",
        lambda *_args, **_kwargs: broker_configured,
    )
    monkeypatch.setattr(onboarding, "install_macos_service", lambda _options: True)

    @contextmanager
    def fake_api(**_kwargs):
        yield None

    monkeypatch.setattr(onboarding, "temporary_api", fake_api)
    opened: list[str] = []
    monkeypatch.setattr(onboarding.webbrowser, "open", lambda url: opened.append(url) or True)

    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.url.path == "/health":
            return httpx.Response(
                200,
                json={
                    "status": "ok" if snapshot_ready else "degraded",
                    "latestRunId": "run-1" if snapshot_ready else None,
                    "bootstrapError": None
                    if snapshot_ready
                    else onboarding._EMPTY_STORE_BOOTSTRAP_ERROR,
                    "worker": {"healthy": True},
                    "web": {"buildId": "synthetic-build"},
                },
            )
        if request.url.path == "/ready":
            return httpx.Response(
                200,
                json={
                    "status": "ready" if snapshot_ready else "not_ready",
                    "latestRunId": "run-1" if snapshot_ready else None,
                    "bootstrapError": None
                    if snapshot_ready
                    else onboarding._EMPTY_STORE_BOOTSTRAP_ERROR,
                    "worker": {"healthy": True},
                },
            )
        if request.url.path == "/v1/jobs/refresh":
            return httpx.Response(200, json={"jobId": "job-1"})
        if request.url.path == "/":
            return httpx.Response(200, text="<html>synthetic</html>")
        raise AssertionError(request.url)

    _mock_httpx_client(monkeypatch, handler)
    options = onboarding.OnboardingOptions(app_root, state_root, False, False, "install", True)

    assert onboarding.onboard(options, initialize=lambda _root: 0) == 0
    output = capsys.readouterr().out
    assert ("GET", "/health") in requests
    assert ("GET", "/ready") in requests
    assert ("GET", "/") in requests
    assert "worker healthy" in output
    assert f"web responding at {onboarding.WEB_URL}" in output
    if snapshot_ready:
        assert "snapshot ready (run-1)" in output
        assert f"Trading Max available at {onboarding.WEB_URL}" in output
        assert "Onboarding complete." in output
        assert opened == [onboarding.WEB_URL]
    else:
        assert f"Trading Max available at {onboarding.WEB_URL}" not in output
        assert "Onboarding complete." not in output
        assert "follow progress from Health" not in output
        assert opened == [f"{onboarding.WEB_URL}/settings?tab=accounts"]
        assert f"{onboarding.WEB_URL}/settings?tab=accounts" in output
        assert "confirm broker totals" in output
        if broker_configured:
            assert ("POST", "/v1/jobs/refresh") in requests
            assert "first portfolio refresh queued" in output
            assert "wait for the first sync" in output
        else:
            assert ("POST", "/v1/jobs/refresh") not in requests
            assert "connect accounts, start the first sync" in output


def test_service_onboarding_does_not_open_browser_when_only_api_responds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app_root = tmp_path / "checkout"
    build = app_root / "apps" / "web" / ".next"
    build.mkdir(parents=True)
    (build / "BUILD_ID").write_text("synthetic-build", encoding="utf-8")
    state_root = tmp_path / "state"
    monkeypatch.setattr(onboarding, "preflight", lambda _root: None)
    monkeypatch.setattr(
        onboarding,
        "_load_bootstrap",
        lambda _path: {
            "TRADING_MAX_API_TOKEN": "synthetic-secret",
            "PORTFOLIO_BACKEND_TOKEN": "synthetic-secret",
        },
    )
    monkeypatch.setattr(onboarding, "configure_integrations", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(onboarding, "install_macos_service", lambda _options: True)

    @contextmanager
    def fake_api(**_kwargs):
        yield None

    monkeypatch.setattr(onboarding, "temporary_api", fake_api)
    opened: list[str] = []
    monkeypatch.setattr(onboarding.webbrowser, "open", lambda url: opened.append(url) or True)
    clock = [0.0]
    monkeypatch.setattr(onboarding.time, "monotonic", lambda: clock[0])

    def advance(_seconds: float) -> None:
        clock[0] += 30.0

    monkeypatch.setattr(onboarding.time, "sleep", advance)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(
                200,
                json={"status": "degraded", "latestRunId": None, "worker": None, "web": None},
            )
        raise AssertionError(f"unexpected request: {request.url}")

    _mock_httpx_client(monkeypatch, handler)
    options = onboarding.OnboardingOptions(app_root, state_root, False, False, "install", True)

    with pytest.raises(OnboardingError, match="worker is not healthy"):
        onboarding.onboard(options, initialize=lambda _root: 0)
    output = capsys.readouterr().out
    assert "Trading Max available" not in output
    assert opened == []


@pytest.mark.parametrize(
    ("bootstrap", "expected"),
    [
        ({}, onboarding.WEB_URL),
        ({"TRADING_MAX_WEB_PORT": ""}, onboarding.WEB_URL),
        ({"TRADING_MAX_WEB_PORT": "   "}, onboarding.WEB_URL),
        ({"TRADING_MAX_WEB_PORT": "3791"}, "http://127.0.0.1:3791"),
        ({"TRADING_MAX_WEB_PORT": " 3791 "}, "http://127.0.0.1:3791"),
        ({"TRADING_MAX_WEB_PORT": "1"}, "http://127.0.0.1:1"),
        ({"TRADING_MAX_WEB_PORT": "65535"}, "http://127.0.0.1:65535"),
    ],
)
def test_resolve_web_url_uses_loopback_bootstrap_port(
    bootstrap: dict[str, str],
    expected: str,
) -> None:
    assert onboarding._resolve_web_url(bootstrap) == expected


@pytest.mark.parametrize(
    "raw_port",
    [
        "0",
        "65536",
        "-1",
        "abc",
        "http://evil.example:3791",
        "127.0.0.1:3791",
        "3791/path",
        "synthetic-secret-port",
        "٣٧٩١",
    ],
)
def test_resolve_web_url_rejects_invalid_port_without_echoing_value(raw_port: str) -> None:
    with pytest.raises(
        OnboardingError,
        match="TRADING_MAX_WEB_PORT must be an integer between 1 and 65535",
    ) as error:
        onboarding._resolve_web_url({"TRADING_MAX_WEB_PORT": raw_port})
    assert raw_port not in str(error.value)


def test_onboard_rejects_invalid_web_port_before_service_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_root = tmp_path / "checkout"
    build = app_root / "apps" / "web" / ".next"
    build.mkdir(parents=True)
    (build / "BUILD_ID").write_text("synthetic-build", encoding="utf-8")
    state_root = tmp_path / "state"
    monkeypatch.setattr(onboarding, "preflight", lambda _root: None)
    monkeypatch.setattr(
        onboarding,
        "_load_bootstrap",
        lambda _path: {
            "TRADING_MAX_API_TOKEN": "synthetic-secret",
            "PORTFOLIO_BACKEND_TOKEN": "synthetic-secret",
            "TRADING_MAX_WEB_PORT": "http://evil.example:3791",
        },
    )
    monkeypatch.setattr(
        onboarding,
        "install_macos_service",
        lambda _options: pytest.fail("service installer must not run with invalid web port"),
    )
    monkeypatch.setattr(
        onboarding.webbrowser,
        "open",
        lambda _url: pytest.fail("browser must not open with invalid web port"),
    )
    options = onboarding.OnboardingOptions(app_root, state_root, False, False, "install", True)

    with pytest.raises(
        OnboardingError,
        match="TRADING_MAX_WEB_PORT must be an integer between 1 and 65535",
    ) as error:
        onboarding.onboard(options, initialize=lambda _root: 0)
    assert "evil.example" not in str(error.value)


def test_service_onboarding_uses_configured_web_port_when_default_port_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app_root = tmp_path / "checkout"
    build = app_root / "apps" / "web" / ".next"
    build.mkdir(parents=True)
    (build / "BUILD_ID").write_text("synthetic-build", encoding="utf-8")
    state_root = tmp_path / "state"
    web_url = "http://127.0.0.1:3791"
    monkeypatch.setattr(onboarding, "preflight", lambda _root: None)
    monkeypatch.setattr(
        onboarding,
        "_load_bootstrap",
        lambda _path: {
            "TRADING_MAX_API_TOKEN": "synthetic-secret",
            "PORTFOLIO_BACKEND_TOKEN": "synthetic-secret",
            "TRADING_MAX_WEB_PORT": "3791",
        },
    )
    monkeypatch.setattr(onboarding, "configure_integrations", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(onboarding, "install_macos_service", lambda _options: True)

    @contextmanager
    def fake_api(**_kwargs):
        yield None

    monkeypatch.setattr(onboarding, "temporary_api", fake_api)
    opened: list[str] = []
    monkeypatch.setattr(onboarding.webbrowser, "open", lambda url: opened.append(url) or True)
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requests.append((request.method, url))
        if request.url.port == 3413:
            raise httpx.ConnectError("default port is unavailable")
        if url == f"{onboarding.API_URL}/health":
            return httpx.Response(
                200,
                json={
                    "status": "degraded",
                    "latestRunId": None,
                    "bootstrapError": onboarding._EMPTY_STORE_BOOTSTRAP_ERROR,
                    "worker": {"healthy": True},
                    "web": {"buildId": "synthetic-build"},
                },
            )
        if url == f"{onboarding.API_URL}/ready":
            return httpx.Response(
                200,
                json={
                    "status": "not_ready",
                    "latestRunId": None,
                    "bootstrapError": onboarding._EMPTY_STORE_BOOTSTRAP_ERROR,
                    "worker": {"healthy": True},
                },
            )
        if url == f"{web_url}/":
            return httpx.Response(200, text="<html>synthetic web</html>")
        if url == f"{onboarding.API_URL}/v1/jobs/refresh":
            return httpx.Response(200, json={"jobId": "job-1"})
        raise AssertionError(f"unexpected request: {url}")

    _mock_httpx_client(monkeypatch, handler)
    options = onboarding.OnboardingOptions(app_root, state_root, False, False, "install", True)

    assert onboarding.onboard(options, initialize=lambda _root: 0) == 0
    output = capsys.readouterr().out
    assert ("GET", f"{web_url}/") in requests
    assert all(":3413" not in url for _method, url in requests)
    assert requests.count(("POST", f"{onboarding.API_URL}/v1/jobs/refresh")) == 1
    assert f"web responding at {web_url}" in output
    assert f"{web_url}/settings?tab=accounts" in output
    assert onboarding.WEB_URL not in output
    assert "first portfolio refresh queued" in output
    assert opened == [f"{web_url}/settings?tab=accounts"]


def test_service_onboarding_rejects_failing_configured_web_port_despite_healthy_default_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app_root = tmp_path / "checkout"
    build = app_root / "apps" / "web" / ".next"
    build.mkdir(parents=True)
    (build / "BUILD_ID").write_text("synthetic-build", encoding="utf-8")
    state_root = tmp_path / "state"
    web_url = "http://127.0.0.1:3791"
    monkeypatch.setattr(onboarding, "preflight", lambda _root: None)
    monkeypatch.setattr(
        onboarding,
        "_load_bootstrap",
        lambda _path: {
            "TRADING_MAX_API_TOKEN": "synthetic-secret",
            "PORTFOLIO_BACKEND_TOKEN": "synthetic-secret",
            "TRADING_MAX_WEB_PORT": "3791",
        },
    )
    monkeypatch.setattr(onboarding, "configure_integrations", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(onboarding, "install_macos_service", lambda _options: True)

    @contextmanager
    def fake_api(**_kwargs):
        yield None

    monkeypatch.setattr(onboarding, "temporary_api", fake_api)
    opened: list[str] = []
    monkeypatch.setattr(onboarding.webbrowser, "open", lambda url: opened.append(url) or True)
    clock = [0.0]
    monkeypatch.setattr(onboarding.time, "monotonic", lambda: clock[0])

    def advance(_seconds: float) -> None:
        clock[0] += 30.0

    monkeypatch.setattr(onboarding.time, "sleep", advance)
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requests.append((request.method, url))
        if request.url.port == 3413:
            return httpx.Response(200, text="<html>unrelated app</html>")
        if url == f"{onboarding.API_URL}/health":
            return httpx.Response(
                200,
                json={
                    "status": "degraded",
                    "latestRunId": None,
                    "bootstrapError": onboarding._EMPTY_STORE_BOOTSTRAP_ERROR,
                    "worker": {"healthy": True},
                    "web": {"buildId": "synthetic-build"},
                },
            )
        if url == f"{onboarding.API_URL}/ready":
            return httpx.Response(
                200,
                json={
                    "status": "not_ready",
                    "latestRunId": None,
                    "bootstrapError": onboarding._EMPTY_STORE_BOOTSTRAP_ERROR,
                    "worker": {"healthy": True},
                },
            )
        if url == f"{web_url}/":
            return httpx.Response(503, text="unavailable")
        raise AssertionError(f"unexpected request: {url}")

    _mock_httpx_client(monkeypatch, handler)
    options = onboarding.OnboardingOptions(app_root, state_root, False, False, "install", True)

    with pytest.raises(OnboardingError, match="web UI returned HTTP 503"):
        onboarding.onboard(options, initialize=lambda _root: 0)
    output = capsys.readouterr().out
    assert ("GET", f"{web_url}/") in requests
    assert all(":3413" not in url for _method, url in requests)
    assert all(path != f"{onboarding.API_URL}/v1/jobs/refresh" for _method, path in requests)
    assert "web responding" not in output
    assert "Trading Max available" not in output
    assert onboarding.WEB_URL not in output
    assert opened == []


def test_foreground_onboarding_displays_configured_web_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app_root = tmp_path / "checkout"
    build = app_root / "apps" / "web" / ".next"
    build.mkdir(parents=True)
    (build / "BUILD_ID").write_text("synthetic-build", encoding="utf-8")
    state_root = tmp_path / "state"
    monkeypatch.setattr(onboarding, "preflight", lambda _root: None)
    monkeypatch.setattr(
        onboarding,
        "_load_bootstrap",
        lambda _path: {
            "TRADING_MAX_API_TOKEN": "synthetic-secret",
            "PORTFOLIO_BACKEND_TOKEN": "synthetic-secret",
            "TRADING_MAX_WEB_PORT": "3791",
        },
    )
    monkeypatch.setattr(onboarding, "configure_integrations", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(onboarding, "install_macos_service", lambda _options: False)

    @contextmanager
    def fake_api(**_kwargs):
        yield None

    monkeypatch.setattr(onboarding, "temporary_api", fake_api)
    options = onboarding.OnboardingOptions(app_root, state_root, False, False, "skip", False)

    assert onboarding.onboard(options, initialize=lambda _root: 0) == 0
    output = capsys.readouterr().out
    assert "http://127.0.0.1:3791" in output
    assert "http://127.0.0.1:3791/settings" in output
    assert onboarding.WEB_URL not in output
