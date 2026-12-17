from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic_ai import Agent, Conversation, RunContext
from pydantic_ai.messages import (
    BinaryContent,
    CompactionPart,
    FilePart,
    ModelRequest,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from trading_max.llm import ModelConnection, ProviderError, build_model
from trading_max_api.agent.runtime import ChatRouteCapability
from trading_max_api.app import create_app
from trading_max_api.assistant_settings import ASSISTANT_CONSENT_REVISION, parse_assistant_route
from trading_max_api.config import Settings
from trading_max_api.credentials import InMemoryCredentialStore, secret_fingerprint
from trading_max_api.llm_routing import ChatRoute, LLMRoute
from trading_max_api.models import AssistantPreferencesUpdate
from trading_max_api.provider_runtime import make_provider_factory
from trading_max_api.settings import SettingsRepository


def _user_turn(conversation_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "trigger": "submit-message",
        "id": conversation_id,
        "messages": [
            {"id": "u1", "role": "user", "parts": [{"type": "text", "text": "hello"}]},
        ],
        **extra,
    }


def _seed_two_providers(
    repo: SettingsRepository,
    credentials: InMemoryCredentialStore,
    *,
    ollama_enabled: bool = True,
    ollama_tested: bool = True,
    anthropic_test_status: str = "succeeded",
) -> None:
    credentials.put("anthropic:default", "synthetic-secret")
    repo.save_integration(
        provider="anthropic",
        profile=None,
        enabled=True,
        model="claude-sonnet-5",
        base_url="https://api.anthropic.com",
        credential_fingerprint=secret_fingerprint("synthetic-secret"),
        test_status=anthropic_test_status,
    )
    repo.save_integration(
        provider="ollama",
        profile=None,
        enabled=ollama_enabled,
        model="llama3.2:3b",
        base_url="http://127.0.0.1:11434/v1",
        credential_fingerprint=None,
        test_status="succeeded" if ollama_tested else "untested",
    )
    repo.save_assistant_preferences(
        AssistantPreferencesUpdate(
            enabled=True,
            visible=True,
            route="anthropic/claude-haiku-4-5-20251001",
            complex_route="anthropic/claude-sonnet-5",
            reasoning="low",
            accepted_consent_revision=ASSISTANT_CONSENT_REVISION,
            expected_consent_destination="https://api.anthropic.com",
        )
    )


def test_status_models_lists_default_and_only_enabled_tested_consented_routes(tmp_path) -> None:
    credentials = InMemoryCredentialStore()
    app = create_app(Settings(data_root=tmp_path), credential_store=credentials)
    repo: SettingsRepository = app.state.settings_repository

    _seed_two_providers(repo, credentials, ollama_enabled=True)
    repo.save_integration(
        provider="openrouter",
        profile=None,
        enabled=True,
        model="local/untested",
        base_url="https://openrouter.ai/api/v1",
        credential_fingerprint=secret_fingerprint("synthetic-secret"),
        test_status="failed",
    )
    repo.save_integration(
        provider="openai",
        profile=None,
        enabled=True,
        model="gpt-6-luna",
        base_url="https://api.openai.com/v1",
        credential_fingerprint=None,
        test_status="succeeded",
    )

    with TestClient(app) as client:
        models = client.get("/v1/assistant/status").json()["models"]
        assert models[0] == {
            "routeId": "default",
            "label": "Default (follow settings)",
            "provider": "anthropic",
            "model": "claude-sonnet-5",
        }
        ids = {item["routeId"] for item in models[1:]}
        assert "anthropic/claude-sonnet-5" in ids
        assert "anthropic/claude-opus-4-6" not in ids
        assert not any(item.startswith("ollama/") for item in ids)
        assert not any(item.startswith("openrouter/") for item in ids)
        assert not any(item.startswith("openai/") for item in ids)

        repo.save_integration(
            provider="anthropic",
            profile=None,
            enabled=True,
            model="claude-sonnet-5",
            base_url="https://api.anthropic.com",
            credential_fingerprint=secret_fingerprint("synthetic-secret"),
            test_status="failed",
        )
        failed_smoke = client.get("/v1/assistant/status").json()
        assert failed_smoke["models"] == []

        repo.save_assistant_preferences(AssistantPreferencesUpdate(accepted_consent_revision=None))
        revoked = client.get("/v1/assistant/status").json()
        assert revoked["ready"] is False
        assert revoked["models"] == []


@pytest.mark.parametrize(
    ("extra", "expected_code"),
    [
        ({"routeId": ""}, "provider_route_invalid"),
        ({"routeId": 123}, "provider_route_invalid"),
        ({"routeId": "not-a-route"}, "provider_route_invalid"),
        ({"routeId": "unknown/model"}, "provider_route_invalid"),
        ({"routeId": "anthropic/not-allowed"}, "provider_route_invalid"),
        ({"routeId": "anthropic/claude-opus-4-6"}, "provider_route_invalid"),
        ({"routeId": "ollama/unregistered"}, "provider_not_configured"),
        ({"routeId": "openrouter/local/untested"}, "provider_not_configured"),
        ({"reasoning": "turbo"}, "assistant_reasoning_invalid"),
    ],
)
def test_chat_rejects_invalid_route_and_reasoning_with_422_before_model_call(
    tmp_path, monkeypatch, extra: dict[str, Any], expected_code: str
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(
        "trading_max_api.app.build_model",
        lambda conn, **kwargs: calls.append((conn, kwargs)) or None,
    )
    credentials = InMemoryCredentialStore()
    app = create_app(Settings(data_root=tmp_path), credential_store=credentials)
    repo: SettingsRepository = app.state.settings_repository
    _seed_two_providers(repo, credentials)
    repo.save_integration(
        provider="openrouter",
        profile=None,
        enabled=False,
        model="local/untested",
        base_url="https://openrouter.ai/api/v1",
        credential_fingerprint=secret_fingerprint("synthetic-secret"),
        test_status="succeeded",
    )

    with TestClient(app) as client:
        resp = client.post("/v1/assistant/chat", json=_user_turn("c-invalid", **extra))
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == expected_code
        assert calls == []
    assert parse_assistant_route("anthropic/claude-opus-4-6").model == "claude-opus-4-6"


def test_chat_rejects_disabled_untested_or_unconsented_explicit_route_with_422(
    tmp_path, monkeypatch
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(
        "trading_max_api.app.build_model",
        lambda conn, **kwargs: calls.append((conn, kwargs)) or None,
    )
    credentials = InMemoryCredentialStore()
    app = create_app(Settings(data_root=tmp_path), credential_store=credentials)
    repo: SettingsRepository = app.state.settings_repository
    _seed_two_providers(repo, credentials)

    with TestClient(app) as client:
        unconsented_b = client.post(
            "/v1/assistant/chat", json=_user_turn("c-unconsented-b", routeId="ollama/llama3.2:3b")
        )
        assert unconsented_b.status_code == 422
        assert unconsented_b.json()["detail"]["code"] == "assistant_consent_required"

        repo.save_integration(
            provider="anthropic",
            profile=None,
            enabled=True,
            model="claude-sonnet-5",
            base_url="https://api.anthropic.com",
            credential_fingerprint=secret_fingerprint("synthetic-secret"),
            test_status="failed",
        )
        failed_smoke = client.post(
            "/v1/assistant/chat",
            json=_user_turn("c-failed-smoke", routeId="anthropic/claude-sonnet-5"),
        )
        assert failed_smoke.status_code == 422
        assert failed_smoke.json()["detail"]["code"] == "provider_not_configured"

        repo.save_integration(
            provider="anthropic",
            profile=None,
            enabled=True,
            model="claude-sonnet-5",
            base_url="https://api.anthropic.com",
            credential_fingerprint=secret_fingerprint("synthetic-secret"),
            test_status="succeeded",
        )
        repo.save_assistant_preferences(AssistantPreferencesUpdate(enabled=False))

        explicit_disabled = client.post(
            "/v1/assistant/chat", json=_user_turn("c-dis", routeId="anthropic/claude-fable-5-1")
        )
        assert explicit_disabled.status_code == 422
        assert explicit_disabled.json()["detail"]["code"] == "assistant_disabled"

        default_disabled = client.post("/v1/assistant/chat", json=_user_turn("c-def-dis"))
        assert default_disabled.status_code == 403
        assert default_disabled.json()["detail"]["code"] == "assistant_disabled"

        with repo.database.transaction() as conn:
            conn.execute(
                "UPDATE assistant_preferences SET enabled = 1, accepted_consent_revision = 1"
            )
        unconsented = client.post(
            "/v1/assistant/chat",
            json=_user_turn("c-noconsent", routeId="anthropic/claude-fable-5-1"),
        )
        assert unconsented.status_code == 422
        assert unconsented.json()["detail"]["code"] == "assistant_consent_required"
        unconsented_default = client.post("/v1/assistant/chat", json=_user_turn("c-def-noconsent"))
        assert unconsented_default.status_code == 403
        assert unconsented_default.json()["detail"]["code"] == "assistant_consent_required"
        assert calls == []


def test_changing_settings_tiers_does_not_alter_explicit_route_selection(tmp_path) -> None:
    credentials = InMemoryCredentialStore()
    app = create_app(Settings(data_root=tmp_path), credential_store=credentials)
    repo: SettingsRepository = app.state.settings_repository
    _seed_two_providers(repo, credentials)
    service = app.state.assistant

    bound_explicit = asyncio.run(
        service.bind_model(ChatRoute("anthropic/claude-haiku-4-5-20251001", "xhigh"))
    )
    assert bound_explicit.capabilities[0].route == LLMRoute(
        "anthropic", "claude-haiku-4-5-20251001"
    )
    assert bound_explicit.settings["thinking"] == "xhigh"

    repo.save_assistant_preferences(
        AssistantPreferencesUpdate(complex_route="anthropic/claude-fable-5-1", reasoning="minimal")
    )

    bound_default = asyncio.run(service.bind_model(ChatRoute("default")))
    assert bound_default.capabilities[0].route == LLMRoute("anthropic", "claude-fable-5-1")
    assert bound_default.settings["thinking"] == "minimal"

    bound_explicit_after = asyncio.run(
        service.bind_model(ChatRoute("anthropic/claude-haiku-4-5-20251001"))
    )
    assert bound_explicit_after.capabilities[0].route == LLMRoute(
        "anthropic", "claude-haiku-4-5-20251001"
    )
    assert "thinking" not in bound_explicit_after.settings
    assert repo.get_assistant_preferences().complex_route == "anthropic/claude-fable-5-1"


def test_capability_strips_foreign_and_cross_endpoint_legacy_reasoning_and_records_sdk_model() -> (
    None
):
    foreign = ModelResponse(
        parts=[
            ThinkingPart(
                content="secret thoughts",
                id="rs_1",
                signature="sig_anthropic",
                provider_name="anthropic",
                provider_details={"encrypted_content": "opaque_blob"},
            ),
            TextPart(
                content="Hello",
                id="txt_1",
                provider_name="anthropic",
                provider_details={"raw": 1},
            ),
            ToolCallPart(
                tool_name="lookup_total",
                args={"scope": "invest"},
                tool_call_id="call_1",
                id="tc_1",
                provider_name="anthropic",
                provider_details={"sig": "abc"},
            ),
            CompactionPart(content="compact", id="cmp_1"),
            FilePart(content=BinaryContent(data=b"bytes", media_type="text/plain")),
        ],
        provider_name="anthropic",
        provider_url="https://api.anthropic.com",
        provider_response_id="resp_123",
        provider_details={"usage_tier": "standard"},
        metadata={"provider": "anthropic", "routeId": "anthropic/claude-sonnet-5"},
    )
    same = ModelResponse(
        parts=[ThinkingPart(content="keep openai thought", provider_name="openai")],
        provider_name="openai",
        provider_url="https://api.openai.com/v1/",
        metadata={"provider": "openai", "routeId": "openai/gpt-6-luna"},
    )
    legacy_deepseek = ModelResponse(
        parts=[
            ThinkingPart(content="deepseek legacy thought", provider_name="openai"),
            TextPart(content="DeepSeek answer", provider_name="openai"),
        ],
        provider_name="openai",
        provider_url="https://api.deepseek.com/",
    )
    legacy_ollama = ModelResponse(
        parts=[
            ThinkingPart(content="ollama legacy thought", provider_name="ollama"),
            TextPart(content="Ollama shared answer", provider_name="ollama"),
        ],
        provider_name="ollama",
        provider_url="http://127.0.0.1:1234/v1/",
    )
    tool_return = ModelRequest(
        parts=[
            UserPromptPart(content="check"),
            ToolReturnPart(tool_name="lookup_total", content={"ok": True}, tool_call_id="call_1"),
        ]
    )

    lmstudio_model = build_model(
        ModelConnection(
            provider="lmstudio",
            model="synthetic-local-model",
            base_url="http://127.0.0.1:1234/v1",
            api_key="synthetic-secret",
        ),
        require_finish_reason=True,
    )
    ollama_model = build_model(
        ModelConnection(
            provider="ollama",
            model="llama3.2:3b",
            base_url="http://127.0.0.1:1234/v1",
            api_key=None,
        ),
        require_finish_reason=True,
    )
    deepseek_model = build_model(
        ModelConnection(
            provider="deepseek",
            model="deepseek-v4-pro",
            base_url="https://api.deepseek.com",
            api_key="synthetic-secret",
        ),
        require_finish_reason=True,
    )
    openai_model = build_model(
        ModelConnection(
            provider="openai",
            model="gpt-6-luna",
            base_url="https://api.openai.com/v1",
            api_key="synthetic-secret",
        ),
        require_finish_reason=True,
    )

    async def run_hooks() -> None:
        openai_cap = ChatRouteCapability(LLMRoute("openai", "gpt-6-luna"))
        ctx_openai = RunContext(deps=None, model=openai_model, usage=RunUsage())
        req_openai = ModelRequestContext(
            model=openai_model,
            messages=[tool_return, foreign, same],
            model_settings=None,
            model_request_parameters=SimpleNamespace(),  # type: ignore[arg-type]
        )
        cleaned = (await openai_cap.before_model_request(ctx_openai, req_openai)).messages
        assert cleaned[0] is tool_return
        stripped = cleaned[1]
        assert isinstance(stripped, ModelResponse)
        assert [type(p) for p in stripped.parts] == [TextPart, ToolCallPart]
        assert stripped.parts[0].content == "Hello"
        assert stripped.parts[0].provider_details is None
        assert stripped.parts[0].id is None
        assert stripped.parts[1].tool_call_id == "call_1"
        assert stripped.parts[1].provider_details is None
        assert stripped.provider_response_id is None
        assert stripped.provider_details is None
        assert stripped.metadata is None
        assert cleaned[2] is same
        assert any(isinstance(p, ThinkingPart) for p in foreign.parts)
        assert foreign.provider_response_id == "resp_123"

        lm_cap = ChatRouteCapability(LLMRoute("lmstudio", "synthetic-local-model"), "high")
        ctx_lm = RunContext(deps=None, model=lmstudio_model, usage=RunUsage())
        req_lm = replace(req_openai, model=lmstudio_model, messages=[legacy_deepseek])
        cross_endpoint = (await lm_cap.before_model_request(ctx_lm, req_lm)).messages
        assert isinstance(cross_endpoint[0], ModelResponse)
        assert [type(p) for p in cross_endpoint[0].parts] == [TextPart]
        assert cross_endpoint[0].parts[0].content == "DeepSeek answer"
        assert any(isinstance(p, ThinkingPart) for p in legacy_deepseek.parts)

        ds_cap = ChatRouteCapability(LLMRoute("deepseek", "deepseek-v4-pro"), "high")
        ctx_ds = RunContext(deps=None, model=deepseek_model, usage=RunUsage())
        req_ds = replace(req_openai, model=deepseek_model, messages=[legacy_deepseek])
        same_endpoint = (await ds_cap.before_model_request(ctx_ds, req_ds)).messages
        assert same_endpoint[0] is legacy_deepseek

        req_shared = replace(req_openai, model=lmstudio_model, messages=[legacy_ollama])
        shared_endpoint = (await lm_cap.before_model_request(ctx_lm, req_shared)).messages
        assert isinstance(shared_endpoint[0], ModelResponse)
        assert [type(p) for p in shared_endpoint[0].parts] == [TextPart]
        assert shared_endpoint[0].parts[0].content == "Ollama shared answer"
        assert any(isinstance(p, ThinkingPart) for p in legacy_ollama.parts)

        ollama_cap = ChatRouteCapability(LLMRoute("ollama", "llama3.2:3b"))
        ctx_ollama = RunContext(deps=None, model=ollama_model, usage=RunUsage())
        req_ollama = replace(req_openai, model=ollama_model, messages=[legacy_ollama])
        same_ollama = (await ollama_cap.before_model_request(ctx_ollama, req_ollama)).messages
        assert same_ollama[0] is legacy_ollama

        aliased = await lm_cap.after_model_request(
            ctx_lm,
            request_context=req_lm,
            response=ModelResponse(parts=[TextPart("ok")], model_name="actual-build"),
        )
        assert aliased.metadata == {
            "provider": "lmstudio",
            "model": "actual-build",
            "routeId": "lmstudio/synthetic-local-model",
            "reasoning": "high",
        }
        fallback = await lm_cap.after_model_request(
            ctx_lm,
            request_context=req_lm,
            response=ModelResponse(parts=[TextPart("ok")], model_name=None),
        )
        assert fallback.metadata == {
            "provider": "lmstudio",
            "model": "synthetic-local-model",
            "routeId": "lmstudio/synthetic-local-model",
            "reasoning": "high",
        }

    asyncio.run(run_hooks())


def test_retry_pins_default_and_explicit_turn_routes_and_explicit_default_follows_settings(
    tmp_path, monkeypatch
) -> None:
    observed: list[tuple[str, str, str | None]] = []

    def fake_build_model(connection: ModelConnection, **_: Any) -> FunctionModel:
        async def respond(messages, info: AgentInfo):
            del messages, info
            observed.append((connection.provider, connection.model, None))
            yield "Routed reply."

        return FunctionModel(stream_function=respond, model_name=connection.model)

    monkeypatch.setattr("trading_max_api.app.build_model", fake_build_model)
    credentials = InMemoryCredentialStore()
    app = create_app(Settings(data_root=tmp_path), credential_store=credentials)
    repo: SettingsRepository = app.state.settings_repository
    _seed_two_providers(repo, credentials)

    async def seed_legacy_and_check() -> None:
        legacy_agent = Agent(TestModel(custom_output_text="legacy"))
        result = await legacy_agent.run(
            "old question", conversation=Conversation(conversation_id="c-legacy")
        )
        await app.state.assistant.store.save(result, scope="workspace")

    asyncio.run(seed_legacy_and_check())

    with TestClient(app) as client:
        assert (
            client.post(
                "/v1/assistant/chat",
                json=_user_turn("c-default-pin", reasoning="high"),
            ).status_code
            == 200
        )
        default_saved = client.get("/v1/assistant/conversations/c-default-pin").json()["messages"]
        default_assistant = next(m for m in default_saved if m["role"] == "assistant")
        assert default_assistant["metadata"]["routeId"] == "anthropic/claude-sonnet-5"
        assert default_assistant["metadata"]["reasoning"] == "high"

        repo.save_assistant_preferences(
            AssistantPreferencesUpdate(
                complex_route="anthropic/claude-fable-5-1", reasoning="minimal"
            )
        )
        assert (
            client.post(
                "/v1/assistant/chat",
                json={
                    "trigger": "regenerate-message",
                    "id": "c-default-pin",
                    "messageId": default_assistant["id"],
                    "messages": [
                        {"id": "u1", "role": "user", "parts": [{"type": "text", "text": "hello"}]}
                    ],
                },
            ).status_code
            == 200
        )
        assert observed[-1][:2] == ("anthropic", "claude-sonnet-5")
        assert (
            client.post(
                "/v1/assistant/chat",
                json=_user_turn("c-default-pin"),
            ).status_code
            == 200
        )
        assert observed[-1][:2] == ("anthropic", "claude-sonnet-5")
        follow_up_default_turn = _user_turn("c-default-pin")
        follow_up_default_turn["messages"][0]["id"] = "u2"
        assert client.post("/v1/assistant/chat", json=follow_up_default_turn).status_code == 200
        assert observed[-1][:2] == ("anthropic", "claude-sonnet-5")

        switch_new_default = _user_turn("c-default-pin", routeId="default")
        switch_new_default["messages"][0]["id"] = "u3"
        assert client.post("/v1/assistant/chat", json=switch_new_default).status_code == 200
        assert observed[-1][:2] == ("anthropic", "claude-fable-5-1")

        assert (
            client.post(
                "/v1/assistant/chat",
                json=_user_turn(
                    "c-retry",
                    routeId="anthropic/claude-haiku-4-5-20251001",
                    reasoning="medium",
                ),
            ).status_code
            == 200
        )
        turn2_payload = _user_turn("c-retry", routeId="anthropic/claude-sonnet-5")
        turn2_payload["messages"][0]["id"] = "u2"
        assert client.post("/v1/assistant/chat", json=turn2_payload).status_code == 200

        saved = client.get("/v1/assistant/conversations/c-retry").json()["messages"]
        first_assistant = next(m for m in saved if m["role"] == "assistant")
        assert first_assistant["metadata"]["routeId"] == "anthropic/claude-haiku-4-5-20251001"
        assert first_assistant["metadata"]["reasoning"] == "medium"

        retry_first = {
            "trigger": "regenerate-message",
            "id": "c-retry",
            "messageId": first_assistant["id"],
            "messages": [
                {"id": "u1", "role": "user", "parts": [{"type": "text", "text": "hello"}]}
            ],
        }
        assert client.post("/v1/assistant/chat", json=retry_first).status_code == 200
        assert observed[-1][:2] == ("anthropic", "claude-haiku-4-5-20251001")

        switch_default = _user_turn("c-retry", routeId="default")
        switch_default["messages"][0]["id"] = "u3"
        assert client.post("/v1/assistant/chat", json=switch_default).status_code == 200
        assert observed[-1][:2] == ("anthropic", "claude-fable-5-1")

        legacy_msgs = client.get("/v1/assistant/conversations/c-legacy").json()["messages"]
        assert len(legacy_msgs) == 2
        assert (
            client.post(
                "/v1/assistant/chat",
                json={
                    "trigger": "submit-message",
                    "id": "c-legacy",
                    "messages": [
                        {"id": "u2", "role": "user", "parts": [{"type": "text", "text": "next"}]}
                    ],
                },
            ).status_code
            == 200
        )
        assert observed[-1][:2] == ("anthropic", "claude-fable-5-1")


def test_exhausted_chat_makes_no_model_request(tmp_path, monkeypatch):
    import httpx2

    def unexpected(request):
        pytest.fail("a rejected turn reached the provider")

    monkeypatch.setattr(
        "trading_max.llm.model._base_transport", lambda: httpx2.MockTransport(unexpected)
    )
    credentials = InMemoryCredentialStore()
    app = create_app(Settings(data_root=tmp_path), credential_store=credentials)
    repo = app.state.settings_repository
    credentials.put("openai:default", "synthetic-secret")
    repo.save_integration(
        provider="openai",
        profile=None,
        enabled=True,
        model="gpt-6-luna",
        base_url="https://api.openai.com/v1",
        credential_fingerprint=secret_fingerprint("synthetic-secret"),
        test_status="succeeded",
    )
    repo.save_assistant_preferences(
        AssistantPreferencesUpdate(
            enabled=True,
            visible=True,
            route="openai/gpt-6-luna",
            complex_route="openai/gpt-6.2-sol",
            accepted_consent_revision=ASSISTANT_CONSENT_REVISION,
            expected_consent_destination="https://api.openai.com/v1",
        )
    )
    with TestClient(app) as client:
        path = "/v1/settings/llm/routes"
        policy = client.get(path).json()
        assert (policy["dailyLimitCents"], policy["monthlyLimitCents"]) == (300, 3000)
        saved = client.put(
            path,
            json={
                "defaultRoute": "openai/gpt-6-luna",
                "dailyLimitCents": 0,
                "monthlyLimitCents": 2500,
            },
        )
        assert saved.status_code == 200
        assert saved.json()["dailyLimitCents"] == 0
        response = client.post("/v1/assistant/chat", json=_user_turn("c-budget"))
        assert "model_daily_limit" in response.text
        for suffix in ("test", "assistant/test"):
            probe = client.post(
                f"/v1/settings/llm/providers/openai/{suffix}",
                json={"apiKey": "synthetic-secret", "model": "gpt-6-luna"},
            )
            assert probe.json()["detail"]["code"] == "model_daily_limit"
        provider = make_provider_factory(app.state.settings, repo, credentials)("taxonomy")
        with pytest.raises(ProviderError, match="model_daily_limit"):
            provider.json(system="Synthetic fixture", user="Example")
        with repo.database.read() as db:
            assert db.execute("SELECT count(*) FROM model_requests").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM model_limit_events").fetchone()[0] == 1


def test_api_and_worker_share_concurrency_rate_limit_and_circuit_breaker(tmp_path, monkeypatch):
    import json
    from datetime import UTC, datetime, timedelta
    from unittest.mock import Mock

    import httpx2
    from trading_max.llm import model as llm_model
    from trading_max.llm import spend
    from trading_max.llm.spend import acquire_turn, release_turn

    now = [datetime(2026, 12, 17, 15, 0, tzinfo=UTC)]
    clock = Mock()
    clock.now.side_effect = lambda zone: now[0].astimezone(zone)
    monkeypatch.setattr(spend, "datetime", clock)

    def sse_body(text: str) -> bytes:
        events = [
            {
                "type": "response.created",
                "response": {
                    "id": "resp_1",
                    "object": "response",
                    "created_at": 1,
                    "status": "in_progress",
                    "model": "gpt-6-luna",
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
                    "id": "resp_1",
                    "object": "response",
                    "created_at": 1,
                    "status": "completed",
                    "model": "gpt-6-luna",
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
                        "input_tokens": 10,
                        "input_tokens_details": {"cached_tokens": 0},
                        "output_tokens": 4,
                        "output_tokens_details": {"reasoning_tokens": 0},
                        "total_tokens": 14,
                    },
                },
                "sequence_number": 5,
            },
        ]
        return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()

    mode = ["ok"]
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if mode[0] == "503":
            return httpx2.Response(503, headers={"retry-after": "0"})
        text = '{"ok": true}' if mode[0] == "json" else "Hello!"
        return httpx2.Response(
            200, content=sse_body(text), headers={"content-type": "text/event-stream"}
        )

    monkeypatch.setattr(llm_model, "_base_transport", lambda: httpx2.MockTransport(handler))
    credentials = InMemoryCredentialStore()
    app = create_app(Settings(data_root=tmp_path), credential_store=credentials)
    repo = app.state.settings_repository
    credentials.put("openai:default", "synthetic-secret")
    repo.save_integration(
        provider="openai",
        profile=None,
        enabled=True,
        model="gpt-6-luna",
        base_url="https://api.openai.com/v1",
        credential_fingerprint=secret_fingerprint("synthetic-secret"),
        test_status="succeeded",
    )
    repo.save_assistant_preferences(
        AssistantPreferencesUpdate(
            enabled=True,
            visible=True,
            route="openai/gpt-6-luna",
            complex_route="openai/gpt-6.2-sol",
            accepted_consent_revision=ASSISTANT_CONSENT_REVISION,
            expected_consent_destination="https://api.openai.com/v1",
        )
    )
    with TestClient(app) as client:
        worker_turns = [acquire_turn(repo.database, "openai") for _ in range(2)]
        busy = client.post("/v1/assistant/chat", json=_user_turn("c-busy"))
        assert busy.status_code == 429
        assert busy.json() == {"detail": {"code": "model_concurrency_limit"}}
        assert not calls
        for tid in worker_turns:
            release_turn(repo.database, tid)

        now[0] += timedelta(seconds=61)
        provider = make_provider_factory(app.state.settings, repo, credentials)("taxonomy")
        mode[0] = "json"
        for _ in range(3):
            assert provider.json(system="Synthetic", user="Example") == {"ok": True}
        mode[0] = "ok"
        for idx in range(3):
            res = client.post("/v1/assistant/chat", json=_user_turn(f"c-rate-{idx}"))
            assert res.status_code == 200
        assert len(calls) == 6
        rate_limited = client.post("/v1/assistant/chat", json=_user_turn("c-rate-7"))
        assert rate_limited.status_code == 429
        assert rate_limited.json() == {"detail": {"code": "model_rate_limit"}}
        assert len(calls) == 6

        now[0] += timedelta(seconds=61)
        mode[0] = "503"
        with pytest.raises(ProviderError, match="provider_unavailable"):
            provider.json(system="Synthetic", user="Fail 1-2")
        with pytest.raises(ProviderError, match="provider_unavailable"):
            provider.json(system="Synthetic", user="Fail 3")
        assert len(calls) == 9
        tripped_chat = client.post("/v1/assistant/chat", json=_user_turn("c-circuit"))
        assert tripped_chat.status_code == 503
        assert tripped_chat.json() == {"detail": {"code": "provider_circuit_open"}}
        tripped_probe = client.post(
            "/v1/settings/llm/providers/openai/test",
            json={"apiKey": "synthetic-secret", "model": "gpt-6-luna"},
        )
        assert tripped_probe.status_code == 503
        assert tripped_probe.json()["detail"]["code"] == "provider_circuit_open"
        assert len(calls) == 9

        now[0] += timedelta(seconds=61)
        mode[0] = "ok"
        recovered = client.post("/v1/assistant/chat", json=_user_turn("c-recover"))
        assert recovered.status_code == 200
        mode[0] = "json"
        assert provider.json(system="Synthetic", user="Recovered") == {"ok": True}
