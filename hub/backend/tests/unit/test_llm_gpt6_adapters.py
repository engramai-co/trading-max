"""Offline adapter verification for GPT-6 and GPT-6.2 models (OpenAI and OpenAI Codex)."""

from __future__ import annotations

import asyncio
import json
import os
import warnings
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.providers.openai_codex import OpenAICodexCredentials, OpenAICodexProvider
from trading_max.cli import _bootstrap_defaults
from trading_max.infrastructure.sqlite import SqliteDatabase
from trading_max.llm import (
    REMOTE_BASE_URLS,
    ModelConnection,
    ProviderError,
    build_model,
    check_connection,
)
from trading_max.llm import model as llm_model_module
from trading_max.llm.completion import request_completion
from trading_max.llm_defaults import (
    DEFAULT_OPENAI_MODEL,
    DEFAULT_OPENAI_ROUTE,
    LEGACY_GPT_5_6_MODELS,
    OPENAI_COMPLEX_MODEL,
    OPENAI_MODELS,
    is_gpt_6_2_model,
    normalize_openai_model,
    normalize_openai_route,
    normalize_reasoning_for_model,
)


class _StaticCodexCredentials:
    async def load(self) -> OpenAICodexCredentials:
        return OpenAICodexCredentials(
            access_token="synthetic-access",
            refresh_token="synthetic-refresh",
            account_id="synthetic-account",
        )

    async def save(self, _credentials: OpenAICodexCredentials) -> None:
        pytest.fail("fresh synthetic codex credentials must not refresh")


def _connection(provider: str, model: str) -> ModelConnection:
    codex = provider == "openai-codex"
    return ModelConnection(
        provider=provider,
        model=model,
        base_url=REMOTE_BASE_URLS[provider],
        api_key=None if codex else "synthetic-secret",
        codex_credentials=_StaticCodexCredentials() if codex else None,
    )


def _sse(events: list[dict[str, Any]]) -> bytes:
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


def _sse_text_response(model: str, text: str) -> bytes:
    return _sse(
        [
            {
                "type": "response.created",
                "response": {
                    "id": "resp_text_1",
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
                    "id": "resp_text_1",
                    "object": "response",
                    "created_at": 1,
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
                        "output_tokens": 6,
                        "output_tokens_details": {"reasoning_tokens": 0},
                        "total_tokens": 18,
                    },
                },
                "sequence_number": 5,
            },
        ]
    )


def _sse_tool_call_response(model: str, tool_name: str, arguments: dict[str, Any]) -> bytes:
    args_json = json.dumps(arguments)
    return _sse(
        [
            {
                "type": "response.created",
                "response": {
                    "id": "resp_tool_1",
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
                    "name": tool_name,
                    "arguments": "",
                    "status": "in_progress",
                },
                "sequence_number": 1,
            },
            {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_1",
                "output_index": 0,
                "delta": args_json,
                "sequence_number": 2,
            },
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "fc_1",
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": tool_name,
                    "arguments": args_json,
                    "status": "completed",
                },
                "sequence_number": 3,
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_tool_1",
                    "object": "response",
                    "created_at": 1,
                    "status": "completed",
                    "model": model,
                    "output": [
                        {
                            "id": "fc_1",
                            "type": "function_call",
                            "call_id": "call_1",
                            "name": tool_name,
                            "arguments": args_json,
                            "status": "completed",
                        }
                    ],
                    "incomplete_details": None,
                    "usage": {
                        "input_tokens": 12,
                        "input_tokens_details": {"cached_tokens": 0},
                        "output_tokens": 9,
                        "output_tokens_details": {"reasoning_tokens": 0},
                        "total_tokens": 21,
                    },
                },
                "sequence_number": 4,
            },
        ]
    )


