"""Offline Claude request preparation with the complete assistant tool catalog."""

import json

import httpx2
import pytest
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.usage import RunUsage
from trading_max.llm import ModelConnection, ProviderError, build_model
from trading_max_api.agent import intent, probe
from trading_max_api.agent.deps import AssistantDeps
from trading_max_api.agent.manuals import manual_capabilities
from trading_max_api.agent.runtime import build_assistant_agent, run_settings
from trading_max_api.agent.tools import build_assistant_toolset
from trading_max_api.llm_routing import PROVIDER_REGISTRY

ANTHROPIC = PROVIDER_REGISTRY["anthropic"]


def _connection(model=ANTHROPIC.default_model):
    return ModelConnection(
        provider="anthropic", model=model, base_url=ANTHROPIC.base_url, api_key="synthetic-secret"
    )


@pytest.fixture
def requests(monkeypatch):
    sent = []

    def respond(request):
        body = json.loads(request.content)
        sent.append(body)
        message = {
            "id": "msg_synthetic",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": [],
            "usage": {"input_tokens": 10, "output_tokens": 1},
        }
        if not body.get("stream"):
            if len(sent) == 1:
                call = {
                    "type": "tool_use",
                    "id": "check",
                    "name": "connection_check",
                    "input": {"value": "ok"},
                }
                return httpx2.Response(
                    200, json=dict(message, content=[call], stop_reason="tool_use")
                )
            return httpx2.Response(
                200,
                json=dict(
                    message, content=[{"type": "text", "text": "ok"}], stop_reason="end_turn"
                ),
            )
        events = [
            {"type": "message_start", "message": message},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Hi!"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 1},
            },
            {"type": "message_stop"},
        ]
        stream = "".join(
            f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
        )
        return httpx2.Response(200, text=stream, headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(
        "trading_max.llm.model._base_transport", lambda: httpx2.MockTransport(respond)
    )
    return sent


@pytest.mark.anyio
@pytest.mark.parametrize("model_id", ANTHROPIC.models)
async def test_claude_streams_greeting_with_full_chat_tools(requests, model_id):
    agent = build_assistant_agent([build_assistant_toolset()])
    async with (
        build_model(_connection(model_id)) as model,
        agent.run_stream(
            "Hi",
            model=model,
            model_settings=run_settings(None),
            deps=AssistantDeps(manifest=None, allowed_scopes=frozenset(), store=None),
            capabilities=manual_capabilities(),
        ) as response,
    ):
        assert await response.get_output() == "Hi!"
    (body,) = requests
    assert body["model"] == model_id
    tools = {tool["name"]: tool for tool in body["tools"]}
    assert set(tools) == {*intent._INTENTS, "load_capability"}
    assert {name for name, tool in tools.items() if tool.get("strict")} == {
        "read_portfolio",
        "read_performance",
    }
    assert "scope" in tools["read_decisions"]["input_schema"]["properties"]


@pytest.mark.anyio
async def test_claude_keeps_argument_and_account_checks(requests):
    registry = build_assistant_toolset()
    async with build_model(_connection()) as model:
        ctx = RunContext(
            deps=AssistantDeps(manifest=None, allowed_scopes=frozenset({"invest"}), store=None),
            model=model,
            usage=RunUsage(),
            max_retries=1,
        )
        tool = (await registry.get_tools(ctx))["read_decisions"]
        with pytest.raises(ModelRetry, match="tool_invalid_arguments"):
            tool.args_validator.validate_python({"view": "recent", "scope": "invalid"})
        denied = tool.args_validator.validate_python({"view": "recent", "scope": "isa"})
        with pytest.raises(ModelRetry, match="tool_scope_denied"):
            await registry.call_tool("read_decisions", denied, ctx, tool)
    assert not requests


@pytest.mark.anyio
async def test_claude_probe_sends_only_the_connection_check(requests):
    await probe.check_assistant_connection(_connection())
    assert [[tool["name"] for tool in body["tools"]] for body in requests] == [
        ["connection_check"],
        ["connection_check"],
    ]


@pytest.mark.anyio
async def test_claude_probe_rejects_oversized_chat_before_transport(requests, monkeypatch):
    original = intent.intent_tools

    def oversized(*args):
        tools = original(*args)
        schema = tools["read_portfolio"].tool_def.parameters_json_schema
        schema["properties"].update({f"extra_{i}": {"type": "string"} for i in range(25)})
        return tools

    monkeypatch.setattr(intent, "intent_tools", oversized)
    with pytest.raises(ProviderError) as error:
        await probe.check_assistant_connection(_connection())
    assert error.value.code == "provider_model_rejected"
    assert not requests
