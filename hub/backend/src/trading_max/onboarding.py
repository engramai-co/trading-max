"""First-run onboarding orchestration for a local Trading Max workstation."""

from __future__ import annotations

import getpass
import os
import shlex
import shutil
import stat
import subprocess
import sys
import time
import webbrowser
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .infrastructure.paths import repository_root
from .infrastructure.read_probe import make_probe
from .source_checkout import (
    CANONICAL_REPOSITORY,
    SourceCheckoutError,
    inspect_source_checkout,
)

API_URL = "http://127.0.0.1:8421"
WEB_URL = "http://127.0.0.1:3413"
SUPPORTED_NODE_VERSION = (22, 19, 0)
_EMPTY_STORE_BOOTSTRAP_ERROR = "FileNotFoundError: no typed snapshot has been published"
_WEB_RUNTIME_METADATA_FIELDS = ("version", "gitCommit", "buildTime", "buildId")


@dataclass(frozen=True, slots=True)
class ServiceReadiness:
    snapshot_ready: bool
    latest_run_id: str | None = None


class OnboardingError(RuntimeError):
    """A safe, operator-facing onboarding failure."""


@dataclass(frozen=True, slots=True)
class OnboardingOptions:
    app_root: Path
    state_root: Path
    interactive: bool
    build_web: bool
    service_action: str
    open_browser: bool