def test_shared_defaults_and_normalisation_helpers(tmp_path: Path) -> None:
    assert DEFAULT_OPENAI_MODEL == "gpt-6-luna"
    assert OPENAI_COMPLEX_MODEL == "gpt-6.2-sol"
    assert OPENAI_MODELS == ("gpt-6-luna", "gpt-6.2-sol", "gpt-6.2-astra")
    assert LEGACY_GPT_5_6_MODELS == ("gpt-5.6-luna", "gpt-5.6-terra", "gpt-5.6-sol")
    assert DEFAULT_OPENAI_ROUTE == "openai/gpt-6-luna"

    env = _bootstrap_defaults(tmp_path, token="synthetic", credential_service="synthetic")
    assert env["TRADING_MAX_LLM_MODEL"] == DEFAULT_OPENAI_MODEL

    for provider in ("openai", "openai-codex"):
        assert normalize_openai_model(provider, "gpt-5.6-luna") == "gpt-6-luna"
        assert normalize_openai_model(provider, "gpt-5.6-terra") == "gpt-6.2-sol"
        assert normalize_openai_model(provider, "gpt-5.6-sol") == "gpt-6.2-sol"
        assert normalize_openai_model(provider, "gpt-5.4") == "gpt-5.4"
        assert normalize_openai_route(f"{provider}/gpt-5.6-luna") == f"{provider}/gpt-6-luna"
        assert normalize_openai_route(f"{provider}/gpt-5.6-terra") == f"{provider}/gpt-6.2-sol"
        assert normalize_openai_route(f"{provider}/gpt-5.6-sol") == f"{provider}/gpt-6.2-sol"

    assert normalize_openai_model("openrouter", "openai/gpt-5.6-luna") == "openai/gpt-5.6-luna"
    assert (
        normalize_openai_route("openrouter/openai/gpt-5.6-luna") == "openrouter/openai/gpt-5.6-luna"
    )
    assert normalize_openai_route("ollama/gpt-5.6-sol") == "ollama/gpt-5.6-sol"

    for model_62 in (
        "openai/gpt-6.2-sol",
        "openai/gpt-6.2-astra",
        "openai-codex/gpt-6.2-sol",
        "openai-codex/gpt-6.2-astra",
    ):
        assert is_gpt_6_2_model(model_62)
        assert normalize_reasoning_for_model(model_62, "none") == "low"
        assert normalize_reasoning_for_model(model_62, "minimal") == "low"
        assert normalize_reasoning_for_model(model_62, "medium") == "medium"

    for provider in ("openai", "openai-codex"):
        assert is_gpt_6_2_model("gpt-6.2-sol", provider=provider)
        assert is_gpt_6_2_model("gpt-6.2-astra", provider=provider)
        assert normalize_reasoning_for_model("gpt-6.2-sol", "none", provider=provider) == "low"
        assert normalize_reasoning_for_model("gpt-6.2-astra", "minimal", provider=provider) == "low"

    assert not is_gpt_6_2_model("gpt-6.2-sol")
    assert not is_gpt_6_2_model("gpt-6.2-local")
    assert not is_gpt_6_2_model("ollama/gpt-6.2-local")
    assert not is_gpt_6_2_model("ollama/gpt-6.2-sol")
    assert not is_gpt_6_2_model("openai/gpt-6-luna")
    assert not is_gpt_6_2_model("openrouter/openai/gpt-6.2-sol")
    assert not is_gpt_6_2_model("openai/gpt-6.2-sol", provider="openrouter")
    assert not is_gpt_6_2_model("gpt-6.2-local", provider="openai")
    assert normalize_reasoning_for_model("openai/gpt-6-luna", "none") == "none"
    assert normalize_reasoning_for_model("openai/gpt-6-luna", "minimal") == "minimal"
    assert normalize_reasoning_for_model("openrouter/openai/gpt-6.2-sol", "minimal") == "minimal"
    assert (
        normalize_reasoning_for_model("openai/gpt-6.2-sol", "minimal", provider="openrouter")
        == "minimal"
    )
    assert normalize_reasoning_for_model("ollama/gpt-6.2-local", "minimal") == "minimal"


