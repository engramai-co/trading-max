from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from trading_max_api.provider_runtime import ProviderRuntimeError
from trading_max_api.security_entity_resolution import (
    WEB_SEARCH_MCP_URL,
    OpenCodeWebSearchResolver,
)


@pytest.mark.parametrize(
    ("provider_name", "model", "choice"),
    [
        *(
            (name, "saved-model", "required")
            for name in ("opencode", "deepseek", "openai-codex", "openai", "anthropic", "google")
        ),
        ("anthropic", "claude-fable-5-1", "auto"),
    ],
)
def test_resolver_runs_one_websearch_tool_call(provider_name: str, model: str, choice: str) -> None:
    web_requests = []
    model_calls = []

    def handler(request):
        web_requests.append(request)
        assert str(request.url) == WEB_SEARCH_MCP_URL
        body = json.loads(request.content)
        assert body["params"]["arguments"]["query"] == "Google parent ticker"
        return httpx.Response(
            200,
            json={
                "result": {
                    "content": [
                        {"type": "text", "text": "Alphabet GOOGL and GOOG https://abc.xyz/"}
                    ]
                }
            },
        )

    def complete(**kwargs):
        model_calls.append(kwargs)
        assert "official English legal issuer name only" in kwargs["system"]
        if len(model_calls) == 1:
            assert kwargs["tool_choice"] == choice
            assert kwargs["tools"][0]["name"] == "websearch"
            return {
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "toolCall",
                            "id": "call_1",
                            "name": "websearch",
                            "arguments": {"query": "Google parent ticker"},
                        }
                    ],
                }
            }
        assert kwargs["tool_choice"] == "none"
        assert kwargs["messages"][-1]["role"] == "toolResult"
        assert kwargs["messages"][-1]["toolCallId"] == "call_1"
        assert "Alphabet" in kwargs["messages"][-1]["content"][0]["text"]
        return {
            "text": json.dumps(
                {
                    "resolved": True,
                    "companyName": "Alphabet Inc.",
                    "searchQueries": ["GOOGL", "GOOG"],
                    "evidenceUrls": ["https://abc.xyz/investor/"],
                }
            ),
            "message": {"model": model},
        }

    provider = SimpleNamespace(name=provider_name, fake=False, model=model, complete=complete)
    resolver = OpenCodeWebSearchResolver(
        lambda _: provider, http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = resolver.resolve("google")
    assert result.company_name == "Alphabet Inc."
    assert result.search_queries == ("GOOGL", "GOOG")
    assert result.provider_model == model
    assert len(model_calls) == 2 and len(web_requests) == 1


@pytest.mark.parametrize(
    "calls",
    [
        [],
        [
            {"type": "toolCall", "id": "1", "name": "websearch", "arguments": {"query": "one"}},
            {"type": "toolCall", "id": "2", "name": "websearch", "arguments": {"query": "two"}},
        ],
    ],
)
def test_resolver_does_not_expand_the_tool_loop(calls):
    provider = SimpleNamespace(
        name="deepseek",
        fake=False,
        model="saved-model",
        complete=lambda **kwargs: {"message": {"content": calls}},
    )
    assert OpenCodeWebSearchResolver(lambda _: provider).resolve("google") is None


def test_opencode_resolver_is_optional_when_provider_is_unavailable() -> None:
    resolver = OpenCodeWebSearchResolver(
        lambda _: (_ for _ in ()).throw(
            ProviderRuntimeError("provider_not_configured", "not configured")
        )
    )

    assert resolver.resolve("google") is None


@pytest.mark.parametrize("provider", ["openai", "openai-codex"])
@pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-6.2-astra"])
def test_resolver_replays_encrypted_reasoning_with_matching_call_id_for_62(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model: str,
) -> None:
    import httpx2
    from pydantic_ai.providers.openai_codex import OpenAICodexCredentials
    from trading_max.llm import REMOTE_BASE_URLS
    from trading_max.llm import model as llm_model_module
    from trading_max.synthesis.providers.model import ModelProvider

    class _CodexCreds:
        async def load(self) -> OpenAICodexCredentials:
            return OpenAICodexCredentials(
                access_token="synthetic-access",
                refresh_token="synthetic-refresh",
                account_id="synthetic-account",
            )

        async def save(self, _creds: OpenAICodexCredentials) -> None:
            raise AssertionError("must not refresh synthetic credentials")

    def sse(events: list[dict]) -> bytes:
        return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()

    captured: list[dict] = []
    reasoning_id = "rs_websearch_1"
    ciphertext = "enc_websearch_cipher"
    call_id = "call_ws_1"
    args_json = json.dumps({"query": "Alphabet ticker"})
    final_json = json.dumps(
        {
            "resolved": True,
            "companyName": "Alphabet Inc.",
            "searchQueries": ["GOOGL"],
            "evidenceUrls": ["https://abc.xyz/"],
        }
    )

    def llm_handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode())
        captured.append(body)
        if len(captured) == 1:
            events = [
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
                        "id": reasoning_id,
                        "type": "reasoning",
                        "summary": [],
                        "encrypted_content": ciphertext,
                    },
                    "sequence_number": 1,
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": reasoning_id,
                        "type": "reasoning",
                        "summary": [],
                        "encrypted_content": ciphertext,
                    },
                    "sequence_number": 2,
                },
                {
                    "type": "response.output_item.added",
                    "output_index": 1,
                    "item": {
                        "id": "fc_ws_1",
                        "type": "function_call",
                        "call_id": call_id,
                        "name": "websearch",
                        "arguments": "",
                        "status": "in_progress",
                    },
                    "sequence_number": 3,
                },
                {
                    "type": "response.function_call_arguments.delta",
                    "item_id": "fc_ws_1",
                    "output_index": 1,
                    "delta": args_json,
                    "sequence_number": 4,
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 1,
                    "item": {
                        "id": "fc_ws_1",
                        "type": "function_call",
                        "call_id": call_id,
                        "name": "websearch",
                        "arguments": args_json,
                        "status": "completed",
                    },
                    "sequence_number": 5,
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
                                "id": reasoning_id,
                                "type": "reasoning",
                                "summary": [],
                                "encrypted_content": ciphertext,
                            },
                            {
                                "id": "fc_ws_1",
                                "type": "function_call",
                                "call_id": call_id,
                                "name": "websearch",
                                "arguments": args_json,
                                "status": "completed",
                            },
                        ],
                        "incomplete_details": None,
                        "usage": {
                            "input_tokens": 10,
                            "input_tokens_details": {"cached_tokens": 0},
                            "output_tokens": 8,
                            "output_tokens_details": {"reasoning_tokens": 2},
                            "total_tokens": 18,
                        },
                    },
                    "sequence_number": 6,
                },
            ]
        else:
            events = [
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
                    "type": "response.output_text.delta",
                    "item_id": "msg_1",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": final_json,
                    "sequence_number": 2,
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": final_json, "annotations": []}],
                    },
                    "sequence_number": 3,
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
                                "content": [
                                    {"type": "output_text", "text": final_json, "annotations": []}
                                ],
                            }
                        ],
                        "incomplete_details": None,
                        "usage": {
                            "input_tokens": 18,
                            "input_tokens_details": {"cached_tokens": 0},
                            "output_tokens": 6,
                            "output_tokens_details": {"reasoning_tokens": 0},
                            "total_tokens": 24,
                        },
                    },
                    "sequence_number": 4,
                },
            ]
        return httpx2.Response(
            200, content=sse(events), headers={"content-type": "text/event-stream"}
        )

    def mcp_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"result": {"content": [{"type": "text", "text": "Alphabet Inc. GOOGL"}]}},
        )

    monkeypatch.setattr(
        llm_model_module, "_base_transport", lambda: httpx2.MockTransport(llm_handler)
    )
    model_provider = ModelProvider(
        api_key=None if provider == "openai-codex" else "synthetic-secret",
        model=model,
        provider_name=provider,
        base_url=REMOTE_BASE_URLS[provider],
        codex_credentials=_CodexCreds() if provider == "openai-codex" else None,
        max_attempts=1,
    )
    resolver = OpenCodeWebSearchResolver(
        lambda _: model_provider,
        http_client=httpx.Client(transport=httpx.MockTransport(mcp_handler)),
    )
    resolved = resolver.resolve("google")
    assert resolved is not None
    assert resolved.company_name == "Alphabet Inc."
    assert resolved.search_queries == ("GOOGL",)
    assert len(captured) == 2

    replay_input = captured[1]["input"]
    r_idx = next(i for i, item in enumerate(replay_input) if item.get("type") == "reasoning")
    c_idx = next(i for i, item in enumerate(replay_input) if item.get("type") == "function_call")
    o_idx = next(
        i for i, item in enumerate(replay_input) if item.get("type") == "function_call_output"
    )
    assert r_idx < c_idx < o_idx
    assert replay_input[r_idx]["id"] == reasoning_id
    assert replay_input[r_idx]["encrypted_content"] == ciphertext
    assert replay_input[c_idx]["call_id"] == call_id
    assert replay_input[o_idx]["call_id"] == call_id