def _run(
    arguments: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> None:
    rendered = " ".join(arguments)
    print(f"  → {rendered}")
    try:
        subprocess.run(  # noqa: S603
            arguments,
            cwd=cwd,
            env=env,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise OnboardingError(f"command failed: {rendered}") from exc


def _tool_version(command: str, *arguments: str) -> str:
    executable = shutil.which(command)
    if executable is None:
        raise OnboardingError(f"required tool is missing: {command}")
    try:
        result = subprocess.run(  # noqa: S603
            [executable, *arguments],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise OnboardingError(f"could not run {command}") from exc
    output = (result.stdout or result.stderr).strip().splitlines()
    if not output:
        raise OnboardingError(f"{command} returned no version information")
    return output[0]


def preflight(app_root: Path) -> None:
    if not (app_root / "pyproject.toml").is_file():
        raise OnboardingError(f"not a Trading Max source checkout: {app_root}")
    print("\n[1/6] Checking the local toolchain")
    versions = {
        "Git": _tool_version("git", "--version"),
        "uv": _tool_version("uv", "--version"),
        "Node": _tool_version("node", "--version"),
        "npm": _tool_version("npm", "--version"),
    }
    try:
        node_version = tuple(int(part) for part in versions["Node"].removeprefix("v").split("."))
        if len(node_version) != 3:
            raise ValueError("expected major.minor.patch")
    except ValueError as exc:
        raise OnboardingError(f"could not parse Node version: {versions['Node']}") from exc
    if node_version < SUPPORTED_NODE_VERSION:
        raise OnboardingError("Node.js 22.19 or newer is required; Node 22 LTS is recommended")
    for label, value in versions.items():
        print(f"  ✓ {label}: {value}")
    try:
        source = inspect_source_checkout(app_root)
    except SourceCheckoutError as exc:
        raise OnboardingError(str(exc)) from exc
    if source.canonical_remote is None:
        raise OnboardingError(
            f"no remote points to the canonical {CANONICAL_REPOSITORY} repository"
        )
    if source.dirty:
        raise OnboardingError("the source checkout has uncommitted changes")
    print(f"  ✓ Source: {CANONICAL_REPOSITORY}@{source.commit[:12]} ({source.branch})")


def build_web(app_root: Path) -> None:
    print("\n[3/6] Installing locked web dependencies and building")
    _run(["uv", "sync", "--all-packages", "--frozen"], cwd=app_root)
    _run(
        ["npm", "--prefix", "apps/web", "ci", "--no-audit", "--no-fund"],
        cwd=app_root,
    )
    _run(["npm", "--prefix", "apps/web", "run", "build"], cwd=app_root)


def _load_bootstrap(path: Path) -> dict[str, str]:
    from .cli import _read_env

    try:
        return _read_env(path)
    except (OSError, ValueError) as exc:
        raise OnboardingError(
            "bootstrap file could not be read; inspect the state with doctor"
        ) from exc


def _api_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


def _error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, dict) and isinstance(detail.get("message"), str):
        return detail["message"]
    if isinstance(detail, str):
        return detail
    return f"HTTP {response.status_code}"


def _request(
    client: httpx.Client,
    method: str,
    path: str,
    *,
    token: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        response = client.request(
            method,
            path,
            headers=_api_headers(token) if token else {},
            json=payload,
        )
    except httpx.HTTPError as exc:
        raise OnboardingError("could not reach the local API") from exc
    if response.is_error:
        raise OnboardingError(_error_message(response))
    if response.status_code == 204:
        return {}
    try:
        result = response.json()
    except ValueError as exc:
        raise OnboardingError("local API returned an unexpected response") from exc
    if not isinstance(result, dict):
        raise OnboardingError("local API returned an unexpected response")
    return result


def _strict_sessions(bootstrap: dict[str, str]) -> bool:
    return bootstrap.get("TRADING_MAX_REQUIRE_DEVICE_SESSIONS", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


@contextmanager
def setup_session(client: httpx.Client, bootstrap: dict[str, str]) -> Iterator[str]:
    if not _strict_sessions(bootstrap):
        yield bootstrap["TRADING_MAX_API_TOKEN"]
        return
    issued = _request(
        client,
        "POST",
        "/v1/device-sessions",
        token="",
        payload={"client": "web", "label": "Local setup"},
    )
    try:
        yield issued["token"]
    finally:
        _request(client, "DELETE", f"/v1/device-sessions/{issued['id']}", token=issued["token"])


def _wait_for_api(client: httpx.Client, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise OnboardingError("the temporary local API exited during startup")
        try:
            response = client.get("/health")
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise OnboardingError("the temporary local API did not become healthy within 30 seconds")


@contextmanager
def temporary_api(
    *,
    app_root: Path,
    state_root: Path,
    bootstrap: dict[str, str],
) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=API_URL, timeout=2) as existing:
        try:
            strict = _strict_sessions(bootstrap)
            token = bootstrap["TRADING_MAX_API_TOKEN"]
            response = existing.get(
                "/v1/snapshots/latest" if strict else "/v1/settings/integrations",
                headers={**_api_headers(make_probe(token)), "X-Trading-Max-Session": "web"}
                if strict
                else _api_headers(token),
            )
        except httpx.HTTPError:
            response = None
        if response is not None and (
            response.status_code == 200 or (strict and response.status_code == 503)
        ):
            print("  ✓ reusing the authenticated local API already running")
            yield existing
            return
        if response is not None:
            raise OnboardingError(
                "ports 8421/3413 belong to another local installation; "
                "stop it or onboard the matching state root"
            )
    log_root = state_root / "logs"
    log_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    environment = {
        **os.environ,
        **bootstrap,
        "TRADING_MAX_STATE_ROOT": str(state_root),
    }
    log_path = log_root / "onboarding-api.log"
    log_fd = os.open(
        log_path,
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        log_stat = os.fstat(log_fd)
        if not stat.S_ISREG(log_stat.st_mode):
            raise OnboardingError("onboarding log path must be a regular file")
        if stat.S_IMODE(log_stat.st_mode) != 0o600:
            os.fchmod(log_fd, 0o600)
        log_stream = os.fdopen(log_fd, "ab")
    except BaseException:
        with suppress(OSError):
            os.close(log_fd)
        raise
    with log_stream as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "trading_max_api"],
            cwd=app_root,
            env=environment,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            with httpx.Client(base_url=API_URL, timeout=25) as client:
                _wait_for_api(client, process)
                yield client
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def _confirm(prompt: str, *, default: bool = False) -> bool:
    suffix = " [Y/n] " if default else " [y/N] "
    while True:
        answer = input(prompt + suffix).strip().lower()
        if not answer:
            return default
        if answer in {"y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False
        print("Please answer y or n.")


def _choose(prompt: str, choices: list[str], *, default: int = 0) -> int:
    print(prompt)
    for index, choice in enumerate(choices, start=1):
        marker = " (default)" if index - 1 == default else ""
        print(f"  {index}. {choice}{marker}")
    while True:
        answer = input("> ").strip()
        if not answer:
            return default
        if answer.isdigit() and 1 <= int(answer) <= len(choices):
            return int(answer) - 1
        print(f"Choose a number from 1 to {len(choices)}.")


def _configure_trading212_profile(
    client: httpx.Client,
    *,
    token: str,
    profile: str,
    secret_reader: Callable[[str], str] = getpass.getpass,
) -> bool:
    label = "Invest" if profile == "invest" else "Stocks ISA"
    if not _confirm(f"Connect Trading 212 {label}?"):
        return False
    key_id = secret_reader(f"{label} API key ID (hidden): ").strip()
    secret = secret_reader(f"{label} secret key (hidden): ").strip()
    if not key_id or not secret:
        print("  – skipped: both values are required")
        return False
    candidate = {
        "apiKeyId": key_id,
        "secretKey": secret,
        "environment": "live",
    }
    print("  → testing read-only broker access")
    tested = _request(
        client,
        "POST",
        f"/v1/settings/integrations/trading212/{profile}/test",
        token=token,
        payload=candidate,
    )
    validation_token = tested.get("validationToken")
    if not isinstance(validation_token, str):
        raise OnboardingError("broker validation did not return a save receipt")
    _request(
        client,
        "PUT",
        f"/v1/settings/integrations/trading212/{profile}",
        token=token,
        payload={
            **candidate,
            "validationToken": validation_token,
            "enabled": True,
        },
    )
    print(f"  ✓ {label} tested and saved to the operating-system credential store")
    return True


def _configure_llm(
    client: httpx.Client,
    *,
    token: str,
    secret_reader: Callable[[str], str] = getpass.getpass,
) -> bool:
    selection = _choose(
        "\nChoose an analysis provider:",
        ["Keep current analysis configuration", "OpenAI", "Anthropic", "Google"],
    )
    if selection == 0:
        print("  ✓ current analysis configuration kept")
        return False
    provider = ("openai", "anthropic", "google")[selection - 1]
    providers = _request(
        client,
        "GET",
        "/v1/settings/llm/providers",
        token=token,
    )
    descriptors = providers.get("providers")
    if not isinstance(descriptors, list):
        raise OnboardingError("local API did not return the provider registry")
    descriptor = next(
        (
            item
            for item in descriptors
            if isinstance(item, dict) and item.get("provider") == provider
        ),
        None,
    )
    if not isinstance(descriptor, dict):
        raise OnboardingError(f"provider is unavailable: {provider}")
    models = descriptor.get("models")
    default_model = descriptor.get("defaultModel")
    if (
        not isinstance(models, list)
        or not models
        or not all(isinstance(item, str) for item in models)
    ):
        raise OnboardingError(f"provider model registry is invalid: {provider}")
    default_index = models.index(default_model) if default_model in models else 0
    model = models[_choose("Choose a model:", models, default=default_index)]
    api_key = secret_reader(f"{descriptor.get('label', provider)} API key (hidden): ").strip()
    if not api_key:
        print("  – skipped: an API key is required")
        return False
    candidate = {"apiKey": api_key, "model": model}
    print("  → testing model connectivity")
    tested = _request(
        client,
        "POST",
        f"/v1/settings/llm/providers/{provider}/test",
        token=token,
        payload=candidate,
    )
    validation_token = tested.get("validationToken")
    if not isinstance(validation_token, str):
        raise OnboardingError("provider validation did not return a save receipt")
    _request(
        client,
        "PUT",
        f"/v1/settings/llm/providers/{provider}",
        token=token,
        payload={
            **candidate,
            "validationToken": validation_token,
            "enabled": True,
        },
    )
    policy = providers.get("routePolicy")
    if not isinstance(policy, dict) or not isinstance(policy.get("revision"), int):
        raise OnboardingError("local API did not return the route policy revision")
    _request(
        client,
        "PUT",
        "/v1/settings/llm/route-policy",
        token=token,
        payload={
            "defaultRoute": f"{provider}/{model}",
            "overrides": policy.get("overrides") or {},
            "expectedRevision": policy["revision"],
        },
    )
    print(f"  ✓ {provider}/{model} tested, saved, and selected")
    return True


def configure_integrations(
    client: httpx.Client,
    *,
    token: str,
    interactive: bool,
) -> bool:
    print("\n[4/6] Configuring optional data providers")
    if not interactive:
        print("  – skipped in non-interactive mode; no secrets are accepted as CLI flags")
        return False
    broker_configured = False
    try:
        for profile in ("invest", "isa"):
            broker_configured |= _configure_trading212_profile(
                client,
                token=token,
                profile=profile,
            )
        _configure_llm(client, token=token)
    except (EOFError, KeyboardInterrupt) as exc:
        raise OnboardingError("interactive credential setup was cancelled") from exc
    return broker_configured


def install_macos_service(options: OnboardingOptions) -> bool:
    if sys.platform != "darwin":
        if options.service_action == "install":
            raise OnboardingError("the packaged long-running service currently supports macOS only")
        return False
    should_install = options.service_action == "install"
    if options.service_action == "ask":
        should_install = _confirm(
            "\nInstall per-user macOS services so Trading Max starts after login?",
            default=True,
        )
    if not should_install:
        return False
    print("\n[5/6] Installing the local macOS service")
    _run(
        [
            sys.executable,
            "deploy/local/install-macos-service.py",
            "install",
            "--app-root",
            str(options.app_root),
            "--state-root",
            str(options.state_root),
        ],
        cwd=options.app_root,
    )
    return True


def _has_runtime_metadata(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    return any(
        isinstance(value.get(field), str) and value[field].strip()
        for field in _WEB_RUNTIME_METADATA_FIELDS
    )


def _healthy_worker(value: object) -> bool:
    return isinstance(value, dict) and value.get("healthy") is True


def _non_empty_string(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _allowed_bootstrap_error(value: object) -> bool:
    return value is None or value == _EMPTY_STORE_BOOTSTRAP_ERROR


def _resolve_web_url(bootstrap: dict[str, str]) -> str:
    port_text = bootstrap.get("TRADING_MAX_WEB_PORT", "").strip()
    if not port_text:
        return WEB_URL
    if not (port_text.isascii() and port_text.isdigit()):
        raise OnboardingError("TRADING_MAX_WEB_PORT must be an integer between 1 and 65535")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise OnboardingError("TRADING_MAX_WEB_PORT must be an integer between 1 and 65535")
    return f"http://127.0.0.1:{port}"


def _check_component_payload(
    client: httpx.Client,
    endpoint: str,
    *,
    require_web_heartbeat: bool = False,
) -> dict[str, Any] | str:
    response = client.get(f"{API_URL}{endpoint}")
    if response.status_code != 200:
        return f"{endpoint} returned HTTP {response.status_code}"
    payload = response.json()
    if not isinstance(payload, dict):
        return f"{endpoint} returned non-object JSON"
    if not _allowed_bootstrap_error(payload.get("bootstrapError")):
        return "API bootstrap error"
    if not _healthy_worker(payload.get("worker")):
        return "worker is not healthy"
    if require_web_heartbeat and not _has_runtime_metadata(payload.get("web")):
        return "web runtime heartbeat is unavailable"
    return payload


def _classify_readiness(
    health: dict[str, Any],
    ready: dict[str, Any],
) -> ServiceReadiness | None:
    ready_status = ready.get("status")
    ready_run_id = _non_empty_string(ready.get("latestRunId"))
    health_run_id = _non_empty_string(health.get("latestRunId"))
    health_status = health.get("status")
    if (
        ready_status == "ready"
        and ready_run_id is not None
        and health_run_id == ready_run_id
        and health_status == "ok"
        and health.get("bootstrapError") is None
        and ready.get("bootstrapError") is None
    ):
        return ServiceReadiness(snapshot_ready=True, latest_run_id=ready_run_id)
    if (
        ready_status == "not_ready"
        and ready_run_id is None
        and health_run_id is None
        and health_status == "degraded"
    ):
        return ServiceReadiness(snapshot_ready=False)
    return None


def _probe_service_readiness(
    client: httpx.Client,
    web_url: str,
) -> ServiceReadiness | str:
    health = _check_component_payload(client, "/health", require_web_heartbeat=True)
    if isinstance(health, str):
        return health
    ready = _check_component_payload(client, "/ready")
    if isinstance(ready, str):
        return ready
    readiness = _classify_readiness(health, ready)
    if readiness is None:
        return "/ready and /health are not ready yet"
    web_response = client.get(f"{web_url}/")
    if web_response.status_code != 200:
        return f"web UI returned HTTP {web_response.status_code}"
    return readiness


def _wait_for_service(
    *,
    web_url: str = WEB_URL,
    timeout_seconds: float = 30.0,
    poll_interval: float = 0.5,
) -> ServiceReadiness:
    deadline = time.monotonic() + timeout_seconds
    last_reason = "no response"
    with httpx.Client(timeout=2, follow_redirects=False) as client:
        while time.monotonic() < deadline:
            try:
                result = _probe_service_readiness(client, web_url)
            except ValueError:
                last_reason = "local service returned invalid JSON"
            except httpx.HTTPError:
                last_reason = "local service request failed"
            else:
                if isinstance(result, ServiceReadiness):
                    return result
                last_reason = result
            time.sleep(poll_interval)
    raise OnboardingError(
        f"installed local service did not become ready within {timeout_seconds:.0f} seconds: "
        f"{last_reason}"
    )


def onboard(options: OnboardingOptions, *, initialize: Callable[[Path], int]) -> int:
    app_root = options.app_root.expanduser().resolve()
    state_root = options.state_root.expanduser().resolve()
    preflight(app_root)
    print("\n[2/6] Initializing external state")
    if initialize(state_root) != 0:
        raise OnboardingError("state initialization failed")
    bootstrap = _load_bootstrap(state_root / "secrets" / "trading_max.env")
    token = bootstrap.get("TRADING_MAX_API_TOKEN")
    if not token or not token.strip():
        raise OnboardingError("bootstrap is missing the internal API token")
    if bootstrap.get("PORTFOLIO_BACKEND_TOKEN") != token:
        raise OnboardingError(
            "bootstrap API/proxy tokens are missing or do not match; inspect the state with doctor"
        )
    web_url = _resolve_web_url(bootstrap)
    if options.build_web:
        build_web(app_root)
    else:
        print("\n[3/6] Web build skipped by request")
        if not (app_root / "apps" / "web" / ".next" / "BUILD_ID").is_file():
            raise OnboardingError("web build is missing; rerun without --skip-build")
    with (
        temporary_api(
            app_root=app_root,
            state_root=state_root,
            bootstrap=bootstrap,
        ) as client,
        setup_session(client, bootstrap) as session_token,
    ):
        broker_configured = configure_integrations(
            client,
            token=session_token,
            interactive=options.interactive,
        )
    service_installed = install_macos_service(options)
    print("\n[6/6] Verifying the installation")
    readiness: ServiceReadiness | None = None
    if service_installed:
        readiness = _wait_for_service(web_url=web_url)
        print(f"  ✓ API healthy at {API_URL}")
        print("  ✓ worker healthy")
        print(f"  ✓ web responding at {web_url}")
        if broker_configured:
            with (
                httpx.Client(base_url=API_URL, timeout=10) as client,
                setup_session(client, bootstrap) as refresh_token,
            ):
                _request(
                    client,
                    "POST",
                    "/v1/jobs/refresh",
                    token=refresh_token,
                    payload={"scope": "all"},
                )
            print("  ✓ first portfolio refresh queued")
        if readiness.snapshot_ready:
            print(f"  ✓ snapshot ready ({readiness.latest_run_id})")
            print(f"  ✓ Trading Max available at {web_url}")
            next_url = web_url
            if broker_configured:
                print(f"  → confirm updated broker totals at {web_url}/settings?tab=accounts")
        else:
            next_url = f"{web_url}/settings?tab=accounts"
            if broker_configured:
                print(
                    f"  → wait for the first sync to finish and confirm broker totals at {next_url}"
                )
            else:
                print(
                    "  → no snapshot yet; connect accounts, start the first sync, and confirm "
                    f"broker totals at {next_url}"
                )
        if options.open_browser:
            webbrowser.open(next_url)
    else:
        print("  ✓ configuration verified")
        print(
            "  → start Trading Max with: "
            f"TRADING_MAX_STATE_ROOT={shlex.quote(str(state_root))} deploy/local/start.sh"
        )
        print(f"  → then open: {web_url}")
        print(f"  → configure your own API credentials at: {web_url}/settings")
    if readiness is not None and not readiness.snapshot_ready:
        print(
            "\nServices are running; complete the first sync and confirm broker totals in "
            "Settings → Accounts & data. Provider secrets were not written to the checkout or "
            "bootstrap file."
        )
    else:
        print(
            "\nOnboarding complete. Provider secrets were not written to the checkout or "
            "bootstrap file."
        )
    return 0


__all__ = [
    "OnboardingError",
    "OnboardingOptions",
    "configure_integrations",
    "onboard",
    "preflight",
    "repository_root",
]