@pytest.mark.parametrize("provider_cls", [OpenAIProvider, OpenAICodexProvider])
def test_sdk_profiles_support_gpt6_tools_and_disable_none_on_62(provider_cls) -> None:
    luna = provider_cls.model_profile("gpt-6-luna")
    assert luna is not None
    assert luna.get("supports_tools", True) is True
    assert luna.get("supports_json_schema_output") is True
    assert luna.get("openai_supports_reasoning_effort_none") is True

    for slug in ("gpt-6.2-sol", "gpt-6.2-astra"):
        profile = provider_cls.model_profile(slug)
        assert profile is not None
        assert profile.get("supports_tools", True) is True
        assert profile.get("supports_json_schema_output") is True
        assert profile.get("thinking_always_enabled") is True
        assert profile.get("openai_supports_reasoning_effort_none") is False
        assert profile.get("openai_supports_minimal_reasoning_effort") is False
        efforts = profile.get("openai_reasoning_efforts")
        assert efforts is not None
        assert "none" not in efforts
        assert "minimal" not in efforts
        assert "low" in efforts


@pytest.mark.parametrize("provider", ["openai", "openai-codex"])
@pytest.mark.parametrize("model", OPENAI_MODELS)
def test_build_model_profiles_for_new_models(provider: str, model: str) -> None:
    built = build_model(_connection(provider, model), max_retries=0)
    profile = built.profile
    assert profile.get("supports_tools") is True
    assert profile.get("supports_json_schema_output") is True
    if is_gpt_6_2_model(model, provider=provider):
        assert profile.get("openai_supports_reasoning_effort_none") is False
        assert profile.get("thinking_always_enabled") is True
    else:
        assert profile.get("openai_supports_reasoning_effort_none") is True


@pytest.mark.parametrize("provider", ["openai", "openai-codex"])
@pytest.mark.parametrize("model", OPENAI_MODELS)
def test_completion_and_check_connection_use_valid_reasoning_settings(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model: str,
) -> None:
    captured_bodies: list[dict[str, Any]] = []
    os.environ.pop("OPENAI_API_KEY", None)

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode())
        captured_bodies.append(body)
        if body.get("tools") and len(captured_bodies) == 1:
            payload = _sse_tool_call_response(model, "lookup_quote", {"symbol": "MSFT"})
        elif len(captured_bodies) == 2:
            payload = _sse_text_response(model, '{"ok": true}')
        else:
            payload = _sse_text_response(model, "OK")
        return httpx2.Response(200, content=payload, headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(llm_model_module, "_base_transport", lambda: httpx2.MockTransport(handler))
    expected_effort = "low" if is_gpt_6_2_model(model, provider=provider) else "none"
    tools = [
        {
            "name": "lookup_quote",
            "description": "Look up a quote.",
            "parameters": {
                "type": "object",
                "properties": {"symbol": {"type": "string"}},
                "required": ["symbol"],
                "additionalProperties": False,
            },
        }
    ]
    schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
        "additionalProperties": False,
    }

    async def run_all() -> tuple[dict, dict]:
        first = await request_completion(
            _connection(provider, model),
            system="Call lookup_quote.",
            messages=[{"role": "user", "content": "Check MSFT"}],
            tools=tools,
            tool_choice="required",
            max_tokens=64,
            max_retries=0,
        )
        tool_part = next(part for part in first["message"]["content"] if part["type"] == "toolCall")
        second = await request_completion(
            _connection(provider, model),
            system="Return JSON",
            messages=[
                {"role": "user", "content": "Check MSFT"},
                first["message"],
                {
                    "role": "toolResult",
                    "toolCallId": tool_part["id"],
                    "toolName": "lookup_quote",
                    "content": '{"symbol": "MSFT", "price": 400}',
                },
            ],
            tools=tools,
            schema=schema,
            max_tokens=64,
            max_retries=0,
        )
        await check_connection(_connection(provider, model))
        return first, second

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        first_reply, second_reply = asyncio.run(run_all())

    temperature_warnings = [item for item in caught if "temperature" in str(item.message).lower()]
    assert temperature_warnings == []
    assert first_reply["message"]["stopReason"] == "toolUse"
    assert json.loads(second_reply["text"]) == {"ok": True}
    assert len(captured_bodies) == 3

    for body in captured_bodies:
        assert body["model"] == model
        assert body["stream"] is True
        assert body["reasoning"]["effort"] == expected_effort
        if is_gpt_6_2_model(model, provider=provider):
            assert body["reasoning"]["effort"] not in {"none", "minimal"}
            assert "temperature" not in body

    continuation_types = [item.get("type") for item in captured_bodies[1]["input"]]
    assert "function_call" in continuation_types
    assert "function_call_output" in continuation_types


