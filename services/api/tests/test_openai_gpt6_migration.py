"""Comprehensive tests for dropping GPT-5.6 in favour of GPT-6 / GPT-6.2."""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from trading_max.llm import model as llm_model_module
from trading_max.llm_defaults import (
    DEFAULT_OPENAI_MODEL,
    DEFAULT_OPENAI_ROUTE,
    LEGACY_GPT_5_6_MODELS,
    OPENAI_COMPLEX_MODEL,
    OPENAI_MODELS,
    normalize_reasoning_for_model,
)

from services.api.trading_max_api.agent.runtime import build_assistant_agent, run_settings
from services.api.trading_max_api.app import BoundModel, create_app
from services.api.trading_max_api.assistant_settings import ASSISTANT_CONSENT_REVISION
from services.api.trading_max_api.config import Settings
from services.api.trading_max_api.credentials import InMemoryCredentialStore, secret_fingerprint
from services.api.trading_max_api.llm_routing import (
    DEFAULT_ROUTE,
    PROVIDER_REGISTRY,
    provider_spec,
    validate_model,
)
from services.api.trading_max_api.models import (
    AssistantPreferencesUpdate,
    LLMRoutePolicyUpdate,
    OAuthLoginRequest,
)
from services.api.trading_max_api.provider_runtime import resolve_assistant_connection
from services.api.trading_max_api.settings import SettingsRepository

_REPO_ROOT = Path(__file__).resolve().parents[3]
_AUTH = {"Authorization": "Bearer synthetic-secret"}


