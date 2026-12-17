"""Layer 2 integration tests: real llm/model.py + Pydantic AI over loopback HTTP/SSE stub."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from trading_max.llm import ModelConnection
from trading_max.llm import build_model as real_build_model
from trading_max_api import app as app_module
from trading_max_api.agent import tools as agent_tools
from trading_max_api.credentials import secret_fingerprint
from trading_max_api.models import AssistantPreferencesUpdate

from tools.assistant_eval_fixture import PUBLISHED_AT
from tools.assistant_fixture import publication

from .gaps import KnownProductionDefect
from .harness import SYNTHETIC_LOCAL_MODEL, SYNTHETIC_PROVIDER_KEY, MaxAIHarness
from .openai_stub import (
    CapturedStubRequest,
    LocalOpenAIStub,
    StubDynamicResponse,
    StubHttpError,
    StubTextStream,
    StubToolCall,
    StubToolCallsStream,
)
from .scripted_model import Gate


def _tool_names(request: CapturedStubRequest) -> list[str]:
    tools = request.json_body.get("tools") or []
    return [item["function"]["name"] for item in tools if item.get("type") == "function"]


def _latest_tool_message_payload(request: CapturedStubRequest) -> dict[str, Any]:
    messages = request.json_body.get("messages") or []
    tool_messages = [msg for msg in messages if msg.get("role") == "tool"]
    assert tool_messages, f"Expected role=tool message in outbound request, got {messages!r}"
    content = tool_messages[-1]["content"]
    return json.loads(content) if isinstance(content, str) else content


def _slot_id(payload: dict[str, Any], field: str, scope: str | None = None) -> str:
    for entry in payload.get("fact_slots", ()):
        if entry.get("field") == field and (scope is None or entry.get("scope") == scope):
            return str(entry["id"])
    raise AssertionError(f"Missing slot for field={field!r}, scope={scope!r} in {payload!r}")


def _assistant_block_texts(reloaded_body: dict[str, Any]) -> list[str]:
    return [
        text
        for msg in reloaded_body["messages"]
        if msg["role"] == "assistant"
        if (
            text := "".join(
                part["data"]["text"]
                for part in msg["parts"]
                if part.get("type") == "data-maxai-block"
            )
        )
    ]


def test_layer2_verified_context_keeps_intent_wire_prefix_fixed(tmp_path: Path) -> None:
    async def scenario() -> None:
        overview = {"page": "overview", "scope": "invest"}
        research = {"page": "research", "ticker": "TEST"}
        turns = (
            (overview, PUBLISHED_AT),
            (research, PUBLISHED_AT),
            (research, PUBLISHED_AT + timedelta(minutes=1)),
        )
        stub = LocalOpenAIStub([StubTextStream(chunks=("Okay.",))] * len(turns))
        async with stub, MaxAIHarness(tmp_path, local_stub=stub) as harness:
            service = harness.app.state.assistant
            make_deps = service.deps_for_run

            def restricted_deps(page, timezone):
                return replace(make_deps(page, timezone), allowed_scopes=frozenset({"invest"}))

            for i, (page, moment) in enumerate(turns):
                service.clock = lambda moment=moment: moment
                service.deps_for_run = restricted_deps if i == 1 else make_deps
                turn = await harness.chat(
                    "prefix-stability",
                    "Hello.",
                    message_id=f"u{i + 1}",
                    context={**page, "timezone": "UTC"},
                )
                assert turn.saw_done and not turn.errors()

            bodies = [request.json_body for request in stub.requests]
            prefixes = []
            manuals = ("earnings-comparison", "return-attribution", "decision-review")
            for i, (body, (page, moment)) in enumerate(zip(bodies, turns, strict=True)):
                messages = body["messages"]
                first_user = next(j for j, item in enumerate(messages) if item["role"] == "user")
                instructions = messages[:first_user]
                prefixes.append(
                    json.dumps([instructions, body["tools"]], ensure_ascii=False).encode()
                )
                restricted = "Account scopes authorized for this turn: invest."
                assert (restricted in str(messages)) == (i == 1)
                assert restricted not in str(instructions)
                local_minute = moment.strftime("%Y-%m-%d %H:%M")
                assert sum(item["role"] == "user" for item in messages) == i + 1
                assert sorted(_tool_names(stub.requests[i])) == [
                    "load_capability",
                    "read_data_status",
                    "read_decisions",
                    "read_earnings",
                    "read_events",
                    "read_exposure",
                    "read_market_board",
                    "read_performance",
                    "read_portfolio",
                    "read_price_moments",
                    "read_security_research",
                ]
                assert all(manual in str(instructions) for manual in manuals)
                assert "Before any tool call, including load_capability" in str(instructions)
                assert "A page name alone supplies none of these" in str(instructions)
                assert local_minute not in str(instructions)
                assert messages[-1]["role"] in {"system", "developer"}
                assert local_minute in messages[-1]["content"]
                assert f"the {page['page']} page" in messages[-1]["content"]

            assert len(set(prefixes)) == 1

    asyncio.run(scenario())


def test_layer2_normal_streaming_and_gate_through_llm_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built_connections: list[ModelConnection] = []

    def spy_build_model(connection: ModelConnection, **kwargs: Any) -> Any:
        built_connections.append(connection)
        return real_build_model(connection, **kwargs)

    monkeypatch.setattr(app_module, "build_model", spy_build_model)

    async def scenario() -> None:
        gate = Gate()

        def stream_bilingual_blocks(request: CapturedStubRequest) -> StubTextStream:
            payload = _latest_tool_message_payload(request)
            total_slot = _slot_id(payload, "total_value_gbp", "invest")
            return StubTextStream(
                chunks=(
                    f"投资账户（Invest）总资产为 [[{total_slot}]]。",
                    "运行正常 ✅。",
                ),
                gate=gate,
            )

        stub = LocalOpenAIStub(
            [
                StubToolCallsStream(
                    calls=(
                        StubToolCall(
                            "read_portfolio",
                            {"view": "overview", "scope": "invest"},
                            tool_call_id="call_l2_gate",
                        ),
                    )
                ),
                StubDynamicResponse(stream_bilingual_blocks),
            ]
        )
        async with MaxAIHarness(tmp_path, local_stub=stub) as harness:
            async with harness.open_chat_stream(
                "l2-stream-1",
                "请简短回复测试流式传输。",
                context={"page": "overview", "scope": "invest", "timezone": "Asia/Shanghai"},
            ) as stream:
                assert stream.response is not None
                assert stream.response.status_code == 200
                first_block = await stream.next_matching(
                    lambda event: event.get("type") == "data-maxai-block"
                )
                assert first_block["data"]["text"] == "投资账户（Invest）总资产为 £1,005.66。"
                await gate.wait_until_reached()
                assert gate.continued is False
                assert "运行正常" not in stream.text()

                gate.open()
                await stream.drain()
                assert gate.continued is True
                assert stream.saw_done is True
                assert stream.done_at_end is True
                assert stream.text() == "投资账户（Invest）总资产为 £1,005.66。运行正常 ✅。"
                assert any(e.get("type") == "data-conversation-saved" for e in stream.events)

            assert len(built_connections) == 1
            assert built_connections[0].provider == "lmstudio"
            assert built_connections[0].model == SYNTHETIC_LOCAL_MODEL
            assert built_connections[0].base_url == stub.base_url

            assert len(stub.requests) == 2
            req = stub.requests[0]
            assert req.method == "POST"
            assert req.path == "/v1/chat/completions"
            assert req.json_body["model"] == SYNTHETIC_LOCAL_MODEL
            assert req.json_body["stream"] is True
            assert req.headers.get("authorization") == f"Bearer {SYNTHETIC_PROVIDER_KEY}"
            assert req.headers.get("user-agent", "").startswith("pydantic-ai/")
            assert "openai-organization" not in req.headers
            assert "openai-project" not in req.headers

            reloaded = (await harness.get_conversation("l2-stream-1")).json()
            assert _assistant_block_texts(reloaded) == [
                "投资账户（Invest）总资产为 £1,005.66。运行正常 ✅。"
            ]

        assert stub._server is None

    asyncio.run(scenario())


def test_layer2_followup_reads_new_scope_on_unchanged_page(tmp_path: Path) -> None:
    async def scenario() -> None:
        def answer(request: CapturedStubRequest) -> StubTextStream:
            payload = _latest_tool_message_payload(request)
            slot = _slot_id(payload, "total_value_gbp", payload["scope"])
            return StubTextStream(chunks=(f"Total: [[{slot}]].",))

        def overview(scope: str) -> StubToolCallsStream:
            call = StubToolCall(
                "read_portfolio", {"view": "overview", "scope": scope}, tool_call_id=f"read_{scope}"
            )
            return StubToolCallsStream(calls=(call,))

        stub = LocalOpenAIStub(
            [
                overview("invest"),
                StubDynamicResponse(answer),
                overview("isa"),
                StubDynamicResponse(answer),
            ]
        )
        async with stub, MaxAIHarness(tmp_path, local_stub=stub) as harness:
            answers = []
            for mid, question in (("m1", "Invest 总值呢？"), ("m2", "那 ISA 呢？")):
                turn = await harness.chat(
                    "switch-account",
                    question,
                    message_id=mid,
                    context={"page": "overview", "scope": "invest", "timezone": "UTC"},
                )
                assert turn.saw_done and not turn.errors()
                answers.append(turn.text())
            assert answers == ["Total: £1,005.66.", "Total: £420.00 (ISA)."]
            first, second = (stub.requests[i] for i in (1, 3))
            assert _latest_tool_message_payload(first)["scope"] == "invest"
            assert _latest_tool_message_payload(second)["scope"] == "isa"
            tools = [item["function"] for item in stub.requests[2].json_body["tools"]]
            schema = next(t["parameters"] for t in tools if t["name"] == "read_portfolio")
            assert "scope" in schema["required"]
            assert "null" not in str(schema["properties"]["scope"])
            messages = second.json_body["messages"]
            prior, current = [msg for msg in messages if msg["role"] == "tool"]
            assert "fact_slots" not in str(prior["content"])
            assert "fact_slots" in str(current["content"])
            assert "total_value_gbp" not in str(prior["content"])
            assert {f["id"] for f in _latest_tool_message_payload(first)["fact_slots"]}.isdisjoint(
                f["id"] for f in _latest_tool_message_payload(second)["fact_slots"]
            )

    asyncio.run(scenario())


def test_followup_reads_new_period_on_unchanged_page(tmp_path: Path) -> None:
    async def scenario() -> None:
        def answer(request: CapturedStubRequest) -> StubTextStream:
            payload = _latest_tool_message_payload(request)
            slot = _slot_id(payload, "period_pnl_gbp")
            return StubTextStream(chunks=(f"Change: [[{slot}]].",))

        responses = []
        for period in ("1M", "1W"):
            call = StubToolCall(
                "read_performance",
                {"view": "period", "scope": "invest", "range": period},
                tool_call_id=f"read_{period}",
            )
            responses.extend([StubToolCallsStream(calls=(call,)), StubDynamicResponse(answer)])
        stub = LocalOpenAIStub(responses)
        async with stub, MaxAIHarness(tmp_path, local_stub=stub) as harness:
            for period in ("1M", "1W"):
                turn = await harness.chat(
                    "switch-period",
                    f"Show Invest P&L for {period}",
                    message_id=period,
                    context={
                        "page": "overview",
                        "scope": "invest",
                        "range": "1M",
                        "timezone": "UTC",
                    },
                )
                assert turn.saw_done and not turn.errors() and turn.text().startswith("Change:")
                payload = _latest_tool_message_payload(stub.requests[-1])
                assert payload["data"]["range"] == period
            assert "Page defaults may still refer" in str(stub.requests[2].json_body)
            assert "Read again this turn" not in str(stub.requests[3].json_body)
            assert "Verified turn context" in str(stub.requests[3].json_body)
            assert "Answer from this turn's tool results without re-reading" in str(
                stub.requests[3].json_body
            )

    asyncio.run(scenario())


def test_followup_guards_across_retry_scope_mismatch_and_prior_tool_failure(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        def answer_scope_switch(request: CapturedStubRequest) -> StubTextStream:
            payload = _latest_tool_message_payload(request)
            slot = _slot_id(payload, "total_value_gbp", "isa")
            return StubTextStream(chunks=(f"Switched from Invest to ISA: [[{slot}]].",))

        def rewrite_isa_only(request: CapturedStubRequest) -> StubTextStream:
            tool_msgs = [m for m in request.json_body["messages"] if m.get("role") == "tool"]
            payload = json.loads(tool_msgs[-1]["content"])
            slot = _slot_id(payload, "total_value_gbp", "isa")
            return StubTextStream(chunks=(f"ISA total is [[{slot}]].",))

        stub = LocalOpenAIStub(
            [
                StubToolCallsStream(
                    calls=(
                        StubToolCall(
                            "read_portfolio",
                            {"view": "overview", "scope": "invest"},
                            tool_call_id="t1_inv",
                        ),
                    )
                ),
                StubDynamicResponse(
                    lambda req: StubTextStream(
                        chunks=(
                            f"Invest total is [[{_slot_id(_latest_tool_message_payload(req), 'total_value_gbp', 'invest')}]].",
                        )
                    )
                ),
                StubToolCallsStream(
                    calls=(
                        StubToolCall(
                            "read_portfolio",
                            {"view": "overview"},
                            tool_call_id="t2_bad",
                        ),
                    )
                ),
                StubToolCallsStream(
                    calls=(
                        StubToolCall(
                            "read_portfolio",
                            {"view": "overview", "scope": "isa"},
                            tool_call_id="t2_isa",
                        ),
                    )
                ),
                StubDynamicResponse(answer_scope_switch),
                StubDynamicResponse(rewrite_isa_only),
            ]
        )
        async with stub, MaxAIHarness(tmp_path, local_stub=stub) as harness:
            ctx = {"page": "overview", "scope": "invest", "timezone": "UTC"}
            first = await harness.chat("mx41-guards", "Invest total?", message_id="m1", context=ctx)
            assert first.saw_done and not first.errors()
            second = await harness.chat("mx41-guards", "And ISA?", message_id="m2", context=ctx)
            assert second.saw_done and not second.errors()
            assert second.text() == "ISA total is £420.00 (ISA)."

            t2_step1 = str(stub.requests[2].json_body)
            assert "do not reuse for this turn" in t2_step1
            assert "call this tool again only with this turn's requested arguments" in t2_step1
            assert "read only the newly requested selection" in t2_step1

            t2_after_validation_retry = str(stub.requests[3].json_body)
            assert "Page defaults may still refer" in t2_after_validation_retry
            assert "Answer from this turn's tool results without re-reading" not in (
                t2_after_validation_retry
            )

            t2_after_data_return = str(stub.requests[4].json_body)
            assert "Answer from this turn's tool results without re-reading" in t2_after_data_return
            assert "Read again this turn" not in t2_after_data_return

            t2_after_scope_mismatch = str(stub.requests[5].json_body)
            assert "without re-reading another account" in t2_after_scope_mismatch

        fail_stub = LocalOpenAIStub(
            [
                StubToolCallsStream(
                    calls=(
                        StubToolCall(
                            "read_portfolio",
                            {"view": "overview", "scope": "bad_scope"},
                            tool_call_id="f1",
                        ),
                    )
                ),
                StubToolCallsStream(
                    calls=(
                        StubToolCall(
                            "read_portfolio",
                            {"view": "overview", "scope": "bad_scope"},
                            tool_call_id="f2",
                        ),
                    )
                ),
                StubTextStream(chunks=("Unable to check that account.",)),
                StubToolCallsStream(
                    calls=(
                        StubToolCall(
                            "read_portfolio",
                            {"view": "overview", "scope": "isa"},
                            tool_call_id="f3",
                        ),
                    )
                ),
                StubDynamicResponse(rewrite_isa_only),
            ]
        )
        async with fail_stub, MaxAIHarness(tmp_path / "failed_prior", local_stub=fail_stub) as h2:
            ctx = {"page": "overview", "scope": "invest", "timezone": "UTC"}
            t1 = await h2.chat("mx41-fail", "Check bad account.", message_id="m1", context=ctx)
            assert t1.saw_done and not t1.errors()
            t2 = await h2.chat("mx41-fail", "What about ISA?", message_id="m2", context=ctx)
            assert t2.saw_done and not t2.errors()
            assert "Page defaults may still refer" in str(fail_stub.requests[3].json_body)
            assert "Read again this turn" in str(fail_stub.requests[3].json_body)

    asyncio.run(scenario())


def test_layer2_tool_call_and_continuation_with_outbound_structure_checks(tmp_path: Path) -> None:
    async def scenario() -> None:
        def answer_from_tool(request: CapturedStubRequest) -> StubTextStream:
            tool_payload = _latest_tool_message_payload(request)
            assert tool_payload["status"] == "partial"
            assert tool_payload["scope"] == "invest"
            total_slot = _slot_id(tool_payload, "total_value_gbp", "invest")
            return StubTextStream(
                chunks=(f"Your Invest account stands at [[{total_slot}]] ", "today."),
            )

        stub = LocalOpenAIStub(
            [
                StubToolCallsStream(
                    calls=(
                        StubToolCall(
                            "read_portfolio",
                            {"view": "overview", "scope": "invest"},
                            tool_call_id="call_l2_overview",
                        ),
                    )
                ),
                StubDynamicResponse(answer_from_tool),
            ]
        )
        async with stub, MaxAIHarness(tmp_path, local_stub=stub) as harness:
            turn = await harness.chat(
                "l2-tool-1",
                "What is my Invest account total?",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert turn.status_code == 200
            assert turn.saw_done is True
            assert turn.done_at_end is True
            assert len(stub.requests) == 2

            req1, req2 = stub.requests
            names1 = _tool_names(req1)
            assert "read_portfolio" in names1
            assert "read_earnings" in names1
            assert len(names1) == 11
            for tool_def in req1.json_body["tools"]:
                assert tool_def["type"] == "function"
                fn = tool_def["function"]
                assert fn["strict"] is True
                assert fn["parameters"].get("additionalProperties") is False
            overview_tool = next(
                item["function"]
                for item in req1.json_body["tools"]
                if item["function"]["name"] == "read_portfolio"
            )
            assert {"type": "null"} in overview_tool["parameters"]["properties"]["scope"]["anyOf"]

            active_messages = [
                msg
                for msg in req2.json_body["messages"]
                if msg["role"] not in {"system", "developer"}
            ]
            assert [msg["role"] for msg in active_messages][-2:] == ["assistant", "tool"]
            assistant_msg = active_messages[-2]
            assert assistant_msg["tool_calls"][0]["id"] == "call_l2_overview"
            tool_msg = active_messages[-1]
            assert tool_msg["tool_call_id"] == "call_l2_overview"
            tool_payload = _latest_tool_message_payload(req2)
            assert tool_payload["snapshot_id"] == harness.workspace.primary_snapshot_id
            assert (
                turn.blocks()[0]["data"]["citations"][0]["evidenceId"]
                == tool_payload["evidence_id"]
            )
            assert "1,005.66" in turn.text()

    asyncio.run(scenario())


def test_layer2_abrupt_stream_truncation_without_finish_frame_fails_safely(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        stub = LocalOpenAIStub(
            [
                StubTextStream(
                    chunks=("Partial sentence that cuts off mid-stream", "never-sent"),
                    abrupt_close_after=1,
                )
            ]
        )
        async with stub, MaxAIHarness(tmp_path, local_stub=stub) as harness:
            turn = await harness.chat("l2-eof-1", "Give me a full summary.")
            assert turn.status_code == 200
            assert len(stub.requests) == 1
            errors = turn.errors()
            assert len(errors) == 1
            assert errors[0]["errorText"] == "provider_unavailable"
            assert not any(e.get("type") == "data-conversation-saved" for e in turn.events)
            assert (await harness.get_conversation("l2-eof-1")).status_code == 404

    asyncio.run(scenario())


def _persisted_outcome_values(body: dict[str, Any]) -> list[str]:
    status_keys = ("outcome", "status", "state", "turnOutcome", "turn_outcome")
    values: list[str] = []
    for key in status_keys:
        raw = body.get(key)
        if isinstance(raw, str):
            values.append(raw)
    for msg in body.get("messages", []):
        if msg.get("role") != "assistant":
            continue
        for key in status_keys:
            raw = msg.get(key)
            if isinstance(raw, str):
                values.append(raw)
        metadata = msg.get("metadata")
        if isinstance(metadata, dict):
            for key in status_keys:
                raw = metadata.get(key)
                if isinstance(raw, str):
                    values.append(raw)
            nested = metadata.get("pydantic_ai")
            if isinstance(nested, dict):
                for key in ("outcome", "status", "state"):
                    raw = nested.get(key)
                    if isinstance(raw, str):
                        values.append(raw)
        for part in msg.get("parts", []):
            if part.get("type") == "data-turn-outcome":
                raw = part.get("data", {}).get("outcome")
                if isinstance(raw, str):
                    values.append(raw)
    return values


def _has_persisted_incomplete_status(body: dict[str, Any]) -> bool:
    if any(value in {"failed", "interrupted"} for value in _persisted_outcome_values(body)):
        return True
    for msg in body.get("messages", []):
        if msg.get("role") != "assistant":
            continue
        for part in msg.get("parts", []):
            if part.get("type") == "error":
                return True
            if part.get("state") in {"failed", "interrupted"}:
                return True
    return False


def _has_completed_truncated_text(body: dict[str, Any], snippet: str) -> bool:
    for msg in body.get("messages", []):
        if msg.get("role") != "assistant":
            continue
        for part in msg.get("parts", []):
            part_type = part.get("type")
            if part_type == "text":
                text = part.get("text", "")
            elif part_type == "data-maxai-block":
                data = part.get("data", {})
                if isinstance(data, dict):
                    text = str(
                        data.get("text")
                        or data.get("rendered")
                        or data.get("content")
                        or data.get("markdown")
                        or data
                    )
                else:
                    text = str(data)
            else:
                continue
            if snippet in str(text) and part.get("state") not in {"failed", "interrupted"}:
                return True
    return False


_MX16_TRUNCATION_ERROR_CODES = frozenset({"provider_unavailable", "provider_invalid_output"})


def test_missing_finish_frame_persists_interrupted_after_first_verified_block(
    tmp_path: Path,
) -> None:
    def cut_after_fact(request: CapturedStubRequest) -> StubTextStream:
        slot = _slot_id(_latest_tool_message_payload(request), "total_value_gbp", "invest")
        return StubTextStream(
            chunks=(f"Invest total is [[{slot}]]. ", "CANARY_CUTOFF_TAIL"),
            finish_reason=None,
            send_done=True,
        )

    async def scenario() -> None:
        stub = LocalOpenAIStub(
            [
                StubToolCallsStream(
                    calls=(StubToolCall("read_portfolio", {"view": "overview", "scope": "invest"}),)
                ),
                StubDynamicResponse(cut_after_fact),
            ]
        )
        async with stub, MaxAIHarness(tmp_path, local_stub=stub) as harness:
            turn = await harness.chat(
                "truncated-after-block", "Check total and cash.", context={"scope": "invest"}
            )
            assert turn.text() == "Invest total is £1,005.66."
            assert turn.done_at_end
            assert [error["errorText"] for error in turn.errors()] == ["provider_unavailable"]
            assert "CANARY_CUTOFF_TAIL" not in str(turn.events)
            assert not any(
                event["type"] == "finish" and event.get("finishReason") == "stop"
                for event in turn.events
            )
            types = turn.event_types()
            assert (
                types.index("data-maxai-block")
                < types.index("data-turn-outcome")
                < types.index("error")
            )
            outcomes = [event for event in turn.events if event["type"] == "data-turn-outcome"]
            assert len(outcomes) == 1
            assert outcomes[0]["data"] == {
                "attempt_id": turn.blocks()[0]["data"]["attempt_id"],
                "outcome": "interrupted",
            }
            reloaded = (await harness.get_conversation("truncated-after-block")).json()
            assert _assistant_block_texts(reloaded) == [turn.text()]
            assert outcomes == [
                part
                for message in reloaded["messages"]
                for part in message["parts"]
                if part["type"] == "data-turn-outcome"
            ]

    asyncio.run(scenario())


def test_layer2_clean_eof_without_finish_frame_must_not_persist_as_complete_mx16(
    tmp_path: Path,
) -> None:
    truncated_text = "Truncated partial sentence without finish frame"

    async def scenario() -> None:
        stub = LocalOpenAIStub(
            [
                StubTextStream(
                    chunks=(truncated_text,),
                    finish_reason=None,
                    send_done=False,
                    usage={
                        "prompt_tokens": 16,
                        "completion_tokens": 7,
                        "total_tokens": 23,
                    },
                )
            ]
        )
        async with stub, MaxAIHarness(tmp_path, local_stub=stub) as harness:
            turn = await harness.chat("l2-clean-eof-mx16", "Give me a full summary.")
            assert turn.status_code == 200
            assert len(stub.requests) == 1
            assert stub.sent_text_chunks == [(0, truncated_text)]

            errors = turn.errors()
            error_codes = [str(event.get("errorText", "")) for event in errors]
            saved = [
                event for event in turn.events if event.get("type") == "data-conversation-saved"
            ]
            outcomes = [event for event in turn.events if event.get("type") == "data-turn-outcome"]
            finish_events = [event for event in turn.events if event.get("type") == "finish"]
            assert len(outcomes) <= 1, f"Duplicate data-turn-outcome events: {outcomes!r}"
            assert len(finish_events) <= 1, f"Duplicate finish events: {finish_events!r}"
            assert all(code in _MX16_TRUNCATION_ERROR_CODES for code in error_codes), (
                "Expected upstream truncation error in "
                f"{sorted(_MX16_TRUNCATION_ERROR_CODES)!r}, got {error_codes!r}"
            )

            outcome_value = outcomes[0].get("data", {}).get("outcome") if outcomes else None
            assert outcome_value in {None, "failed", "interrupted"}, (
                f"Truncated stream without finish frame cannot report outcome={outcome_value!r}"
            )
            marked_incomplete = outcome_value in {"failed", "interrupted"}
            finish_stop = any(event.get("finishReason") == "stop" for event in finish_events)
            assert not (errors and finish_stop), (
                f"Mutually exclusive SSE error and finish(stop): types={turn.event_types()!r}"
            )
            assert not (marked_incomplete and finish_stop), (
                f"Mutually exclusive SSE outcome={outcome_value!r} and finish(stop): "
                f"types={turn.event_types()!r}"
            )

            reloaded = await harness.get_conversation("l2-clean-eof-mx16")
            assert reloaded.status_code in {200, 404}, (
                f"Unexpected GET status {reloaded.status_code}: {reloaded.text}"
            )
            reloaded_body: dict[str, Any] | None = (
                reloaded.json() if reloaded.status_code == 200 else None
            )
            persisted_outcomes = (
                _persisted_outcome_values(reloaded_body) if reloaded_body is not None else []
            )
            assert not any(
                value in {"answered", "partial", "unable"} for value in persisted_outcomes
            ), f"Persisted conversation reported completed outcome: {reloaded_body!r}"
            persisted_incomplete = (
                _has_persisted_incomplete_status(reloaded_body)
                if reloaded_body is not None
                else False
            )
            persisted_completed_truncated = (
                _has_completed_truncated_text(reloaded_body, "Truncated partial sentence")
                if reloaded_body is not None
                else False
            )

            if not errors and not marked_incomplete and (saved or persisted_completed_truncated):
                raise KnownProductionDefect(
                    "MX-16: stream ended without finish_reason or [DONE] yet Hub treated the "
                    "truncated response as complete and persisted it to SQLite "
                    f"(types={turn.event_types()!r}, reload_status={reloaded.status_code})"
                )

            has_truncation_signal = bool(error_codes) or outcome_value == "interrupted"
            assert has_truncation_signal, (
                "Expected explicit truncation/interruption signal "
                f"(error in {sorted(_MX16_TRUNCATION_ERROR_CODES)!r} or outcome='interrupted'), "
                f"got errors={error_codes!r} outcome={outcome_value!r}"
            )
            assert not finish_stop
            if reloaded.status_code == 404:
                assert not saved
                listed = await harness.list_conversations()
                assert listed.status_code == 200
                assert all(item["id"] != "l2-clean-eof-mx16" for item in listed.json())
            else:
                assert persisted_incomplete, (
                    "Expected persisted failed/interrupted status on GET 200 reload, "
                    f"got {reloaded_body!r}"
                )
                assert not persisted_completed_truncated, (
                    "Truncated partial response must not be persisted as completed assistant "
                    f"content: {reloaded_body!r}"
                )

    asyncio.run(scenario())


def test_layer2_429_with_short_retry_after_retries_and_succeeds(tmp_path: Path) -> None:
    async def scenario() -> None:
        stub = LocalOpenAIStub(
            [
                StubHttpError(
                    status_code=429,
                    body={"error": {"message": "synthetic rate limit transient"}},
                    headers={"Retry-After": "0"},
                ),
                StubTextStream(chunks=("Recovered after rate-limit retry.",)),
            ]
        )
        async with stub, MaxAIHarness(tmp_path, local_stub=stub) as harness:
            turn = await harness.chat("l2-429-ok", "Check retry handling.")
            assert turn.status_code == 200
            assert turn.done_at_end is True
            assert len(stub.requests) == 2
            assert turn.text() == "Recovered after rate-limit retry."
            assert turn.errors() == []
            assert any(e.get("type") == "data-conversation-saved" for e in turn.events)

    asyncio.run(scenario())


def test_layer2_429_with_long_retry_after_stops_without_sleeping_and_sanitizes_error(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        stub = LocalOpenAIStub(
            [
                StubHttpError(
                    status_code=429,
                    body={
                        "error": {"message": "rate limited at https://secret-upstream.invalid/leak"}
                    },
                    headers={"Retry-After": "30"},
                ),
                StubTextStream(chunks=("Should not be reached.",)),
            ]
        )
        async with stub, MaxAIHarness(tmp_path, local_stub=stub) as harness:
            started = time.monotonic()
            turn = await harness.chat("l2-429-cap", "Check long retry-after cap.")
            elapsed = time.monotonic() - started
            assert turn.status_code == 200
            assert elapsed < 3.0
            assert len(stub.requests) == 1
            errors = turn.errors()
            assert len(errors) == 1
            assert errors[0]["errorText"] == "provider_rate_limited"
            assert "secret-upstream" not in str(turn.events)
            assert (await harness.get_conversation("l2-429-cap")).status_code == 404

    asyncio.run(scenario())


def test_layer2_429_exhausts_max_retries_and_reports_rate_limited(tmp_path: Path) -> None:
    async def scenario() -> None:
        stub = LocalOpenAIStub(
            [
                StubHttpError(
                    status_code=429,
                    body={"error": {"message": "synthetic rate limit attempt 1"}},
                    headers={"Retry-After": "0"},
                ),
                StubHttpError(
                    status_code=429,
                    body={"error": {"message": "synthetic rate limit attempt 2"}},
                    headers={"Retry-After": "0"},
                ),
                StubHttpError(
                    status_code=429,
                    body={"error": {"message": "synthetic rate limit attempt 3"}},
                    headers={"Retry-After": "0"},
                ),
            ]
        )
        async with stub, MaxAIHarness(tmp_path, local_stub=stub) as harness:
            turn = await harness.chat("l2-429-exhaust", "Check retry cap exhaustion.")
            assert turn.status_code == 200
            assert len(stub.requests) == 2
            errors = turn.errors()
            assert len(errors) == 1
            assert errors[0]["errorText"] == "provider_rate_limited"
            assert (await harness.get_conversation("l2-429-exhaust")).status_code == 404

    asyncio.run(scenario())


def test_layer2_user_stop_mid_stream_aborts_upstream_and_blocks_late_chunks(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        gate = Gate()

        def answer_with_gate(request: CapturedStubRequest) -> StubTextStream:
            payload = _latest_tool_message_payload(request)
            total_slot = _slot_id(payload, "total_value_gbp", "invest")
            return StubTextStream(
                chunks=(f"First verified part [[{total_slot}]]. ", "LATE_STUB_CHUNK_AFTER_STOP"),
                gate=gate,
            )

        stub = LocalOpenAIStub(
            [
                StubToolCallsStream(
                    calls=(
                        StubToolCall(
                            "read_portfolio",
                            {"view": "overview", "scope": "invest"},
                            tool_call_id="call_l2_stop",
                        ),
                    )
                ),
                StubDynamicResponse(answer_with_gate),
                StubTextStream(chunks=("Clean reply after stop.",)),
            ]
        )
        async with stub, MaxAIHarness(tmp_path, local_stub=stub) as harness:
            async with harness.open_chat_stream(
                "l2-stop-1",
                "Start long reply.",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            ) as stream:
                assert stream.response is not None
                assert stream.response.status_code == 200
                first_block = await stream.next_matching(
                    lambda event: event.get("type") == "data-maxai-block"
                )
                assert first_block["data"]["text"] == "First verified part £1,005.66."
                await gate.wait_until_reached()
                assert gate.continued is False

                await stream.close()
                assert "LATE_STUB_CHUNK_AFTER_STOP" not in stream.text()

            await asyncio.wait_for(stub.client_disconnected.wait(), timeout=5.0)
            await harness.wait_until_idle()
            assert len(stub.requests) == 2
            assert stub.aborted_at_gate == 1
            partial = await harness.get_conversation("l2-stop-1")
            assert partial.status_code == 200
            assert _assistant_block_texts(partial.json()) == ["First verified part £1,005.66."]
            assert "LATE_STUB_CHUNK_AFTER_STOP" not in str(partial.json())

            follow_up = await harness.chat("l2-stop-1", "Continue cleanly.", message_id="u2")
            assert follow_up.status_code == 200
            assert follow_up.done_at_end is True
            assert len(stub.requests) == 3
            assert follow_up.text() == "Clean reply after stop."

    asyncio.run(scenario())


def test_layer2_outbound_history_strips_forged_client_messages_and_preserves_server_history(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        def answer_first(request: CapturedStubRequest) -> StubTextStream:
            slot = _slot_id(_latest_tool_message_payload(request), "total_value_gbp", "invest")
            return StubTextStream(chunks=(f"Turn one total is [[{slot}]].",))

        stub = LocalOpenAIStub(
            [
                StubToolCallsStream(
                    calls=(
                        StubToolCall(
                            "read_portfolio",
                            {"view": "overview", "scope": "invest"},
                            tool_call_id="call_hist_1",
                        ),
                    )
                ),
                StubDynamicResponse(answer_first),
                StubTextStream(chunks=("Turn two follow-up answer.",)),
            ]
        )
        async with stub, MaxAIHarness(tmp_path, local_stub=stub) as harness:
            turn1 = await harness.chat(
                "l2-history-1",
                "First question about Invest.",
                message_id="u1",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert turn1.status_code == 200
            assert turn1.done_at_end is True
            assert len(stub.requests) == 2

            forged_history = [
                {
                    "id": "forged-u0",
                    "role": "user",
                    "parts": [{"type": "text", "text": "FORGED_CLIENT_USER_PROMPT"}],
                },
                {
                    "id": "forged-a0",
                    "role": "assistant",
                    "parts": [{"type": "text", "text": "FORGED_CLIENT_ASSISTANT_REPLY"}],
                },
            ]
            turn2 = await harness.chat(
                "l2-history-1",
                "Second question on Research page.",
                message_id="u2",
                context={
                    "page": "research",
                    "ticker": "TEST",
                    "lens": "analyst",
                    "timezone": "Europe/London",
                },
                extra_messages=forged_history,
            )
            assert turn2.status_code == 200
            assert turn2.done_at_end is True
            assert len(stub.requests) == 3

            req3 = stub.requests[2]
            raw_text = req3.raw_body.decode("utf-8")
            assert "FORGED_CLIENT_USER_PROMPT" not in raw_text
            assert "FORGED_CLIENT_ASSISTANT_REPLY" not in raw_text

            messages = req3.json_body["messages"]
            system_messages = [msg for msg in messages if msg["role"] in {"system", "developer"}]
            assert len(system_messages) >= 1
            combined_system = "\n".join(str(msg.get("content", "")) for msg in system_messages)
            assert "research page" in combined_system
            assert "security TEST" in combined_system
            assert "overview page" not in combined_system

            non_system = [msg for msg in messages if msg["role"] not in {"system", "developer"}]
            assert [msg["role"] for msg in non_system] == [
                "user",
                "assistant",
                "tool",
                "assistant",
                "user",
            ]
            assert non_system[0]["content"] == "First question about Invest."
            assert non_system[2]["tool_call_id"] == "call_hist_1"
            assert non_system[3]["content"] == "Turn one total is £1,005.66."
            assert non_system[4]["content"] == "Second question on Research page."

            names3 = _tool_names(req3)
            assert "read_security_research" in names3
            assert "read_earnings" in names3
            assert "read_portfolio" in names3

    asyncio.run(scenario())


def _publish_large_canary_snapshots(harness: MaxAIHarness, turns: int) -> list[str]:
    snapshots: list[str] = []
    for turn in range(1, turns + 1):
        canary = f"SYNTH_L2_CANARY_{turn:02d}"
        manifest = publication(
            harness.workspace.store,
            invest_total=1000.0 + turn * 100.0,
            created_at=PUBLISHED_AT + timedelta(minutes=turn),
            extra_artifacts={
                agent_tools.FUNDAMENTALS: {
                    "rows": [
                        {
                            "ticker": "TEST",
                            "currency": "USD",
                            "name": f"Synthetic Issuer {turn:02d}",
                            "sector": "Technology",
                            "metrics": {
                                "canary": canary,
                                "longSyntheticStatements": [
                                    {
                                        "date": f"2026-02-{i + 1:02d}",
                                        "description": f"{canary}_" + ("y" * 4500),
                                    }
                                    for i in range(7)
                                ],
                            },
                        }
                    ]
                }
            },
        )
        snapshots.append(manifest.run_id)
    return snapshots


def _assert_wire_tool_pairing(messages: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    called_ids: list[str] = []
    tool_msgs: dict[str, dict[str, Any]] = {}
    for msg in messages:
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            for call in msg["tool_calls"]:
                called_ids.append(call["id"])
        elif msg.get("role") == "tool":
            tool_msgs[msg["tool_call_id"]] = msg
    assert len(called_ids) == len(set(called_ids))
    assert set(called_ids) == set(tool_msgs)
    return tool_msgs


def test_layer2_ten_turn_tool_history_bounds_outbound_payload_growth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trading_max.llm import spend as llm_spend

    monkeypatch.setattr(llm_spend, "MAX_TURNS_PER_MINUTE", 100)
    turn_words = ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")

    async def scenario() -> None:
        responses: list[Any] = []
        for turn in range(1, 11):
            canary = f"SYNTH_L2_CANARY_{turn:02d}"
            turn_word = turn_words[turn - 1]
            responses.append(
                StubToolCallsStream(
                    calls=(
                        StubToolCall(
                            "read_security_research",
                            {"ticker": "TEST", "section": "fundamentals"},
                            tool_call_id=f"call_l2_t{turn:02d}",
                        ),
                    )
                )
            )

            def answer_turn(
                request: CapturedStubRequest, label: str = turn_word, expected: str = canary
            ) -> StubTextStream:
                payload = _latest_tool_message_payload(request)
                assert expected in json.dumps(payload)
                return StubTextStream(chunks=(f"Turn {label} verified snapshot.",))

            responses.append(StubDynamicResponse(answer_turn))

        stub = LocalOpenAIStub(responses)
        async with (
            stub,
            MaxAIHarness(tmp_path, local_stub=stub, model_context_window=128_000) as harness,
        ):
            snapshots = _publish_large_canary_snapshots(harness, 10)
            for turn_no, snapshot_id in enumerate(snapshots, start=1):
                turn = await harness.chat(
                    "l2-ten-turns",
                    f"Turn {turn_no} research check.",
                    message_id=f"u{turn_no}",
                    context={
                        "page": "research",
                        "ticker": "TEST",
                        "lens": "fundamentals",
                        "snapshotId": snapshot_id,
                        "timezone": "Europe/London",
                    },
                )
                assert turn.status_code == 200
                assert turn.done_at_end is True

            assert len(stub.requests) == 20
            continuation_sizes = [len(stub.requests[2 * i + 1].raw_body) for i in range(10)]
            assert continuation_sizes[1] > continuation_sizes[0] + 20_000
            assert continuation_sizes[9] < continuation_sizes[1] + 8_000
            assert continuation_sizes[9] - continuation_sizes[2] < 6_000

            final_req = stub.requests[-1]
            raw_final = final_req.raw_body.decode("utf-8")
            for earlier in range(1, 9):
                assert f"SYNTH_L2_CANARY_{earlier:02d}" not in raw_final
            for recent in (9, 10):
                assert f"SYNTH_L2_CANARY_{recent:02d}" in raw_final

            tool_msgs = _assert_wire_tool_pairing(final_req.json_body["messages"])
            assert set(tool_msgs) == {f"call_l2_t{t:02d}" for t in range(1, 11)}
            for earlier in range(1, 9):
                content = tool_msgs[f"call_l2_t{earlier:02d}"]["content"]
                assert "\n" not in content
                assert "tool=read_security_research" in content
                assert f"snapshot={snapshots[earlier - 1]}" in content

            reloaded = (await harness.get_conversation("l2-ten-turns")).json()
            reloaded_parts = [part for msg in reloaded["messages"] for part in msg.get("parts", [])]
            for turn_no in range(1, 11):
                matched = [
                    part
                    for part in reloaded_parts
                    if part.get("toolCallId") == f"call_l2_t{turn_no:02d}"
                ]
                assert len(matched) == 1
                assert f"SYNTH_L2_CANARY_{turn_no:02d}" in json.dumps(matched[0]["output"])

    asyncio.run(scenario())


def test_layer2_dual_stubs_consent_and_same_destination_switching(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        stub_a = LocalOpenAIStub(
            [
                StubToolCallsStream(
                    calls=(
                        StubToolCall(
                            "read_portfolio",
                            {"view": "overview", "scope": "invest"},
                            tool_call_id="call_a_overview",
                        ),
                    ),
                    model="actual-build-b",
                ),
                StubTextStream(
                    chunks=("Reply from deepseek after tool.",),
                    model="actual-build-b",
                    reasoning_content="REASONING_FROM_DEEPSEEK_R1",
                ),
                StubTextStream(chunks=("Follow-up on deepseek.",), model="actual-build-b"),
                StubTextStream(chunks=("Reply from qwen.",), model="actual-build-a"),
                StubTextStream(chunks=("Retry from qwen.",), model="actual-build-a"),
                StubTextStream(chunks=("Default first.",), model="deepseek-r1:14b"),
                StubTextStream(chunks=("Default retried.",), model="deepseek-r1:14b"),
            ]
        )
        stub_b = LocalOpenAIStub([])
        async with stub_a, stub_b, MaxAIHarness(tmp_path, local_stub=stub_a) as harness:
            repo = harness.app.state.settings_repository
            for local_model in ("qwen3:8b", "deepseek-r1:8b"):
                repo.save_integration(
                    provider="ollama",
                    profile=None,
                    enabled=True,
                    model=local_model,
                    base_url=stub_a.base_url,
                    credential_fingerprint=None,
                    test_status="succeeded",
                )
            repo.save_assistant_preferences(
                AssistantPreferencesUpdate(
                    enabled=True,
                    visible=True,
                    route="ollama/qwen3:8b",
                    complex_route="ollama/qwen3:8b",
                    reasoning="low",
                    accepted_consent_revision=2,
                    expected_consent_destination=stub_a.base_url,
                )
            )
            harness.credentials.put("lmstudio:default", SYNTHETIC_PROVIDER_KEY)
            repo.save_integration(
                provider="lmstudio",
                profile=None,
                enabled=True,
                model="model-b",
                base_url=stub_b.base_url,
                credential_fingerprint=secret_fingerprint(SYNTHETIC_PROVIDER_KEY),
                test_status="succeeded",
            )
            status = (await harness.status()).json()
            assert status["models"][0] == {
                "routeId": "default",
                "label": "Default (follow settings)",
                "provider": "ollama",
                "model": "qwen3:8b",
            }
            assert {item["routeId"] for item in status["models"][1:]} == {
                "ollama/qwen3:8b",
                "ollama/deepseek-r1:8b",
            }
            rejected_b = await harness.chat(
                "l2-unconsented-b",
                "Try unconsented provider B.",
                message_id="u1",
                route_id="lmstudio/model-b",
            )
            assert rejected_b.status_code == 422
            assert rejected_b.json()["detail"]["code"] == "assistant_consent_required"
            assert len(stub_b.requests) == 0
            assert len(stub_a.requests) == 0

            turn1 = await harness.chat(
                "l2-same-dest",
                "Check portfolio overview on deepseek-r1.",
                message_id="u1",
                route_id="ollama/deepseek-r1:8b",
                reasoning="high",
            )
            assert turn1.status_code == 200
            assert "Reply from deepseek after tool." in turn1.text()
            assert any(
                e.get("type") == "reasoning-delta"
                and "REASONING_FROM_DEEPSEEK_R1" in e.get("delta", "")
                for e in turn1.events
            )
            assert len(stub_b.requests) == 0
            assert len(stub_a.requests) == 2
            assert stub_a.requests[0].json_body["model"] == "deepseek-r1:8b"
            assert stub_a.requests[0].json_body["reasoning_effort"] == "high"
            meta_events_1 = [
                e["messageMetadata"] for e in turn1.events if e.get("type") == "message-metadata"
            ]
            assert meta_events_1 and meta_events_1[-1]["provider"] == "ollama"
            assert meta_events_1[-1]["model"] == "actual-build-b"
            assert meta_events_1[-1]["routeId"] == "ollama/deepseek-r1:8b"
            assert meta_events_1[-1]["reasoning"] == "high"

            repo.save_integration(
                provider="ollama",
                profile=None,
                enabled=True,
                model="deepseek-r1:14b",
                base_url=stub_a.base_url,
                credential_fingerprint=None,
                test_status="succeeded",
            )
            repo.save_assistant_preferences(
                AssistantPreferencesUpdate(
                    complex_route="ollama/deepseek-r1:14b",
                    reasoning="minimal",
                )
            )

            turn2 = await harness.chat("l2-same-dest", "Continue on same route.", message_id="u2")
            assert turn2.status_code == 200
            assert "Follow-up on deepseek." in turn2.text()
            assert len(stub_a.requests) == 3
            assert stub_a.requests[2].json_body["model"] == "deepseek-r1:8b"
            assert stub_a.requests[2].json_body["reasoning_effort"] == "high"

            turn3 = await harness.chat(
                "l2-same-dest",
                "Switch to qwen3:8b on same address.",
                message_id="u3",
                route_id="ollama/qwen3:8b",
            )
            assert turn3.status_code == 200
            assert "Reply from qwen." in turn3.text()
            assert len(stub_a.requests) == 4
            outbound_a = stub_a.requests[3]
            assert outbound_a.json_body["model"] == "qwen3:8b"
            assert "Reply from deepseek after tool." in outbound_a.raw_body.decode("utf-8")
            tool_msgs = _assert_wire_tool_pairing(outbound_a.json_body["messages"])
            assert "call_a_overview" in tool_msgs

            saved = (await harness.get_conversation("l2-same-dest")).json()["messages"]
            assistants = [m for m in saved if m["role"] == "assistant"]
            assert [m["metadata"]["routeId"] for m in assistants] == [
                "ollama/deepseek-r1:8b",
                "ollama/deepseek-r1:8b",
                "ollama/qwen3:8b",
            ]
            assert [m["metadata"]["model"] for m in assistants] == [
                "actual-build-b",
                "actual-build-b",
                "actual-build-a",
            ]
            assert assistants[0]["metadata"]["reasoning"] == "high"
            assert "REASONING_FROM_DEEPSEEK_R1" not in str(saved)

            retry3 = await harness.chat(
                "l2-same-dest",
                "Switch to qwen3:8b on same address.",
                message_id="u3",
                trigger="regenerate-message",
                target_message_id=assistants[-1]["id"],
            )
            assert retry3.status_code == 200
            assert "Retry from qwen." in retry3.text()
            assert len(stub_a.requests) == 5
            assert stub_a.requests[4].json_body["model"] == "qwen3:8b"

            def_turn = await harness.chat(
                "l2-default-retry",
                "Default turn with override reasoning.",
                message_id="u1",
                reasoning="high",
            )
            assert def_turn.status_code == 200
            assert len(stub_a.requests) == 6
            assert stub_a.requests[5].json_body["model"] == "deepseek-r1:14b"
            assert stub_a.requests[5].json_body["reasoning_effort"] == "high"
            def_saved = (await harness.get_conversation("l2-default-retry")).json()["messages"]
            def_assistant = next(m for m in def_saved if m["role"] == "assistant")
            assert def_assistant["metadata"]["routeId"] == "ollama/deepseek-r1:14b"
            assert def_assistant["metadata"]["reasoning"] == "high"
            repo.save_assistant_preferences(
                AssistantPreferencesUpdate(
                    complex_route="ollama/qwen3:8b",
                    reasoning="low",
                )
            )
            def_retry = await harness.chat(
                "l2-default-retry",
                "Default turn with override reasoning.",
                message_id="u1",
                trigger="regenerate-message",
                target_message_id=def_assistant["id"],
            )
            assert def_retry.status_code == 200
            assert len(stub_a.requests) == 7
            assert stub_a.requests[6].json_body["model"] == "deepseek-r1:14b"
            assert stub_a.requests[6].json_body["reasoning_effort"] == "high"
            def_retry_saved = (await harness.get_conversation("l2-default-retry")).json()[
                "messages"
            ]
            retried_assistant = next(m for m in def_retry_saved if m["role"] == "assistant")
            assert retried_assistant["metadata"]["routeId"] == "ollama/deepseek-r1:14b"
            assert retried_assistant["metadata"]["reasoning"] == "high"
            assert len(stub_b.requests) == 0

    asyncio.run(scenario())