@pytest.mark.parametrize("provider", ["openai", "openai-codex"])
@pytest.mark.parametrize("model", OPENAI_MODELS)
def test_offline_agent_strict_tools_continuation_and_streaming(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model: str,
) -> None:
    captured_bodies: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode())
        captured_bodies.append(body)
        if len(captured_bodies) == 1:
            payload = _sse_tool_call_response(model, "lookup_quote", {"symbol": "MSFT"})
        else:
            payload = _sse_text_response(model, "MSFT price is $400.")
        return httpx2.Response(200, content=payload, headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(llm_model_module, "_base_transport", lambda: httpx2.MockTransport(handler))
    os.environ.pop("OPENAI_API_KEY", None)

    agent = Agent(output_type=str, instructions="Use tools when helpful.")

    @agent.tool_plain(strict=True)
    def lookup_quote(symbol: str) -> str:
        """Return a synthetic quote."""
        return json.dumps({"symbol": symbol, "price": 400})

    async def run_stream_roundtrip() -> tuple[list[str], str]:
        built = build_model(_connection(provider, model), max_retries=0)
        settings = {
            "thinking": (
                normalize_reasoning_for_model(model, "none", provider=provider)
                if is_gpt_6_2_model(model, provider=provider)
                else False
            )
        }
        async with (
            built,
            agent.run_stream(
                "Check MSFT",
                model=built,
                model_settings=settings,
            ) as result,
        ):
            deltas = [chunk async for chunk in result.stream_text(delta=True)]
            full = await result.get_output()
        return deltas, full

    deltas, final_text = asyncio.run(run_stream_roundtrip())
    assert deltas == ["MSFT price is $400."]
    assert final_text == "MSFT price is $400."
    assert len(captured_bodies) == 2

    first_turn, continuation = captured_bodies
    assert first_turn["stream"] is True
    assert len(first_turn["tools"]) == 1
    assert first_turn["tools"][0]["name"] == "lookup_quote"
    assert first_turn["tools"][0]["strict"] is True
    expected_effort = "low" if is_gpt_6_2_model(model, provider=provider) else "none"
    assert first_turn["reasoning"]["effort"] == expected_effort

    input_types = [item.get("type") for item in continuation["input"]]
    assert "function_call" in input_types
    assert "function_call_output" in input_types
    assert continuation["reasoning"]["effort"] == expected_effort


def test_function_model_streaming_and_tool_continuation() -> None:
    async def scripted(messages, _info: AgentInfo):
        has_tool_return = any(
            isinstance(part, ToolReturnPart)
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
        )
        if not has_tool_return:
            yield {0: DeltaToolCall(name="lookup_quote", json_args=json.dumps({"symbol": "MSFT"}))}
            return
        yield "Done "
        yield "MSFT"

    agent = Agent(output_type=str)

    @agent.tool_plain(strict=True)
    def lookup_quote(symbol: str) -> str:
        return json.dumps({"symbol": symbol, "price": 400})

    async def run() -> str:
        async with agent.run_stream(
            "Check MSFT", model=FunctionModel(stream_function=scripted)
        ) as res:
            return await res.get_output()

    assert asyncio.run(run()) == "Done MSFT"


def _sse_reasoning_tool_call_response(
    model: str,
    *,
    reasoning_id: str,
    encrypted_content: str,
    call_id: str,
    item_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    summary_text: str | None = None,
) -> bytes:
    args_json = json.dumps(arguments)
    summary_payload = (
        [{"type": "summary_text", "text": summary_text}] if summary_text is not None else []
    )
    reasoning_added = {
        "id": reasoning_id,
        "type": "reasoning",
        "summary": [],
        "encrypted_content": encrypted_content,
    }
    reasoning_done = {
        "id": reasoning_id,
        "type": "reasoning",
        "summary": summary_payload,
        "encrypted_content": encrypted_content,
    }
    events: list[dict[str, Any]] = [
        {
            "type": "response.created",
            "response": {
                "id": "resp_reason_tool_1",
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
            "item": reasoning_added,
            "sequence_number": 1,
        },
    ]
    seq = 2
    if summary_text is not None:
        events.extend(
            [
                {
                    "type": "response.reasoning_summary_part.added",
                    "item_id": reasoning_id,
                    "output_index": 0,
                    "summary_index": 0,
                    "part": {"type": "summary_text", "text": ""},
                    "sequence_number": seq,
                },
                {
                    "type": "response.reasoning_summary_text.delta",
                    "item_id": reasoning_id,
                    "output_index": 0,
                    "summary_index": 0,
                    "delta": summary_text,
                    "sequence_number": seq + 1,
                },
                {
                    "type": "response.reasoning_summary_part.done",
                    "item_id": reasoning_id,
                    "output_index": 0,
                    "summary_index": 0,
                    "part": {"type": "summary_text", "text": summary_text},
                    "sequence_number": seq + 2,
                },
            ]
        )
        seq += 3
    events.extend(
        [
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": reasoning_done,
                "sequence_number": seq,
            },
            {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {
                    "id": item_id,
                    "type": "function_call",
                    "call_id": call_id,
                    "name": tool_name,
                    "arguments": "",
                    "status": "in_progress",
                },
                "sequence_number": seq + 1,
            },
            {
                "type": "response.function_call_arguments.delta",
                "item_id": item_id,
                "output_index": 1,
                "delta": args_json,
                "sequence_number": seq + 2,
            },
            {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {
                    "id": item_id,
                    "type": "function_call",
                    "call_id": call_id,
                    "name": tool_name,
                    "arguments": args_json,
                    "status": "completed",
                },
                "sequence_number": seq + 3,
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_reason_tool_1",
                    "object": "response",
                    "created_at": 1,
                    "status": "completed",
                    "model": model,
                    "output": [
                        reasoning_done,
                        {
                            "id": item_id,
                            "type": "function_call",
                            "call_id": call_id,
                            "name": tool_name,
                            "arguments": args_json,
                            "status": "completed",
                        },
                    ],
                    "incomplete_details": None,
                    "usage": {
                        "input_tokens": 12,
                        "input_tokens_details": {"cached_tokens": 0},
                        "output_tokens": 11,
                        "output_tokens_details": {"reasoning_tokens": 4},
                        "total_tokens": 23,
                    },
                },
                "sequence_number": seq + 4,
            },
        ]
    )
    return _sse(events)