def _seed_legacy_5_6_state(
    repository: SettingsRepository,
    *,
    provider: str,
    integration_model: str,
    credential_secret: str,
    quick_route: str,
    complex_route: str | None,
    reasoning: str,
    route_policy_default: str,
    route_policy_overrides: dict[str, str],
) -> None:
    destination = provider_spec(provider).base_url
    integration_id = repository.credential_reference(provider)
    with repository.database.transaction() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO integration_settings (
                   integration_id, provider, profile, enabled, model, base_url,
                   credential_ref, credential_fingerprint, assistant_models_json,
                   last_test_at, last_test_status, last_error_code, revision, updated_at
               ) VALUES (?, ?, NULL, 1, ?, ?, ?, ?, '[]', '2026-11-01T00:00:00Z',
                         'succeeded', NULL, 1, '2026-11-01T00:00:00Z')""",
            (
                integration_id,
                provider,
                integration_model,
                destination,
                integration_id,
                secret_fingerprint(credential_secret),
            ),
        )
        conn.execute(
            """UPDATE assistant_preferences
               SET enabled = 1,
                   route = ?,
                   complex_route = ?,
                   reasoning = ?,
                   background_briefs_enabled = 1,
                   accepted_consent_revision = ?,
                   accepted_at = '2026-11-01T00:00:00Z',
                   accepted_destination = ?,
                   revision = 2,
                   updated_at = '2026-11-01T00:00:00Z'
               WHERE preference_id = 'local'""",
            (
                quick_route,
                complex_route,
                reasoning,
                ASSISTANT_CONSENT_REVISION,
                destination,
            ),
        )
        conn.execute(
            """UPDATE llm_route_policy
               SET default_route = ?, overrides_json = ?, revision = 3, updated_at = '2026-11-01T00:00:00Z'
               WHERE policy_id = 'active'""",
            (route_policy_default, json.dumps(route_policy_overrides, sort_keys=True)),
        )


def test_registry_offers_gpt6_and_retires_5_6_to_legacy_only() -> None:
    assert DEFAULT_ROUTE == "openai/gpt-6-luna" == DEFAULT_OPENAI_ROUTE
    for provider in ("openai", "openai-codex"):
        spec = PROVIDER_REGISTRY[provider]
        assert spec.models == OPENAI_MODELS == ("gpt-6-luna", "gpt-6.2-sol", "gpt-6.2-astra")
        assert spec.default_model == DEFAULT_OPENAI_MODEL == "gpt-6-luna"
        assert spec.complex_model == OPENAI_COMPLEX_MODEL == "gpt-6.2-sol"
        for retired in LEGACY_GPT_5_6_MODELS:
            assert retired not in spec.models
            assert retired in spec.legacy_models
            assert validate_model(spec, retired) == retired


def test_single_source_of_truth_prevents_default_model_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRADING_MAX_LLM_MODEL", raising=False)
    monkeypatch.delenv("TRADING_MAX_LLM_PROVIDER", raising=False)

    monkeypatch.setenv("TRADING_MAX_DATA_ROOT", str(tmp_path))
    assert Settings(data_root=tmp_path).llm_model == DEFAULT_OPENAI_MODEL
    assert Settings.from_env().llm_model == DEFAULT_OPENAI_MODEL
    assert LLMRoutePolicyUpdate().default_route == DEFAULT_ROUTE
    assert OAuthLoginRequest().model == DEFAULT_OPENAI_MODEL

    cli_source = (_REPO_ROOT / "backend" / "src" / "trading_max" / "cli.py").read_text()
    assert "TRADING_MAX_LLM_MODEL" in cli_source
    assert "DEFAULT_OPENAI_MODEL" in cli_source

    deploy_source = (_REPO_ROOT / "deploy" / "macos" / "configure-host.py").read_text()
    assert "DEFAULT_OPENAI_MODEL" in deploy_source

    env_example = (_REPO_ROOT / ".env.example").read_text()
    assert f"TRADING_MAX_LLM_MODEL={DEFAULT_OPENAI_MODEL}\n" in env_example

    agent_doc = (_REPO_ROOT / "docs" / "architecture" / "agent-runtime.md").read_text()
    assert f"--provider openai --model {DEFAULT_OPENAI_MODEL}" in agent_doc
    assert "gpt-5.6" not in agent_doc

    openapi = json.loads((_REPO_ROOT / "contracts" / "openapi.json").read_text())
    schemas = openapi["components"]["schemas"]
    assert schemas["LLMRoutePolicyUpdate"]["properties"]["defaultRoute"]["default"] == DEFAULT_ROUTE
    assert schemas["OAuthLoginRequest"]["properties"]["model"]["default"] == DEFAULT_OPENAI_MODEL
    assert "gpt-5.6" not in (_REPO_ROOT / "contracts" / "openapi.json").read_text()

    web_schema = (_REPO_ROOT / "apps" / "web" / "lib" / "api-schema.ts").read_text()
    assert f"@default {DEFAULT_ROUTE}" in web_schema
    assert f"@default {DEFAULT_OPENAI_MODEL}" in web_schema
    assert "gpt-5.6" not in web_schema

    # Ensure no source file other than the legacy table/constant definition hardcodes gpt-5.6 defaults.
    allowed = {
        _REPO_ROOT / "backend" / "src" / "trading_max" / "llm_defaults.py",
    }
    for root in (
        _REPO_ROOT / "backend" / "src",
        _REPO_ROOT / "services" / "api" / "trading_max_api",
        _REPO_ROOT / "deploy",
        _REPO_ROOT / "tools",
    ):
        for path in root.rglob("*.py"):
            if path in allowed:
                continue
            assert not re.search(r"gpt-5\.6", path.read_text()), f"Unexpected gpt-5.6 in {path}"


@pytest.mark.parametrize(
    ("provider", "saved_quick", "expected_quick", "saved_complex", "expected_complex"),
    [
        ("openai", "gpt-5.6-luna", "gpt-6-luna", "gpt-5.6-sol", "gpt-6.2-sol"),
        ("openai", "gpt-5.6-terra", "gpt-6.2-sol", "gpt-5.6-terra", "gpt-6.2-sol"),
        ("openai-codex", "gpt-5.6-luna", "gpt-6-luna", None, None),
        ("openai-codex", "gpt-5.6-sol", "gpt-6.2-sol", "gpt-5.6-terra", "gpt-6.2-sol"),
    ],
)
def test_read_time_normalisation_preserves_sqlite_until_settings_save(
    tmp_path: Path,
    provider: str,
    saved_quick: str,
    expected_quick: str,
    saved_complex: str | None,
    expected_complex: str | None,
) -> None:
    cred_ref = f"{provider}:default"
    cred_secret = (
        json.dumps(
            {
                "access": "synthetic-access",
                "refresh": "synthetic-refresh",
                "accountId": "synthetic-account",
                "expires": 9_999_999_999_999,
            }
        )
        if provider == "openai-codex"
        else "synthetic-secret"
    )
    credentials = InMemoryCredentialStore({cred_ref: cred_secret})
    app = create_app(
        Settings(data_root=tmp_path, api_token="synthetic-secret"),
        credential_store=credentials,
    )
    repo: SettingsRepository = app.state.settings_repository
    raw_quick_route = f"{provider}/{saved_quick}"
    raw_complex_route = f"{provider}/{saved_complex}" if saved_complex else None
    raw_policy_default = f"{provider}/gpt-5.6-luna"
    raw_policy_overrides = {
        "taxonomy": f"{provider}/gpt-5.6-terra",
        "ticker": f"{provider}/gpt-5.6-sol",
    }
    _seed_legacy_5_6_state(
        repo,
        provider=provider,
        integration_model=saved_quick,
        credential_secret=cred_secret,
        quick_route=raw_quick_route,
        complex_route=raw_complex_route,
        reasoning="minimal",
        route_policy_default=raw_policy_default,
        route_policy_overrides=raw_policy_overrides,
    )

    with TestClient(app) as client:
        assistant_resp = client.get("/v1/settings/assistant", headers=_AUTH)
        assert assistant_resp.status_code == 200
        assistant_payload = assistant_resp.json()
        assert assistant_payload["route"] == f"{provider}/{expected_quick}"
        assert assistant_payload["complexRoute"] == (
            f"{provider}/{expected_complex}" if expected_complex else None
        )
        assert assistant_payload["reasoning"] == "low"
        assert "gpt-5.6" not in assistant_resp.text

        integrations_resp = client.get("/v1/settings/integrations", headers=_AUTH)
        assert integrations_resp.status_code == 200
        integrations_payload = integrations_resp.json()
        integration_row = next(
            item for item in integrations_payload["integrations"] if item["provider"] == provider
        )
        assert integration_row["model"] == expected_quick
        assert integrations_payload["llmRoutePolicy"]["defaultRoute"] == f"{provider}/gpt-6-luna"
        assert integrations_payload["llmRoutePolicy"]["overrides"] == {
            "taxonomy": f"{provider}/gpt-6.2-sol",
            "ticker": f"{provider}/gpt-6.2-sol",
        }
        assert "gpt-5.6" not in integrations_resp.text

        status_resp = client.get("/v1/assistant/status")
        assert status_resp.status_code == 200
        assert status_resp.json() == {
            "ready": True,
            "quickReady": True,
            "code": None,
            "provider": provider,
            "model": expected_quick,
            "quickModel": expected_quick,
            "complexModel": expected_complex or "gpt-6.2-sol",
        }

        oauth_rejected = client.post(
            "/v1/settings/llm/oauth/openai/start",
            headers=_AUTH,
            json={"model": "gpt-5.6-luna", "useAsDefault": False},
        )
        assert oauth_rejected.status_code == 422
        assert oauth_rejected.json()["detail"]["code"] == "model_not_allowed"

        # Verify SQLite rows are STILL untouched before the owner explicitly saves Settings.
        with repo.database.read() as conn:
            pref_row = conn.execute(
                "SELECT route, complex_route, reasoning FROM assistant_preferences WHERE preference_id = 'local'"
            ).fetchone()
            integ_row = conn.execute(
                "SELECT model FROM integration_settings WHERE provider = ?", (provider,)
            ).fetchone()
            policy_row = conn.execute(
                "SELECT default_route, overrides_json FROM llm_route_policy WHERE policy_id = 'active'"
            ).fetchone()
        assert pref_row["route"] == raw_quick_route
        assert pref_row["complex_route"] == raw_complex_route
        assert pref_row["reasoning"] == "minimal"
        assert integ_row["model"] == saved_quick
        assert policy_row["default_route"] == raw_policy_default
        assert json.loads(policy_row["overrides_json"]) == raw_policy_overrides

        # Saving Settings writes the normalised 6.x values and low reasoning cleanly to SQLite.
        saved = client.put(
            "/v1/settings/assistant",
            headers=_AUTH,
            json={
                "route": assistant_payload["route"],
                "complexRoute": assistant_payload["complexRoute"],
                "reasoning": assistant_payload["reasoning"],
                "expectedRevision": assistant_payload["revision"],
            },
        )
        assert saved.status_code == 200
        policy_saved = client.put(
            "/v1/settings/llm/route-policy",
            headers=_AUTH,
            json={
                "defaultRoute": integrations_payload["llmRoutePolicy"]["defaultRoute"],
                "overrides": integrations_payload["llmRoutePolicy"]["overrides"],
                "expectedRevision": integrations_payload["llmRoutePolicy"]["revision"],
            },
        )
        assert policy_saved.status_code == 200

        with repo.database.read() as conn:
            pref_row_after = conn.execute(
                "SELECT route, complex_route, reasoning FROM assistant_preferences WHERE preference_id = 'local'"
            ).fetchone()
            policy_row_after = conn.execute(
                "SELECT default_route, overrides_json FROM llm_route_policy WHERE policy_id = 'active'"
            ).fetchone()
        assert pref_row_after["route"] == f"{provider}/{expected_quick}"
        assert pref_row_after["complex_route"] == (
            f"{provider}/{expected_complex}" if expected_complex else None
        )
        assert pref_row_after["reasoning"] == "low"
        assert policy_row_after["default_route"] == f"{provider}/gpt-6-luna"
        assert json.loads(policy_row_after["overrides_json"]) == {
            "taxonomy": f"{provider}/gpt-6.2-sol",
            "ticker": f"{provider}/gpt-6.2-sol",
        }


def test_non_openai_openrouter_local_non_5_6_and_synthesis_independence(tmp_path: Path) -> None:
    repo = SettingsRepository(tmp_path)
    try:
        # 1. OpenRouter and local/non-5.6 models keep exact selections and stay unmigrated.
        repo.save_integration(
            provider="openrouter",
            profile=None,
            enabled=True,
            model="openai/gpt-5.6-sol",
            base_url=provider_spec("openrouter").base_url,
            credential_fingerprint="fp_or",
            test_status="succeeded",
        )
        repo.save_integration(
            provider="ollama",
            profile=None,
            enabled=True,
            model="gpt-5.6-luna",
            base_url=provider_spec("ollama").base_url,
            credential_fingerprint=None,
            test_status="succeeded",
        )
        repo.save_integration(
            provider="openai",
            profile=None,
            enabled=True,
            model="gpt-5.4",
            base_url=provider_spec("openai").base_url,
            credential_fingerprint="fp_oai",
            test_status="succeeded",
        )

        # Keep assistant on OpenRouter/OpenAI 5.4 while synthesis route policy uses openai/gpt-5.4.
        _seed_legacy_5_6_state(
            repo,
            provider="openrouter",
            integration_model="openai/gpt-5.6-sol",
            credential_secret="synthetic-secret",
            quick_route="openrouter/openai/gpt-5.6-luna",
            complex_route="openrouter/openai/gpt-5.6-sol",
            reasoning="minimal",
            route_policy_default="openai/gpt-5.4",
            route_policy_overrides={"taxonomy": "openrouter/openai/gpt-5.6-sol"},
        )

        assert repo.get_integration("openrouter").model == "openai/gpt-5.6-sol"
        assert repo.get_integration("ollama").model == "gpt-5.6-luna"
        assert repo.get_integration("openai").model == "gpt-5.4"

        prefs = repo.get_assistant_preferences()
        assert prefs.route == "openrouter/openai/gpt-5.6-luna"
        assert prefs.complex_route == "openrouter/openai/gpt-5.6-sol"
        assert prefs.reasoning == "minimal"

        policy = repo.get_route_policy()
        assert policy.default_route == "openai/gpt-5.4"
        assert policy.overrides == {"taxonomy": "openrouter/openai/gpt-5.6-sol"}

        # Saving non-5.6/OpenRouter assistant settings leaves synthesis route policy untouched.
        repo.save_integration(
            provider="anthropic",
            profile=None,
            enabled=True,
            model="claude-haiku-4-5-20251001",
            base_url=provider_spec("anthropic").base_url,
            credential_fingerprint=secret_fingerprint("synthetic-secret"),
            test_status="succeeded",
        )
        repo.save_assistant_preferences(
            AssistantPreferencesUpdate(
                route="anthropic/claude-haiku-4-5-20251001",
                complex_route="anthropic/claude-sonnet-5",
                reasoning="minimal",
                accepted_consent_revision=ASSISTANT_CONSENT_REVISION,
                expected_consent_destination=provider_spec("anthropic").base_url,
            )
        )
        assert repo.get_assistant_preferences().route == "anthropic/claude-haiku-4-5-20251001"
        assert repo.get_assistant_preferences().reasoning == "minimal"
        assert repo.get_route_policy().default_route == "openai/gpt-5.4"
        assert repo.get_route_policy().overrides == {"taxonomy": "openrouter/openai/gpt-5.6-sol"}
    finally:
        repo.close()


@pytest.mark.parametrize("effort", ["none", "minimal"])
def test_reasoning_effort_none_and_minimal_map_to_low_on_62_models(
    tmp_path: Path, effort: str
) -> None:
    repo = SettingsRepository(tmp_path)
    credentials = InMemoryCredentialStore({"openai:default": "synthetic-secret"})
    try:
        repo.save_integration(
            provider="openai",
            profile=None,
            enabled=True,
            model="gpt-6.2-astra",
            base_url=provider_spec("openai").base_url,
            credential_fingerprint=secret_fingerprint("synthetic-secret"),
            test_status="succeeded",
        )
        repo.save_assistant_preferences(
            AssistantPreferencesUpdate(
                enabled=True,
                route="openai/gpt-6-luna",
                complex_route="openai/gpt-6.2-astra",
                reasoning="minimal" if effort == "minimal" else "medium",
                accepted_consent_revision=ASSISTANT_CONSENT_REVISION,
                expected_consent_destination=provider_spec("openai").base_url,
            )
        )
        if effort == "none":
            with repo.database.transaction() as conn:
                conn.execute(
                    """UPDATE assistant_preferences
                       SET reasoning = 'minimal'
                       WHERE preference_id = 'local'"""
                )
            assert normalize_reasoning_for_model("openai/gpt-6.2-astra", "none") == "low"
            assert (
                normalize_reasoning_for_model("gpt-6.2-astra", "none", provider="openai") == "low"
            )
        conn = resolve_assistant_connection(
            Settings(data_root=tmp_path), repo, credentials, tier="complex"
        )
        assert conn.model == "gpt-6.2-astra"
        assert conn.reasoning == "low"
        settings = run_settings(conn.reasoning)
        assert settings["thinking"] == "low"

        # Synthetic row with reasoning="none" also normalises cleanly on read.
        synthetic = repo._assistant_preferences(
            {
                "enabled": 1,
                "route": "openai/gpt-6-luna",
                "complex_route": "openai/gpt-6.2-sol",
                "reasoning": "none",
                "background_briefs_enabled": 0,
                "share_valuation_assumptions": 0,
                "accepted_consent_revision": ASSISTANT_CONSENT_REVISION,
                "accepted_at": "2026-11-01T00:00:00Z",
                "accepted_destination": provider_spec("openai").base_url,
                "revision": 1,
                "updated_at": "2026-11-01T00:00:00Z",
            }
        )
        assert synthetic.reasoning == "low"
    finally:
        repo.close()


def _sse(events: list[dict[str, Any]]) -> bytes:
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


def _sse_tool_call(model: str, name: str, args: dict[str, Any]) -> bytes:
    encoded = json.dumps(args)
    return _sse(
        [
            {
                "type": "response.created",
                "response": {
                    "id": "resp_1",
                    "object": "response",
                    "created_at": 1,
                    "status": "in_progress",
                    "model": model,
                    "output": [],
                    "incomplete_details": None,
                },
                "sequence_number": 0,
            },
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "fc_1",
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": name,
                    "arguments": "",
                    "status": "in_progress",
                },
                "sequence_number": 1,
            },
            {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_1",
                "output_index": 0,
                "delta": encoded,
                "sequence_number": 2,
            },
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "fc_1",
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": name,
                    "arguments": encoded,
                    "status": "completed",
                },
                "sequence_number": 3,
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_1",
                    "object": "response",
                    "created_at": 1,
                    "status": "completed",
                    "model": model,
                    "output": [
                        {
                            "id": "fc_1",
                            "type": "function_call",
                            "call_id": "call_1",
                            "name": name,
                            "arguments": encoded,
                            "status": "completed",
                        }
                    ],
                    "incomplete_details": None,
                    "usage": {
                        "input_tokens": 10,
                        "input_tokens_details": {"cached_tokens": 0},
                        "output_tokens": 5,
                        "output_tokens_details": {"reasoning_tokens": 0},
                        "total_tokens": 15,
                    },
                },
                "sequence_number": 4,
            },
        ]
    )


def _sse_text(model: str, text: str) -> bytes:
    return _sse(
        [
            {
                "type": "response.created",
                "response": {
                    "id": "resp_2",
                    "object": "response",
                    "created_at": 2,
                    "status": "in_progress",
                    "model": model,
                    "output": [],
                    "incomplete_details": None,
                },
                "sequence_number": 0,
            },
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "status": "in_progress",
                    "content": [],
                },
                "sequence_number": 1,
            },
            {
                "type": "response.content_part.added",
                "item_id": "msg_1",
                "output_index": 0,
                "content_index": 0,
                "part": {"type": "output_text", "text": "", "annotations": []},
                "sequence_number": 2,
            },
            {
                "type": "response.output_text.delta",
                "item_id": "msg_1",
                "output_index": 0,
                "content_index": 0,
                "delta": text,
                "sequence_number": 3,
            },
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": text, "annotations": []}],
                },
                "sequence_number": 4,
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_2",
                    "object": "response",
                    "created_at": 2,
                    "status": "completed",
                    "model": model,
                    "output": [
                        {
                            "id": "msg_1",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": text, "annotations": []}],
                        }
                    ],
                    "incomplete_details": None,
                    "usage": {
                        "input_tokens": 12,
                        "input_tokens_details": {"cached_tokens": 0},
                        "output_tokens": 4,
                        "output_tokens_details": {"reasoning_tokens": 0},
                        "total_tokens": 16,
                    },
                },
                "sequence_number": 5,
            },
        ]
    )


def test_assistant_agent_runtime_with_function_model_and_mock_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_requests: list[dict[str, Any]] = []
    os.environ.pop("OPENAI_API_KEY", None)

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode())
        captured_requests.append(body)
        model = body["model"]
        payload = (
            _sse_tool_call(model, "portfolio_overview", {"symbol": "AAPL"})
            if len(captured_requests) == 1
            else _sse_text(model, "Reviewed.")
        )
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=payload)

    from pydantic_ai import Agent as RawAgent
    from pydantic_ai.messages import ModelRequest, ToolReturnPart
    from pydantic_ai.providers.openai_codex import OpenAICodexCredentials
    from trading_max.llm import REMOTE_BASE_URLS, ModelConnection, build_model

    class _CodexCreds:
        async def load(self) -> OpenAICodexCredentials:
            return OpenAICodexCredentials(
                access_token="synthetic-access",
                refresh_token="synthetic-refresh",
                account_id="synthetic-account",
            )

        async def save(self, _creds: OpenAICodexCredentials) -> None:
            pytest.fail("must not refresh synthetic codex credentials")

    monkeypatch.setattr(llm_model_module, "_base_transport", lambda: httpx2.MockTransport(handler))

    async def exercise() -> None:
        _assistant_agent = build_assistant_agent([])
        assert _assistant_agent is not None

        for provider in ("openai", "openai-codex"):
            for model_name in OPENAI_MODELS:
                for raw_effort in ("none", "minimal"):
                    captured_requests.clear()
                    raw_agent = RawAgent(output_type=str, instructions="Synthetic check")

                    @raw_agent.tool_plain(strict=True)
                    def portfolio_overview(symbol: str) -> str:
                        return json.dumps({"symbol": symbol, "total_gbp": 1000})

                    codex = provider == "openai-codex"
                    conn = ModelConnection(
                        provider=provider,
                        model=model_name,
                        base_url=REMOTE_BASE_URLS[provider],
                        api_key=None if codex else "synthetic-secret",
                        codex_credentials=_CodexCreds() if codex else None,
                    )
                    bound = BoundModel(
                        build_model(conn, max_retries=0),
                        run_settings(
                            normalize_reasoning_for_model(model_name, raw_effort, provider=provider)
                        ),
                    )
                    async with (
                        bound.model,
                        raw_agent.run_stream(
                            "Summarise AAPL",
                            model=bound.model,
                            model_settings=bound.settings,
                        ) as res,
                    ):
                        assert await res.get_output() == "Reviewed."
                    assert len(captured_requests) == 2
                    assert captured_requests[0]["tools"][0]["strict"] is True
                    expected_effort = (
                        "low"
                        if (model_name.startswith("gpt-6.2") or raw_effort == "minimal")
                        else "none"
                    )
                    assert captured_requests[0]["reasoning"]["effort"] == expected_effort
                    assert captured_requests[1]["reasoning"]["effort"] == expected_effort
                    assert any(
                        item.get("type") == "function_call_output"
                        for item in captured_requests[1]["input"]
                    )

    asyncio.run(exercise())

    async def scripted_stream(messages, _info: AgentInfo):
        has_tool_return = any(
            isinstance(part, ToolReturnPart)
            for msg in messages
            if isinstance(msg, ModelRequest)
            for part in msg.parts
        )
        if not has_tool_return:
            yield {0: DeltaToolCall(name="noop", json_args="{}")}
            return
        yield "FunctionModel OK"

    fn_agent = RawAgent(output_type=str)

    @fn_agent.tool_plain(strict=True)
    def noop() -> str:
        return "ok"

    async def run_fn() -> str:
        async with fn_agent.run_stream(
            "hi", model=FunctionModel(stream_function=scripted_stream)
        ) as r:
            return await r.get_output()

    assert asyncio.run(run_fn()) == "FunctionModel OK"


@pytest.mark.parametrize("retired_model", LEGACY_GPT_5_6_MODELS)
def test_settings_rejects_retired_56_before_testing_and_rejects_56_receipt_for_62(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    retired_model: str,
) -> None:
    from services.api.trading_max_api.models import (
        AssistantIntegrationCandidate,
        LLMIntegrationCandidate,
    )
    from services.api.trading_max_api.routes.settings import (
        _assistant_candidate_digest,
        _candidate_digest,
        _validation_token,
    )

    wire_models: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode())
        wire_models.append(body["model"])
        return httpx2.Response(
            200,
            content=_sse_text(body["model"], "OK"),
            headers={"content-type": "text/event-stream"},
        )

    monkeypatch.setattr(llm_model_module, "_base_transport", lambda: httpx2.MockTransport(handler))
    credentials = InMemoryCredentialStore()
    app = create_app(
        Settings(data_root=tmp_path, api_token="synthetic-secret"),
        credential_store=credentials,
    )

    with TestClient(app) as client:
        tested_56 = client.post(
            "/v1/settings/llm/providers/openai/test",
            headers=_AUTH,
            json={"apiKey": "synthetic-secret", "model": retired_model},
        )
        assert tested_56.status_code == 422
        assert tested_56.json()["detail"]["code"] == "model_not_allowed"
        assert (
            tested_56.json()["detail"]["message"]
            == "GPT-5.6 is retired. Refresh Settings and select a current model."
        )
        assert wire_models == []

        # Forging / replaying an old 5.6 receipt must never verify a 6.2 save.
        fake_request = type("_Req", (), {"app": type("_App", (), {"state": app.state})()})()
        old_56_receipt = _validation_token(
            fake_request,
            integration_id="openai:default",
            digest=_candidate_digest(
                LLMIntegrationCandidate(api_key="synthetic-secret", model=retired_model)
            ),
        )
        saved_with_old_receipt = client.put(
            "/v1/settings/llm/providers/openai",
            headers=_AUTH,
            json={
                "apiKey": "synthetic-secret",
                "model": "gpt-6.2-sol",
                "enabled": True,
                "validationToken": old_56_receipt,
            },
        )
        assert saved_with_old_receipt.status_code == 409
        assert saved_with_old_receipt.json()["detail"]["code"] == "validation_required"

        saved_56 = client.put(
            "/v1/settings/llm/providers/openai",
            headers=_AUTH,
            json={
                "apiKey": "synthetic-secret",
                "model": retired_model,
                "enabled": True,
                "validationToken": old_56_receipt,
            },
        )
        assert saved_56.status_code == 422
        assert saved_56.json()["detail"]["code"] == "model_not_allowed"

        # Assistant test/save endpoints must also refuse retired 5.6 candidates and old 5.6 receipts.
        assistant_tested_56 = client.post(
            "/v1/settings/llm/providers/openai/assistant/test",
            headers=_AUTH,
            json={"apiKey": "synthetic-secret", "model": retired_model},
        )
        assert assistant_tested_56.status_code == 422
        assert assistant_tested_56.json()["detail"]["code"] == "model_not_allowed"
        codex_assistant_tested_56 = client.post(
            "/v1/settings/llm/providers/openai-codex/assistant/test",
            headers=_AUTH,
            json={"model": retired_model},
        )
        assert codex_assistant_tested_56.status_code == 422
        assert codex_assistant_tested_56.json()["detail"]["code"] == "model_not_allowed"
        old_assistant_56_receipt = _validation_token(
            fake_request,
            integration_id="openai:default",
            digest=_assistant_candidate_digest(
                fake_request,
                AssistantIntegrationCandidate(
                    api_key="synthetic-secret",
                    model=retired_model,
                    base_url=provider_spec("openai").base_url,
                ),
            ),
        )
        saved_assistant_with_old_receipt = client.put(
            "/v1/settings/llm/providers/openai/assistant",
            headers=_AUTH,
            json={
                "apiKey": "synthetic-secret",
                "model": "gpt-6.2-sol",
                "enabled": True,
                "validationToken": old_assistant_56_receipt,
            },
        )
        assert saved_assistant_with_old_receipt.status_code == 409
        assert saved_assistant_with_old_receipt.json()["detail"]["code"] == "validation_required"
        assert wire_models == []

        # Non-5.6 legacy OpenAI model (gpt-5.4) and non-OpenAI 5.6 models continue normally.
        tested_54 = client.post(
            "/v1/settings/llm/providers/openai/test",
            headers=_AUTH,
            json={"apiKey": "synthetic-secret", "model": "gpt-5.4"},
        )
        assert tested_54.status_code == 200
        assert wire_models == ["gpt-5.4"]
        assert tested_54.json()["model"] == "gpt-5.4"

        # Valid 6.2 receipt works for 6.2 only, not for another model.
        tested_62 = client.post(
            "/v1/settings/llm/providers/openai/test",
            headers=_AUTH,
            json={"apiKey": "synthetic-secret", "model": "gpt-6.2-sol"},
        )
        assert tested_62.status_code == 200
        assert wire_models == ["gpt-5.4", "gpt-6.2-sol"]
        receipt_62 = tested_62.json()["validationToken"]
        assert (
            client.put(
                "/v1/settings/llm/providers/openai",
                headers=_AUTH,
                json={
                    "apiKey": "synthetic-secret",
                    "model": "gpt-6.2-astra",
                    "enabled": True,
                    "validationToken": receipt_62,
                },
            ).status_code
            == 409
        )
        saved_62 = client.put(
            "/v1/settings/llm/providers/openai",
            headers=_AUTH,
            json={
                "apiKey": "synthetic-secret",
                "model": "gpt-6.2-sol",
                "enabled": True,
                "useAsDefault": True,
                "validationToken": receipt_62,
            },
        )
        assert saved_62.status_code == 200
        assert saved_62.json()["model"] == "gpt-6.2-sol"
        assert (
            app.state.settings_repository.get_route_policy().default_route == "openai/gpt-6.2-sol"
        )


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        ("openrouter", "openai/gpt-6.2-sol"),
        ("ollama", "gpt-6.2-local"),
        ("ollama", "gpt-6.2-sol"),
    ],
)
def test_non_openai_62_lookalikes_preserve_minimal_reasoning_on_resolve_and_bind(
    tmp_path: Path,
    provider: str,
    model: str,
) -> None:
    credentials = InMemoryCredentialStore(
        {f"{provider}:default": "synthetic-secret"} if provider == "openrouter" else {}
    )
    app = create_app(
        Settings(data_root=tmp_path, api_token="synthetic-secret"),
        credential_store=credentials,
    )
    repo: SettingsRepository = app.state.settings_repository
    repo.save_integration(
        provider=provider,
        profile=None,
        enabled=True,
        model=model,
        base_url=provider_spec(provider).base_url,
        credential_fingerprint=secret_fingerprint("synthetic-secret")
        if provider == "openrouter"
        else None,
        test_status="succeeded",
    )
    route = f"{provider}/{model}"
    repo.save_assistant_preferences(
        AssistantPreferencesUpdate(
            enabled=True,
            route=route,
            complex_route=route,
            reasoning="minimal",
            background_briefs_enabled=True,
            accepted_consent_revision=ASSISTANT_CONSENT_REVISION,
            expected_consent_destination=provider_spec(provider).base_url,
        )
    )

    prefs = repo.get_assistant_preferences()
    assert prefs.reasoning == "minimal"

    conn = resolve_assistant_connection(app.state.settings, repo, credentials, tier="complex")
    assert conn.provider == provider
    assert conn.model == model
    assert conn.reasoning == "minimal"

    with TestClient(app):
        bound_chat = asyncio.run(app.state.assistant.bind_model("complex"))
        bound_bg = asyncio.run(app.state.assistant.bind_background_model())
        assert bound_chat.settings["thinking"] == "minimal"
        assert bound_bg.settings["thinking"] == "minimal"


def _assert_1_97_10_compatible_state(repo: SettingsRepository) -> None:
    """Assert stored SQLite model columns remain valid for 1.97.10 (no gpt-6* rows)."""
    v197_10_openai_models = {
        "gpt-5.6-luna",
        "gpt-5.6-terra",
        "gpt-5.6-sol",
        "gpt-5.4-mini",
        "gpt-5.4",
        "gpt-4.1-mini",
    }
    v197_10_codex_models = {"gpt-5.6-luna", "gpt-5.6-terra", "gpt-5.6-sol"}
    with repo.database.read() as conn:
        pref = conn.execute(
            "SELECT route, complex_route, reasoning FROM assistant_preferences WHERE preference_id = 'local'"
        ).fetchone()
        integ_rows = conn.execute(
            "SELECT provider, model FROM integration_settings WHERE provider IN ('openai', 'openai-codex')"
        ).fetchall()
        policy = conn.execute(
            "SELECT default_route, overrides_json FROM llm_route_policy WHERE policy_id = 'active'"
        ).fetchone()

    for route_val in (pref["route"], pref["complex_route"]):
        if route_val is None:
            continue
        prov, _, mod = route_val.partition("/")
        if prov == "openai":
            assert mod in v197_10_openai_models
        elif prov == "openai-codex":
            assert mod in v197_10_codex_models
    for row in integ_rows:
        allowed = (
            v197_10_codex_models if row["provider"] == "openai-codex" else v197_10_openai_models
        )
        if row["model"] is not None:
            assert row["model"] in allowed
    for route_val in [policy["default_route"], *json.loads(policy["overrides_json"]).values()]:
        prov, _, mod = route_val.partition("/")
        if prov == "openai":
            assert mod in v197_10_openai_models
        elif prov == "openai-codex":
            assert mod in v197_10_codex_models


def test_rollback_readonly_and_toggles_preserve_56_while_release_manager_leaves_assistant_untouched(
    tmp_path: Path,
) -> None:
    import importlib.util
    import sqlite3

    script = _REPO_ROOT / "deploy" / "macos" / "release-manager.py"
    spec = importlib.util.spec_from_file_location("release_manager", script)
    assert spec and spec.loader
    release_manager = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release_manager)

    codex_secret = json.dumps(
        {
            "type": "oauth",
            "access": "synthetic-access",
            "refresh": "synthetic-refresh",
            "accountId": "synthetic-account",
            "expires": 9_999_999_999_999,
        }
    )

    def make_seeded_app(case_dir: Path):
        creds = InMemoryCredentialStore({"openai-codex:default": codex_secret})
        app = create_app(
            Settings(data_root=case_dir, api_token="synthetic-secret"),
            credential_store=creds,
        )
        repo: SettingsRepository = app.state.settings_repository
        _seed_legacy_5_6_state(
            repo,
            provider="openai-codex",
            integration_model="gpt-5.6-luna",
            credential_secret=codex_secret,
            quick_route="openai-codex/gpt-5.6-luna",
            complex_route="openai-codex/gpt-5.6-sol",
            reasoning="minimal",
            route_policy_default="openai-codex/gpt-5.6-luna",
            route_policy_overrides={"ticker": "openai-codex/gpt-5.6-sol"},
        )
        return app, repo

    def assistant_table_dump(db_path: Path) -> list[tuple[Any, ...]]:
        with sqlite3.connect(db_path) as conn:
            return conn.execute(
                "SELECT rowid, * FROM assistant_preferences ORDER BY rowid"
            ).fetchall()

    # Case 1: Read only leaves 5.6 rows untouched across app reads and release rollback.
    case1_dir = tmp_path / "case1"
    app1, repo1 = make_seeded_app(case1_dir)
    snapshot1 = case1_dir / "previous-models.json"
    release_manager.capture_llm_settings(case1_dir / "trading_max.db", snapshot1)
    with TestClient(app1) as client1:
        assert client1.get("/v1/settings/assistant", headers=_AUTH).json()["complexRoute"] == (
            "openai-codex/gpt-6.2-sol"
        )
        assert client1.get("/v1/assistant/status").json()["complexModel"] == "gpt-6.2-sol"
        assert (
            asyncio.run(app1.state.assistant.bind_model("quick")).model.model_name == "gpt-6-luna"
        )
        assert (
            asyncio.run(app1.state.assistant.bind_model("complex")).model.model_name
            == "gpt-6.2-sol"
        )
        assert (
            asyncio.run(app1.state.assistant.bind_background_model()).model.model_name
            == "gpt-6.2-sol"
        )
        assert repo1.get_runtime_route("ticker").route_id == "openai-codex/gpt-6.2-sol"
        _assert_1_97_10_compatible_state(repo1)
    before_restore1 = assistant_table_dump(case1_dir / "trading_max.db")
    release_manager.restore_llm_settings(case1_dir / "trading_max.db", snapshot1)
    assert assistant_table_dump(case1_dir / "trading_max.db") == before_restore1
    restored1 = SettingsRepository(case1_dir)
    try:
        _assert_1_97_10_compatible_state(restored1)
    finally:
        restored1.close()

    # Case 2: Saving unrelated toggles preserves stored 5.6 model columns and reasoning.
    case2_dir = tmp_path / "case2"
    app2, repo2 = make_seeded_app(case2_dir)
    snapshot2 = case2_dir / "previous-models.json"
    release_manager.capture_llm_settings(case2_dir / "trading_max.db", snapshot2)
    with TestClient(app2) as client2:
        toggled = client2.put(
            "/v1/settings/assistant",
            headers=_AUTH,
            json={"backgroundBriefsEnabled": False, "shareValuationAssumptions": False},
        )
        assert toggled.status_code == 200
        assert toggled.json()["backgroundBriefsEnabled"] is False
        assert toggled.json()["complexRoute"] == "openai-codex/gpt-6.2-sol"
        assert toggled.json()["reasoning"] == "low"
        disabled = client2.put(
            "/v1/settings/assistant",
            headers=_AUTH,
            json={"enabled": False},
        )
        assert disabled.status_code == 200
        with repo2.database.read() as conn:
            raw_pref = conn.execute(
                "SELECT enabled, route, complex_route, reasoning, background_briefs_enabled, share_valuation_assumptions "
                "FROM assistant_preferences WHERE preference_id = 'local'"
            ).fetchone()
        assert raw_pref["enabled"] == 0
        assert raw_pref["route"] == "openai-codex/gpt-5.6-luna"
        assert raw_pref["complex_route"] == "openai-codex/gpt-5.6-sol"
        assert raw_pref["reasoning"] == "minimal"
        assert raw_pref["background_briefs_enabled"] == 0
        assert raw_pref["share_valuation_assumptions"] == 0
        _assert_1_97_10_compatible_state(repo2)
    before_restore2 = assistant_table_dump(case2_dir / "trading_max.db")
    release_manager.restore_llm_settings(case2_dir / "trading_max.db", snapshot2)
    assert assistant_table_dump(case2_dir / "trading_max.db") == before_restore2
    restored2 = SettingsRepository(case2_dir)
    try:
        _assert_1_97_10_compatible_state(restored2)
    finally:
        restored2.close()

    # Case 3: Release-manager rollback never touches assistant_preferences:
    # - Revoking Codex consent and enabling local Ollama stays at Ollama (never re-enables cloud).
    # - Explicit 6.x selection stays at 6.x (requiring Settings re-selection on 1.97.10 rollback).
    case3a_dir = tmp_path / "case3_revoke_to_ollama"
    app3a, repo3a = make_seeded_app(case3a_dir)
    snapshot3a = case3a_dir / "previous-models.json"
    db3a = case3a_dir / "trading_max.db"
    release_manager.capture_llm_settings(db3a, snapshot3a)
    repo3a.save_integration(
        provider="ollama",
        profile=None,
        enabled=True,
        model="chosen-local",
        base_url=provider_spec("ollama").base_url,
        credential_fingerprint=None,
        test_status="succeeded",
    )
    with TestClient(app3a) as client3a:
        assert (
            client3a.put(
                "/v1/settings/assistant",
                headers=_AUTH,
                json={"enabled": False, "acceptedConsentRevision": None},
            ).status_code
            == 200
        )
        ollama_saved = client3a.put(
            "/v1/settings/assistant",
            headers=_AUTH,
            json={
                "enabled": True,
                "route": "ollama/chosen-local",
                "complexRoute": "ollama/chosen-local",
                "acceptedConsentRevision": ASSISTANT_CONSENT_REVISION,
                "expectedConsentDestination": provider_spec("ollama").base_url,
            },
        )
        assert ollama_saved.status_code == 200
    before_restore3a = assistant_table_dump(db3a)
    release_manager.restore_llm_settings(db3a, snapshot3a)
    assert assistant_table_dump(db3a) == before_restore3a
    restored3a = SettingsRepository(case3a_dir)
    try:
        after_prefs3a = restored3a.get_assistant_preferences()
        assert after_prefs3a.enabled is True
        assert after_prefs3a.route == "ollama/chosen-local"
        assert after_prefs3a.accepted_destination == provider_spec("ollama").base_url
    finally:
        restored3a.close()

    case3b_dir = tmp_path / "case3_explicit_6x"
    app3b, _ = make_seeded_app(case3b_dir)
    snapshot3b = case3b_dir / "previous-models.json"
    db3b = case3b_dir / "trading_max.db"
    release_manager.capture_llm_settings(db3b, snapshot3b)
    with TestClient(app3b) as client3b:
        astra = client3b.put(
            "/v1/settings/assistant",
            headers=_AUTH,
            json={
                "route": "openai-codex/gpt-6-luna",
                "complexRoute": "openai-codex/gpt-6.2-astra",
            },
        )
        assert astra.status_code == 200
    before_restore3b = assistant_table_dump(db3b)
    release_manager.restore_llm_settings(db3b, snapshot3b)
    assert assistant_table_dump(db3b) == before_restore3b
    restored3b = SettingsRepository(case3b_dir)
    try:
        after_prefs3b = restored3b.get_assistant_preferences()
        assert after_prefs3b.route == "openai-codex/gpt-6-luna"
        assert after_prefs3b.complex_route == "openai-codex/gpt-6.2-astra"
    finally:
        restored3b.close()