def test_resolver_shares_single_minute_turn_and_checks_concurrency_on_second_call(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta
    from unittest.mock import Mock

    import httpx2
    from trading_max.infrastructure import SqliteDatabase
    from trading_max.llm import REMOTE_BASE_URLS, spend
    from trading_max.llm import model as llm_model_module
    from trading_max.llm.spend import RATE_WINDOW_SECONDS, acquire_turn, release_turn
    from trading_max.synthesis.providers.model import ModelProvider

    now = [datetime(2026, 12, 17, 12, 0, tzinfo=UTC)]
    clock = Mock()
    clock.now.side_effect = lambda zone: now[0].astimezone(zone)
    monkeypatch.setattr(spend, "datetime", clock)

    def sse(events: list[dict]) -> bytes:
        return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()

    args_json = json.dumps({"query": "Alphabet ticker"})
    final_json = json.dumps(
        {
            "resolved": True,
            "companyName": "Alphabet Inc.",
            "searchQueries": ["GOOGL"],
            "evidenceUrls": ["https://abc.xyz/"],
        }
    )
    llm_calls = 0
    web_calls = 0
    on_web = [None]

    def llm_handler(_request: httpx2.Request) -> httpx2.Response:
        nonlocal llm_calls
        llm_calls += 1
        if llm_calls % 2 == 1:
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
                        "id": "fc_1",
                        "type": "function_call",
                        "call_id": "call_1",
                        "name": "websearch",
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
                        "name": "websearch",
                        "arguments": args_json,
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
                        "model": "gpt-6-luna",
                        "output": [
                            {
                                "id": "fc_1",
                                "type": "function_call",
                                "call_id": "call_1",
                                "name": "websearch",
                                "arguments": args_json,
                                "status": "completed",
                            }
                        ],
                        "incomplete_details": None,
                        "usage": {
                            "input_tokens": 10,
                            "input_tokens_details": {"cached_tokens": 0},
                            "output_tokens": 6,
                            "output_tokens_details": {"reasoning_tokens": 0},
                            "total_tokens": 16,
                        },
                    },
                    "sequence_number": 4,
                },
            ]
        else:
            events = [
                {
                    "type": "response.created",
                    "response": {
                        "id": "resp_2",
                        "object": "response",
                        "created_at": 2,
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
                    "type": "response.output_text.delta",
                    "item_id": "msg_1",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": final_json,
                    "sequence_number": 2,
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": final_json, "annotations": []}],
                    },
                    "sequence_number": 3,
                },
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_2",
                        "object": "response",
                        "created_at": 2,
                        "status": "completed",
                        "model": "gpt-6-luna",
                        "output": [
                            {
                                "id": "msg_1",
                                "type": "message",
                                "role": "assistant",
                                "status": "completed",
                                "content": [
                                    {"type": "output_text", "text": final_json, "annotations": []}
                                ],
                            }
                        ],
                        "incomplete_details": None,
                        "usage": {
                            "input_tokens": 14,
                            "input_tokens_details": {"cached_tokens": 0},
                            "output_tokens": 6,
                            "output_tokens_details": {"reasoning_tokens": 0},
                            "total_tokens": 20,
                        },
                    },
                    "sequence_number": 4,
                },
            ]
        return httpx2.Response(
            200, content=sse(events), headers={"content-type": "text/event-stream"}
        )

    def mcp_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal web_calls
        web_calls += 1
        if on_web[0] is not None:
            on_web[0]()
        return httpx.Response(
            200,
            json={"result": {"content": [{"type": "text", "text": "Alphabet Inc. GOOGL"}]}},
        )

    monkeypatch.setattr(
        llm_model_module, "_base_transport", lambda: httpx2.MockTransport(llm_handler)
    )
    db = SqliteDatabase(tmp_path / "trading_max.db")
    provider = ModelProvider(
        api_key="synthetic-secret",
        model="gpt-6-luna",
        provider_name="openai",
        base_url=REMOTE_BASE_URLS["openai"],
        max_attempts=1,
    )
    provider.connection = replace(provider.connection, database=db)
    resolver = OpenCodeWebSearchResolver(
        lambda _: provider,
        http_client=httpx.Client(transport=httpx.MockTransport(mcp_handler)),
    )

    for _ in range(5):
        release_turn(db, acquire_turn(db, "openai"))
    resolved = resolver.resolve("google")
    assert resolved is not None and resolved.search_queries == ("GOOGL",)
    assert llm_calls == 2 and web_calls == 1
    with db.read() as conn:
        recent = conn.execute(
            "SELECT count(*) FROM model_turns WHERE started_at > ?",
            (now[0].timestamp() - RATE_WINDOW_SECONDS,),
        ).fetchone()[0]
        assert recent == 6

    assert resolver.resolve("google") is None
    assert llm_calls == 2 and web_calls == 1

    now[0] += timedelta(seconds=RATE_WINDOW_SECONDS + 1)
    held: list[int] = []
    on_web[0] = lambda: held.extend(acquire_turn(db, "openai") for _ in range(2))
    assert resolver.resolve("google") is None
    assert llm_calls == 3 and web_calls == 2
    for tid in held:
        release_turn(db, tid)
    db.close()