@pytest.mark.parametrize("provider", ["openai", "openai-codex"])
@pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-6.2-astra"])
@pytest.mark.parametrize("summary_text", [None, "Look up the company ticker first."])
def test_synthesis_continuation_replays_original_encrypted_reasoning_before_tool_call(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model: str,
    summary_text: str | None,
) -> None:
    captured_bodies: list[dict[str, Any]] = []
    os.environ.pop("OPENAI_API_KEY", None)
    reasoning_id = f"rs_{provider}_{model}".replace("-", "_")
    encrypted_content = f"enc_{provider}_{model}_ciphertext"
    call_id = "call_entity_42"
    item_id = "fc_entity_42"

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode())
        captured_bodies.append(body)
        if len(captured_bodies) == 1:
            payload = _sse_reasoning_tool_call_response(
                model,
                reasoning_id=reasoning_id,
                encrypted_content=encrypted_content,
                call_id=call_id,
                item_id=item_id,
                tool_name="websearch",
                arguments={"query": "Alphabet ticker"},
                summary_text=summary_text,
            )
        else:
            payload = _sse_text_response(model, '{"resolved": true}')
        return httpx2.Response(200, content=payload, headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(llm_model_module, "_base_transport", lambda: httpx2.MockTransport(handler))
    tools = [
        {
            "name": "websearch",
            "description": "Search company identity.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
                "additionalProperties": False,
            },
        }
    ]

    async def roundtrip() -> tuple[dict[str, Any], dict[str, Any]]:
        first = await request_completion(
            _connection(provider, model),
            system="Resolve the company ticker.",
            messages=[{"role": "user", "content": "Google"}],
            tools=tools,
            tool_choice="required",
            max_tokens=128,
            max_retries=0,
        )
        tool_part = next(p for p in first["message"]["content"] if p["type"] == "toolCall")
        second = await request_completion(
            _connection(provider, model),
            system="Resolve the company ticker.",
            messages=[
                {"role": "user", "content": "Google"},
                first["message"],
                {
                    "role": "toolResult",
                    "toolCallId": tool_part["id"],
                    "toolName": "websearch",
                    "content": "Alphabet Inc. GOOGL",
                },
            ],
            tools=tools,
            tool_choice="none",
            json_output=True,
            max_tokens=128,
            max_retries=0,
        )
        return first, second

    first_reply, second_reply = asyncio.run(roundtrip())
    assert json.loads(second_reply["text"]) == {"resolved": True}
    assert len(captured_bodies) == 2

    first_body, second_body = captured_bodies
    assert first_body["store"] is False
    assert "reasoning.encrypted_content" in first_body.get("include", [])

    thinking_part = next(p for p in first_reply["message"]["content"] if p["type"] == "thinking")
    assert thinking_part["id"] == reasoning_id
    assert thinking_part["thinkingSignature"] == encrypted_content
    assert thinking_part["provider"] == provider

    replay_input = second_body["input"]
    reasoning_indices = [
        i for i, item in enumerate(replay_input) if item.get("type") == "reasoning"
    ]
    call_indices = [i for i, item in enumerate(replay_input) if item.get("type") == "function_call"]
    output_indices = [
        i for i, item in enumerate(replay_input) if item.get("type") == "function_call_output"
    ]
    assert len(reasoning_indices) == 1
    assert len(call_indices) == 1
    assert len(output_indices) == 1
    r_idx, c_idx, o_idx = reasoning_indices[0], call_indices[0], output_indices[0]
    assert r_idx < c_idx < o_idx

    replayed_reasoning = replay_input[r_idx]
    assert replayed_reasoning["id"] == reasoning_id
    assert replayed_reasoning["encrypted_content"] == encrypted_content
    assert replay_input[c_idx]["call_id"] == call_id
    assert replay_input[o_idx]["call_id"] == call_id


def test_local_prefix_alias_is_not_treated_as_gpt_6_2() -> None:
    assert not is_gpt_6_2_model("gpt-6.2-local")
    assert not is_gpt_6_2_model("ollama/gpt-6.2-local")
    assert not is_gpt_6_2_model("ollama/gpt-6.2-sol")
    assert not is_gpt_6_2_model("openai/gpt-6.2-sol", provider="openrouter")
    assert normalize_reasoning_for_model("gpt-6.2-local", "minimal") == "minimal"
    assert normalize_reasoning_for_model("ollama/gpt-6.2-local", "minimal") == "minimal"


def test_foreign_provider_thinking_origin_is_preserved_and_not_replayed_as_openai(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_bodies: list[dict[str, Any]] = []
    os.environ.pop("OPENAI_API_KEY", None)

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured_bodies.append(json.loads(request.content.decode()))
        return httpx2.Response(
            200,
            content=_sse_text_response("gpt-6.2-sol", "Done"),
            headers={"content-type": "text/event-stream"},
        )

    monkeypatch.setattr(llm_model_module, "_base_transport", lambda: httpx2.MockTransport(handler))
    foreign_assistant_msg = {
        "role": "assistant",
        "provider": "anthropic",
        "model": "claude-sonnet-5",
        "content": [
            {
                "type": "thinking",
                "id": "rs_foreign_1",
                "thinking": "Anthropic thought",
                "thinkingSignature": "anth_sig_secret",
                "provider": "anthropic",
            },
            {"type": "text", "text": "Initial answer"},
        ],
    }
    asyncio.run(
        request_completion(
            _connection("openai", "gpt-6.2-sol"),
            messages=[
                {"role": "user", "content": "Hello"},
                foreign_assistant_msg,
                {"role": "user", "content": "Follow up"},
            ],
            max_tokens=64,
            max_retries=0,
        )
    )
    assert len(captured_bodies) == 1
    reasoning_items = [
        item for item in captured_bodies[0]["input"] if item.get("type") == "reasoning"
    ]
    assert reasoning_items == []


def test_llm_init_has_single_unoverwritten_all_declaration() -> None:
    import ast

    import trading_max.llm as llm_pkg

    init_path = Path(__file__).resolve().parents[2] / "src" / "trading_max" / "llm" / "__init__.py"
    tree = ast.parse(init_path.read_text())
    all_assignments = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets)
    ]
    assert len(all_assignments) == 1
    assert set(llm_pkg.__all__) == {
        "LOCAL_PROVIDERS",
        "REMOTE_BASE_URLS",
        "ModelConnection",
        "ProviderError",
        "build_model",
        "check_connection",
    }


@pytest.mark.parametrize("provider", ["openrouter", "deepseek"])
def test_only_callers_that_ask_require_a_chat_stream_finish_reason(provider: str) -> None:
    connection = _connection(provider, "synthetic-model")
    default = build_model(connection)
    strict = build_model(connection, require_finish_reason=True)
    assert not default.profile.get("openai_chat_streaming_requires_finish_reason", False)
    assert strict.profile["openai_chat_streaming_requires_finish_reason"] is True


@pytest.mark.parametrize("provider", ["openai", "openai-codex"])
@pytest.mark.parametrize("status", [429, 503])
def test_metered_stream_retry_counts_wire_requests(monkeypatch, tmp_path, provider, status):
    model = "gpt-6-luna"
    db = SqliteDatabase(tmp_path / "trading_max.db")
    connection = replace(_connection(provider, model), database=db)
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) < 3:
            return httpx2.Response(status, headers={"retry-after": "0.01"})
        return httpx2.Response(
            200,
            content=_sse_text_response(model, "OK"),
            headers={"content-type": "text/event-stream"},
        )

    monkeypatch.setattr(llm_model_module, "_base_transport", lambda: httpx2.MockTransport(handler))
    messages = [{"role": "user", "content": "Reply OK"}]
    asyncio.run(request_completion(connection, messages=messages, max_tokens=100))
    with db.read() as conn:
        rows = conn.execute(
            "SELECT input_tokens,output_tokens,cost_nano_usd FROM model_requests ORDER BY request_id"
        ).fetchall()
    assert len(calls) == 3
    cost = 4200 if provider == "openai" else 0
    assert list(map(tuple, rows)) == [(0, 0, 0)] * 2 + [(12, 6, cost)]
    db.close()


def test_cancelled_or_unpriced_attempt(monkeypatch, tmp_path):
    db = SqliteDatabase(tmp_path / "trading_max.db")
    connection = replace(_connection("openai", "gpt-6-luna"), database=db)
    calls = []

    async def cancel(request):
        calls.append(request.url.path)
        raise asyncio.CancelledError()

    monkeypatch.setattr(llm_model_module, "_base_transport", lambda: httpx2.MockTransport(cancel))
    with pytest.raises(ProviderError, match="model_price_unknown"):
        asyncio.run(check_connection(replace(connection, model="unknown")))
    assert not calls
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(check_connection(connection))
    assert len(calls) == 1
    with db.read() as conn:
        row = conn.execute("SELECT * FROM model_requests").fetchone()
        assert row["cost_nano_usd"] > 0 and row["input_tokens"] is None
    db.close()
