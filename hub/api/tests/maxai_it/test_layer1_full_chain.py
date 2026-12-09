"""Layer 1 zero-external-network full-chain integration tests using FunctionModel."""

from __future__ import annotations

import asyncio
import json
import signal
import socket
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from trading_max_api.agent import events as agent_events
from trading_max_api.agent import tools as agent_tools
from trading_max_api.agent.cache import TurnSnapshotCache

from tools.assistant_eval_fixture import PUBLISHED_AT
from tools.assistant_fixture import publication

from .conftest import NetworkGuard
from .harness import AUTH_HEADERS, MaxAIHarness
from .scripted_model import (
    DynamicStep,
    ScriptedModel,
    ToolCallSpec,
    ToolCallsStep,
    latest_retry_prompts,
    latest_tool_returns,
    parallel_tools_then_answer,
    retry_after_tool_error,
    text_reply,
    tool_then_answer,
    tool_then_answer_steps,
)


def _slot_id(payload: dict[str, Any], field: str, scope: str | None = None) -> str:
    for entry in payload.get("fact_slots", ()):
        if entry.get("field") == field and (scope is None or entry.get("scope") == scope):
            return str(entry["id"])
    raise AssertionError(f"Missing slot for field={field!r}, scope={scope!r} in {payload!r}")


def _first_index(types: list[str], target: str) -> int:
    try:
        return types.index(target)
    except ValueError as exc:
        raise AssertionError(f"Expected SSE event {target!r} in {types!r}") from exc


def test_real_auth_and_consent_enforcement(tmp_path: Path) -> None:
    async def scenario() -> None:
        script = text_reply("Auth verified.")
        sigint_before = signal.getsignal(signal.SIGINT)
        sigterm_before = signal.getsignal(signal.SIGTERM)
        async with MaxAIHarness(tmp_path / "enabled", scripted_model=script) as harness:
            assert signal.getsignal(signal.SIGINT) is sigint_before
            assert signal.getsignal(signal.SIGTERM) is sigterm_before

            status_resp = await harness.status()
            assert status_resp.status_code == 200
            status_body = status_resp.json()
            assert status_body["ready"] is True
            assert status_body["provider"] == "lmstudio"

            unauthenticated = await harness.chat("auth-1", "hi", headers={})
            assert unauthenticated.status_code == 401
            assert script.calls == []

            wrong_token = await harness.chat(
                "auth-2",
                "hi",
                headers={"Authorization": "Bearer wrong-token"},
            )
            assert wrong_token.status_code == 401
            assert script.calls == []

            authorized = await harness.chat("auth-3", "hi", headers=AUTH_HEADERS)
            assert authorized.status_code == 200
            assert authorized.done_at_end is True
            assert authorized.text() == "Auth verified."
            assert len(script.calls) == 1

        assert signal.getsignal(signal.SIGINT) is sigint_before
        assert signal.getsignal(signal.SIGTERM) is sigterm_before

        disabled_script = text_reply("Should never run.")
        async with MaxAIHarness(
            tmp_path / "disabled",
            scripted_model=disabled_script,
            enabled=False,
        ) as disabled_harness:
            refused = await disabled_harness.chat("auth-4", "hi")
            assert refused.status_code == 403
            assert refused.json()["detail"]["code"] == "assistant_disabled"
            assert disabled_script.calls == []

        stale_consent_script = text_reply("Should never run.")
        async with MaxAIHarness(
            tmp_path / "stale-consent",
            scripted_model=stale_consent_script,
            consent_revision=999,
        ) as stale_consent_harness:
            refused = await stale_consent_harness.chat("auth-5", "hi")
            assert refused.status_code == 403
            assert refused.json()["detail"]["code"] == "assistant_consent_required"
            assert stale_consent_script.calls == []

    asyncio.run(scenario())


def test_layer1_plain_text_script_and_sse_ordering(tmp_path: Path) -> None:
    async def scenario() -> None:
        script = text_reply("Hello ", "from MaxAI.")
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "plain-text-1",
                "Explain TWR briefly.",
                context={"page": "overview", "timezone": "Europe/London"},
            )
            assert turn.status_code == 200
            assert turn.saw_done is True
            assert turn.done_at_end is True
            assert turn.text() == "Hello from MaxAI."
            assert turn.tool_inputs() == []
            assert turn.tool_outputs() == []
            assert turn.errors() == []

            types = turn.event_types()
            assert types[0] == "start"
            assert _first_index(types, "start") < _first_index(types, "start-step")
            assert _first_index(types, "start-step") < _first_index(types, "data-maxai-block")
            assert _first_index(types, "data-maxai-block") < _first_index(
                types, "data-conversation-saved"
            )
            assert _first_index(types, "data-conversation-saved") < _first_index(
                types, "finish-step"
            )
            assert _first_index(types, "finish-step") < _first_index(types, "finish")
            assert not any(kind in {"text-start", "text-delta", "text-end"} for kind in types)
            assert len(script.calls) == 1

    asyncio.run(scenario())


def test_layer1_single_real_tool_call_and_continuation(tmp_path: Path) -> None:
    async def scenario() -> None:
        observed_tool_payload: list[dict[str, Any]] = []

        def build_answer(returns: list[Any]) -> tuple[str, ...]:
            payload = returns[0].content
            assert isinstance(payload, dict)
            observed_tool_payload.append(payload)
            total_slot = _slot_id(payload, "total_value_gbp", "invest")
            return (
                f"Your Invest account total is [[{total_slot}]].",
                " Verified from the pinned snapshot.",
            )

        script = tool_then_answer(
            "portfolio_overview",
            {"scope": "invest"},
            build_answer,
            tool_call_id="call_overview_1",
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "single-tool-1",
                "What is my Invest account total?",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert turn.status_code == 200
            assert turn.saw_done is True
            assert turn.done_at_end is True
            assert (
                turn.headers.get("x-assistant-snapshot-id") == harness.workspace.primary_snapshot_id
            )
            assert len(script.calls) == 2
            assert len(observed_tool_payload) == 1

            payload = observed_tool_payload[0]
            assert payload["status"] == "partial"
            assert payload["scope"] == "invest"
            assert payload["snapshot_id"] == harness.workspace.primary_snapshot_id
            assert round(payload["data"]["total_value_gbp"], 3) == 1005.657
            assert payload["evidence_id"].startswith("ev_")

            inputs = turn.tool_inputs()
            outputs = turn.tool_outputs()
            assert len(inputs) == 1
            assert len(outputs) == 1
            assert inputs[0]["toolCallId"] == "call_overview_1"
            assert inputs[0]["toolName"] == "portfolio_overview"
            assert outputs[0]["toolCallId"] == "call_overview_1"
            assert outputs[0]["output"] == payload

            types = turn.event_types()
            assert _first_index(types, "tool-input-available") < _first_index(
                types, "tool-output-available"
            )
            assert _first_index(types, "tool-output-available") < _first_index(
                types, "data-maxai-block"
            )
            assert _first_index(types, "data-maxai-block") < _first_index(
                types, "data-conversation-saved"
            )
            assert not any(kind in {"text-start", "text-delta", "text-end"} for kind in types)
            assert "£1,005.66" in turn.text()
            assert turn.blocks()[0]["data"]["citations"][0]["evidenceId"] == payload["evidence_id"]

            assert len(harness.turn_caches) == 1
            cache = harness.turn_caches[-1]
            assert isinstance(cache, TurnSnapshotCache)
            assert not isinstance(cache.unwrap(), TurnSnapshotCache)
            assert cache.enabled is True
            assert cache.stats().physical_reads >= 1

    asyncio.run(scenario())


def test_layer1_parallel_two_real_tools_and_turn_cache_reuse(tmp_path: Path) -> None:
    async def scenario() -> None:
        def build_answer(returns: list[Any]) -> tuple[str, ...]:
            by_name = {part.tool_name: part.content for part in returns}
            overview = by_name["portfolio_overview"]
            holdings = by_name["list_holdings"]
            assert overview["status"] == "partial"
            assert holdings["status"] in {"ok", "partial"}
            total_slot = _slot_id(overview, "total_value_gbp", "invest")
            ticker_slot = _slot_id(holdings, "ticker", "invest")
            return (f"Invest total [[{total_slot}]]; top holding [[{ticker_slot}]].",)

        script = parallel_tools_then_answer(
            [
                ToolCallSpec("portfolio_overview", {"scope": "invest"}, tool_call_id="call_par_1"),
                ToolCallSpec(
                    "list_holdings", {"scope": "invest", "limit": 5}, tool_call_id="call_par_2"
                ),
            ],
            build_answer,
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "parallel-tools-1",
                "Show my Invest total and top holdings.",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert turn.status_code == 200
            assert turn.saw_done is True
            assert turn.done_at_end is True
            assert len(script.calls) == 2

            inputs = {item["toolCallId"]: item for item in turn.tool_inputs()}
            outputs = {item["toolCallId"]: item for item in turn.tool_outputs()}
            assert set(inputs) == {"call_par_1", "call_par_2"}
            assert set(outputs) == {"call_par_1", "call_par_2"}
            assert inputs["call_par_1"]["toolName"] == "portfolio_overview"
            assert inputs["call_par_2"]["toolName"] == "list_holdings"
            assert outputs["call_par_1"]["output"]["status"] == "partial"
            assert outputs["call_par_2"]["output"]["status"] in {"ok", "partial"}
            assert outputs["call_par_2"]["output"]["data"]["items"][0]["ticker"] == "TEST"
            assert "TEST" in turn.text()

            assert len(harness.turn_caches) == 1
            cache = harness.turn_caches[-1]
            assert not isinstance(cache.unwrap(), TurnSnapshotCache)
            assert cache.enabled is True
            assert cache.stats().hits >= 1

    asyncio.run(scenario())


def test_layer1_tool_error_retries_with_fixed_arguments(tmp_path: Path) -> None:
    async def scenario() -> None:
        def build_answer(returns: list[Any]) -> tuple[str, ...]:
            payload = returns[0].content
            assert payload["status"] == "ok"
            event_id = payload["data"]["items"][0]["id"]
            return (f"Latest earnings record is {event_id}.",)

        script = retry_after_tool_error(
            bad_call=ToolCallSpec(
                "read_research_lens",
                {"ticker": "TEST", "lens": "fundamentals", "field": "earningsEvents"},
                tool_call_id="call_wrong_lens",
            ),
            fixed_call=ToolCallSpec(
                "read_research_lens",
                {"ticker": "TEST", "lens": "analyst", "field": "earningsEvents"},
                tool_call_id="call_fixed_lens",
            ),
            answer=build_answer,
            expected_error_substring="analyst lens",
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "retry-tool-1",
                "Check TEST earnings events.",
                context={"page": "research", "ticker": "TEST", "timezone": "Europe/London"},
            )
            assert turn.status_code == 200
            assert turn.saw_done is True
            assert turn.done_at_end is True
            assert len(script.calls) == 3

            inputs = [item["toolCallId"] for item in turn.tool_inputs()]
            assert inputs == ["call_wrong_lens", "call_fixed_lens"]
            outputs = {item["toolCallId"]: item["output"] for item in turn.tool_outputs()}
            assert "call_fixed_lens" in outputs
            assert outputs["call_fixed_lens"]["status"] == "ok"
            assert outputs["call_fixed_lens"]["data"]["items"][0]["id"] == "synthetic-report"
            assert "synthetic-report" in turn.text()

    asyncio.run(scenario())


def test_layer1_invalid_schema_argument_triggers_retry_and_recovers(tmp_path: Path) -> None:
    async def scenario() -> None:
        script = retry_after_tool_error(
            bad_call=ToolCallSpec(
                "portfolio_overview",
                {"scope": "invalid_scope"},
                tool_call_id="call_bad_schema",
            ),
            fixed_call=ToolCallSpec(
                "portfolio_overview",
                {"scope": "invest"},
                tool_call_id="call_good_schema",
            ),
            answer=lambda returns: (
                f"Recovered Invest overview [[{_slot_id(returns[0].content, 'total_value_gbp', 'invest')}]].",
            ),
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "retry-schema-1",
                "Overview please.",
                context={"page": "overview", "timezone": "Europe/London"},
            )
            assert turn.status_code == 200
            assert turn.done_at_end is True
            assert len(script.calls) == 3
            outputs = {item["toolCallId"]: item["output"] for item in turn.tool_outputs()}
            assert outputs["call_good_schema"]["status"] == "partial"
            assert outputs["call_good_schema"]["scope"] == "invest"
            assert "Recovered Invest overview" in turn.text()

    asyncio.run(scenario())


def test_layer1_external_network_guard_blocks_non_loopback(
    network_guard: NetworkGuard,
) -> None:
    with network_guard.expect_block():
        with pytest.raises(AssertionError, match=r"socket\.getaddrinfo"):
            socket.getaddrinfo("example.com", 443)
        with pytest.raises(AssertionError, match=r"socket\.gethostbyname"):
            socket.gethostbyname("example.com")
        with pytest.raises(AssertionError, match=r"socket\.gethostbyname_ex"):
            socket.gethostbyname_ex("example.com")
        with pytest.raises(AssertionError, match=r"socket\.gethostbyaddr"):
            socket.gethostbyaddr("93.184.216.34")
        with pytest.raises(AssertionError, match=r"socket\.create_connection"):
            socket.create_connection(("93.184.216.34", 443), timeout=1.0)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tcp_sock:
            with pytest.raises(AssertionError, match=r"socket\.socket\.connect"):
                tcp_sock.connect(("93.184.216.34", 443))
            with pytest.raises(AssertionError, match=r"socket\.socket\.connect_ex"):
                tcp_sock.connect_ex(("93.184.216.34", 443))

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp_sock:
            with pytest.raises(AssertionError, match=r"socket\.socket\.sendto"):
                udp_sock.sendto(b"ping", ("93.184.216.34", 53))
            if hasattr(udp_sock, "sendmsg"):
                with pytest.raises(AssertionError, match=r"socket\.socket\.sendmsg"):
                    udp_sock.sendmsg([b"ping"], (), 0, ("93.184.216.34", 53))

        async def check_asyncio_hooks() -> None:
            loop = asyncio.get_running_loop()
            with pytest.raises(AssertionError, match=r"BaseEventLoop\.getaddrinfo"):
                await loop.getaddrinfo("example.com", 443)
            with pytest.raises(AssertionError, match=r"BaseEventLoop\.create_connection"):
                await loop.create_connection(asyncio.Protocol, "93.184.216.34", 443)
            with pytest.raises(AssertionError, match=r"BaseEventLoop\.create_datagram_endpoint"):
                await loop.create_datagram_endpoint(
                    asyncio.DatagramProtocol, remote_addr=("93.184.216.34", 53)
                )

        asyncio.run(check_asyncio_hooks())

    assert network_guard.violations == []

    with pytest.raises(AssertionError, match=r"socket\.getaddrinfo"):
        socket.getaddrinfo("example.com", 443)
    assert network_guard.violations == [
        "MaxAI integration tests must not access external network via "
        "socket.getaddrinfo: 'example.com'"
    ]
    network_guard.violations.clear()


def _publish_canary_snapshots(harness: MaxAIHarness, turns: int) -> list[str]:
    snapshots: list[str] = []
    for turn in range(1, turns + 1):
        canary = f"SYNTH_TOOL_RAW_CANARY_{turn:02d}"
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
                                        "description": f"{canary}_" + ("x" * 4000),
                                    }
                                    for i in range(6)
                                ],
                            },
                        }
                    ]
                }
            },
        )
        snapshots.append(manifest.run_id)
    return snapshots


def _assert_paired_outbound_tools(messages: list[Any]) -> dict[str, ToolReturnPart]:
    calls: dict[str, ToolCallPart] = {}
    returns: dict[str, ToolReturnPart] = {}
    for msg in messages:
        if isinstance(msg, ModelResponse):
            for part in msg.parts:
                if isinstance(part, ToolCallPart):
                    calls[part.tool_call_id] = part
        elif isinstance(msg, ModelRequest):
            for part in msg.parts:
                if isinstance(part, ToolReturnPart):
                    returns[part.tool_call_id] = part
    assert set(calls) == set(returns)
    for call_id, call_part in calls.items():
        assert returns[call_id].tool_name == call_part.tool_name
    return returns


def test_layer1_ten_turn_history_trims_earlier_tools_and_preserves_sqlite(tmp_path: Path) -> None:
    turn_words = ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")

    async def scenario() -> None:
        script = ScriptedModel(context_window=128_000)
        for turn in range(1, 11):
            expected_canary = f"SYNTH_TOOL_RAW_CANARY_{turn:02d}"
            turn_word = turn_words[turn - 1]
            if turn == 3:

                async def _turn3_reply(
                    messages: list[Any], _info: Any, expected: str = expected_canary
                ) -> Any:
                    returns = latest_tool_returns(messages)
                    by_name = {part.tool_name: part.content for part in returns}
                    assert expected in json.dumps(by_name["read_research_lens"])
                    assert by_name["position_detail"]["scope"] == "invest"
                    yield "Turn three verified overview and research."

                script.enqueue(
                    ToolCallsStep(
                        calls=(
                            ToolCallSpec(
                                "position_detail",
                                {"scope": "invest", "ticker": "TEST"},
                                tool_call_id="call_l1_t03_pos",
                            ),
                            ToolCallSpec(
                                "read_research_lens",
                                {"ticker": "TEST", "lens": "fundamentals"},
                                tool_call_id="call_l1_t03",
                            ),
                        )
                    ),
                    DynamicStep(_turn3_reply),
                )
                continue

            def build_reply(
                returns: list[Any], label: str = turn_word, canary: str = expected_canary
            ) -> tuple[str, ...]:
                payload = returns[0].content
                assert canary in json.dumps(payload)
                return (f"Turn {label} verified snapshot.",)

            script.enqueue(
                *tool_then_answer_steps(
                    "read_research_lens",
                    {"ticker": "TEST", "lens": "fundamentals"},
                    build_reply,
                    tool_call_id=f"call_l1_t{turn:02d}",
                )
            )

        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            snapshots = _publish_canary_snapshots(harness, 10)
            streamed_outputs: dict[str, Any] = {}
            streamed_texts: list[str] = []

            for turn_no, snapshot_id in enumerate(snapshots, start=1):
                completed = await harness.chat(
                    "l1-ten-turns",
                    f"User question {turn_no} on snapshot {snapshot_id}",
                    message_id=f"u{turn_no}",
                    context={
                        "page": "research",
                        "ticker": "TEST",
                        "lens": "fundamentals",
                        "snapshotId": snapshot_id,
                        "timezone": "Europe/London",
                    },
                )
                assert completed.status_code == 200
                assert completed.done_at_end is True
                for item in completed.tool_outputs():
                    streamed_outputs[item["toolCallId"]] = item["output"]
                streamed_texts.append(completed.text())

            assert len(script.calls) == 20
            expected_call_ids = {f"call_l1_t{t:02d}" for t in range(1, 11)} | {"call_l1_t03_pos"}
            assert set(streamed_outputs) == expected_call_ids

            final_outbound = script.calls[-1].messages
            returns_by_id = _assert_paired_outbound_tools(final_outbound)
            assert set(returns_by_id) == expected_call_ids

            for earlier in range(1, 9):
                part = returns_by_id[f"call_l1_t{earlier:02d}"]
                assert isinstance(part.content, str)
                assert "\n" not in part.content
                assert "tool=read_research_lens" in part.content
                assert "ticker=TEST" in part.content
                assert "lens=fundamentals" in part.content
                assert "status=ok" in part.content
                assert f"snapshot={snapshots[earlier - 1]}" in part.content
                assert "call this tool again" in part.content
                assert f"SYNTH_TOOL_RAW_CANARY_{earlier:02d}" not in repr(final_outbound)

            pos_part = returns_by_id["call_l1_t03_pos"]
            assert isinstance(pos_part.content, str)
            assert "\n" not in pos_part.content
            assert "tool=position_detail" in pos_part.content
            assert "scope=invest" in pos_part.content
            assert "ticker=TEST" in pos_part.content
            assert f"snapshot={snapshots[2]}" in pos_part.content

            for recent in (9, 10):
                part = returns_by_id[f"call_l1_t{recent:02d}"]
                assert isinstance(part.content, dict)
                assert part.content == streamed_outputs[f"call_l1_t{recent:02d}"]
                assert f"SYNTH_TOOL_RAW_CANARY_{recent:02d}" in json.dumps(part.content)

            outbound_prompts = [
                part.content
                for msg in final_outbound
                if isinstance(msg, ModelRequest)
                for part in msg.parts
                if isinstance(part, UserPromptPart)
            ]
            assert outbound_prompts == [
                f"User question {t} on snapshot {snapshots[t - 1]}" for t in range(1, 11)
            ]
            outbound_replies = [
                part.content
                for msg in final_outbound
                if isinstance(msg, ModelResponse)
                for part in msg.parts
                if isinstance(part, TextPart)
            ]
            assert outbound_replies == streamed_texts[:9]

            async with harness.reopened_app() as fresh_harness:
                reloaded = (await fresh_harness.get_conversation("l1-ten-turns")).json()
                reloaded_parts = [
                    part for msg in reloaded["messages"] for part in msg.get("parts", [])
                ]
                for call_id, expected_output in streamed_outputs.items():
                    persisted = [
                        part for part in reloaded_parts if part.get("toolCallId") == call_id
                    ]
                    assert len(persisted) == 1
                    assert persisted[0]["output"] == expected_output
                for turn_no in range(1, 11):
                    persisted_turn = [
                        part
                        for part in reloaded_parts
                        if part.get("toolCallId") == f"call_l1_t{turn_no:02d}"
                    ]
                    assert f"SYNTH_TOOL_RAW_CANARY_{turn_no:02d}" in json.dumps(
                        persisted_turn[0]["output"]
                    )

                reloaded_assistant_texts = [
                    text
                    for msg in reloaded["messages"]
                    if msg["role"] == "assistant"
                    if (
                        text := "".join(
                            p["data"]["text"]
                            for p in msg["parts"]
                            if p.get("type") == "data-maxai-block"
                        )
                    )
                ]
                assert reloaded_assistant_texts == streamed_texts

    asyncio.run(scenario())


def test_layer1_scripted_model_exhaustion_reports_sanitized_error(tmp_path: Path) -> None:
    async def scenario() -> None:
        script = ScriptedModel([])
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat("exhausted-1", "hi")
            assert turn.status_code == 200
            errors = turn.errors()
            assert len(errors) == 1
            assert errors[0]["errorText"] == "assistant_failed"
            assert "ScriptedModel exhausted" not in str(errors[0])

    asyncio.run(scenario())


def test_mx2_wrong_lens_recovers_in_same_turn_preserving_call_id(tmp_path: Path) -> None:
    async def scenario() -> None:
        observed_retry: list[RetryPromptPart] = []

        async def handle_retry(messages: list[Any], _info: Any):
            retries = latest_retry_prompts(messages)
            observed_retry.extend(retries)
            assert len(retries) == 1
            assert retries[0].tool_call_id == "call_wrong_lens"
            payload = json.loads(str(retries[0].content))
            assert payload["error_code"] == "tool_invalid_arguments"
            assert payload["retryable"] is True
            assert payload["next_action"] == "correct_arguments"
            assert payload["allowed"] == {"lens": ["analyst"], "discover": [False]}
            yield {
                0: DeltaToolCall(
                    name="read_research_lens",
                    json_args=json.dumps(
                        {"ticker": "TEST", "lens": "analyst", "field": "earningsEvents"}
                    ),
                    tool_call_id="call_wrong_lens",
                )
            }

        from pydantic_ai.models.function import DeltaToolCall

        async def finish_with_fact(messages: list[Any], _info: Any):
            returns = latest_tool_returns(messages)
            assert len(returns) == 1
            assert returns[0].tool_call_id == "call_wrong_lens"
            assert returns[0].content["status"] in {"ok", "partial"}
            assert returns[0].content.get("evidence_id")
            yield "Confirmed analyst lens facts."

        script = ScriptedModel(
            [
                ToolCallsStep(
                    [
                        ToolCallSpec(
                            "read_research_lens",
                            {"ticker": "TEST", "lens": "overview", "field": "earningsEvents"},
                            tool_call_id="call_wrong_lens",
                        )
                    ]
                ),
                DynamicStep(handle_retry),
                DynamicStep(finish_with_fact),
            ]
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "mx2-lens-recovery",
                "Check earnings events for TEST.",
                context={"page": "research", "ticker": "TEST", "timezone": "Europe/London"},
            )
            assert script.errors == [], f"Scripted model callback failed: {script.errors!r}"
            assert turn.status_code == 200
            assert turn.done_at_end is True
            assert turn.errors() == []
            assert "Confirmed analyst lens facts" in turn.text()
            assert len(observed_retry) == 1
            assert [item["toolCallId"] for item in turn.tool_outputs()] == ["call_wrong_lens"]

    asyncio.run(scenario())


def test_mx2_persistent_timeout_keeps_parallel_batch_facts_in_same_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic_ai.models.function import DeltaToolCall
    from trading_max_api import app as app_module

    orig_build = agent_tools.build_assistant_toolset

    def short_calendar_toolset():
        ts = orig_build()
        ts.tools["upcoming_events"].timeout = 0.03
        return ts

    def slow_events(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        time.sleep(0.25)
        return {"status": "ok"}

    monkeypatch.setattr(app_module, "build_assistant_toolset", short_calendar_toolset)
    monkeypatch.setattr(agent_tools, "build_assistant_toolset", short_calendar_toolset)
    monkeypatch.setattr(agent_events, "event_data", slow_events)

    async def scenario() -> None:
        batch_state: dict[str, Any] = {}

        async def handle_timeout_retry(messages: list[Any], _info: Any):
            retries = latest_retry_prompts(messages)
            returns = latest_tool_returns(messages)
            assert [r.tool_call_id for r in retries] == ["call_slow_cal"]
            assert [r.tool_call_id for r in returns] == ["call_fast_overview"]
            batch_state["overview_id"] = returns[0].content["evidence_id"]
            batch_state["total_slot"] = next(
                s["id"] for s in returns[0].content["fact_slots"] if s["field"] == "total_value_gbp"
            )
            batch_state["retry_payload"] = json.loads(str(retries[0].content))
            yield {
                0: DeltaToolCall(
                    name="upcoming_events",
                    json_args=json.dumps(
                        {"scope": "invest", "start": "2026-02-01", "end": "2026-02-10"}
                    ),
                    tool_call_id="call_slow_cal",
                )
            }

        async def answer_after_exhausted(messages: list[Any], _info: Any):
            returns = latest_tool_returns(messages)
            assert [r.tool_call_id for r in returns] == ["call_slow_cal"]
            cal_res = returns[0].content
            assert cal_res["status"] == "unavailable"
            assert cal_res["quality"]["error_category"] == "timeout"
            assert cal_res["quality"]["error_code"] == "tool_timed_out"
            assert cal_res["quality"]["retryable"] is False
            assert cal_res["quality"]["next_action"] == "use_alternative"
            batch_state["cal_id"] = cal_res["evidence_id"]
            yield (
                f"Invest overview confirmed at [[{batch_state['total_slot']}]]; "
                "upcoming calendar timed out."
            )

        script = ScriptedModel(
            [
                ToolCallsStep(
                    [
                        ToolCallSpec(
                            "portfolio_overview",
                            {"scope": "invest"},
                            tool_call_id="call_fast_overview",
                        ),
                        ToolCallSpec(
                            "upcoming_events",
                            {"scope": "invest", "start": "2026-02-01", "end": "2026-02-10"},
                            tool_call_id="call_slow_cal",
                        ),
                    ]
                ),
                DynamicStep(handle_timeout_retry),
                DynamicStep(answer_after_exhausted),
            ]
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "mx2-parallel-timeout",
                "Give me my Invest total and upcoming events.",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert script.errors == [], f"Scripted model callback failed: {script.errors!r}"
            assert turn.status_code == 200
            assert turn.done_at_end is True
            assert turn.errors() == []
            assert batch_state["retry_payload"]["error_code"] == "tool_timed_out"
            assert batch_state["retry_payload"]["retryable"] is True
            assert batch_state["retry_payload"]["next_action"] == "retry_once"
            assert "Invest overview confirmed" in turn.text()
            assert "upcoming calendar timed out" in turn.text()
            outputs = {item["toolCallId"]: item["output"] for item in turn.tool_outputs()}
            assert outputs["call_fast_overview"]["status"] in {"ok", "partial"}
            assert outputs["call_fast_overview"]["data"]["total_value_gbp"] > 0
            assert outputs["call_slow_cal"]["quality"]["next_action"] == "use_alternative"

    asyncio.run(scenario())


def test_mx2_complete_json_syntax_error_fails_to_tool_failed_and_keeps_batch_facts(
    tmp_path: Path,
) -> None:
    from pydantic_ai.models.function import DeltaToolCall

    async def scenario() -> None:
        state: dict[str, Any] = {}

        async def retry_trailing_comma(messages: list[Any], _info: Any):
            retries = latest_retry_prompts(messages)
            returns = latest_tool_returns(messages)
            assert [r.tool_call_id for r in retries] == ["call_bad_json"]
            assert [r.tool_call_id for r in returns] == ["call_ok_overview"]
            state["overview_id"] = returns[0].content["evidence_id"]
            state["total_slot"] = next(
                s["id"] for s in returns[0].content["fact_slots"] if s["field"] == "total_value_gbp"
            )
            state["retry_payload"] = json.loads(str(retries[0].content))
            yield {
                0: DeltaToolCall(
                    name="upcoming_events",
                    json_args='{"scope":"invest",}',
                    tool_call_id="call_bad_json",
                )
            }

        async def answer_with_partial_batch(messages: list[Any], _info: Any):
            returns = latest_tool_returns(messages)
            assert [r.tool_call_id for r in returns] == ["call_bad_json"]
            assert returns[0].outcome == "failed"
            state["failed_payload"] = json.loads(str(returns[0].content))
            yield f"Invest overview confirmed at [[{state['total_slot']}]]; calendar arguments failed."

        script = ScriptedModel(
            [
                ToolCallsStep(
                    (
                        ToolCallSpec(
                            "portfolio_overview",
                            {"scope": "invest"},
                            tool_call_id="call_ok_overview",
                        ),
                        ToolCallSpec(
                            "upcoming_events",
                            '{"scope":"invest",}',
                            tool_call_id="call_bad_json",
                        ),
                    )
                ),
                DynamicStep(retry_trailing_comma),
                DynamicStep(answer_with_partial_batch),
            ]
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "mx2-complete-json-invalid",
                "Give me Invest overview and upcoming events.",
                context={"page": "overview", "timezone": "Europe/London"},
            )
            assert script.errors == [], f"Scripted model callback failed: {script.errors!r}"
            assert turn.status_code == 200
            assert turn.done_at_end is True
            assert turn.errors() == []
            assert "Invest overview confirmed" in turn.text()
            assert state["retry_payload"]["invalid"] == ["arguments"]
            assert state["failed_payload"]["error_code"] == "tool_invalid_arguments"
            assert state["failed_payload"]["retryable"] is False
            assert state["failed_payload"]["next_action"] == "continue_without"
            outputs = {item["toolCallId"]: item["output"] for item in turn.tool_outputs()}
            assert outputs["call_ok_overview"]["status"] in {"ok", "partial"}
            assert outputs["call_ok_overview"]["data"]["total_value_gbp"] > 0

    asyncio.run(scenario())


def test_mx2_earnings_discover_true_suggests_discover_false_and_recovers(
    tmp_path: Path,
) -> None:
    from pydantic_ai.models.function import DeltaToolCall

    async def scenario() -> None:
        observed_retry: list[dict[str, Any]] = []

        async def handle_retry(messages: list[Any], _info: Any):
            retries = latest_retry_prompts(messages)
            assert len(retries) == 1
            payload = json.loads(str(retries[0].content))
            observed_retry.append(payload)
            yield {
                0: DeltaToolCall(
                    name="read_research_lens",
                    json_args=json.dumps(
                        {
                            "ticker": "TEST",
                            "lens": "analyst",
                            "field": "earningsEvents",
                            "discover": False,
                        }
                    ),
                    tool_call_id="call_discover_earnings",
                )
            }

        async def finish(messages: list[Any], _info: Any):
            returns = latest_tool_returns(messages)
            assert len(returns) == 1
            assert returns[0].content["status"] == "ok"
            assert returns[0].content.get("evidence_id")
            yield "Earnings event confirmed."

        script = ScriptedModel(
            [
                ToolCallsStep(
                    (
                        ToolCallSpec(
                            "read_research_lens",
                            {
                                "ticker": "TEST",
                                "field": "earningsEvents",
                                "lens": "analyst",
                                "discover": True,
                            },
                            tool_call_id="call_discover_earnings",
                        ),
                    )
                ),
                DynamicStep(handle_retry),
                DynamicStep(finish),
            ]
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "mx2-earnings-discover",
                "Check TEST earnings events.",
                context={"page": "research", "ticker": "TEST", "timezone": "Europe/London"},
            )
            assert script.errors == [], f"Scripted model callback failed: {script.errors!r}"
            assert turn.status_code == 200
            assert turn.done_at_end is True
            assert turn.errors() == []
            assert observed_retry == [
                {
                    "error_code": "tool_invalid_arguments",
                    "retryable": True,
                    "next_action": "correct_arguments",
                    "message": "Earnings events are available from the analyst lens.",
                    "allowed": {"lens": ["analyst"], "discover": [False]},
                }
            ]
            assert "Earnings event" in turn.text()

    asyncio.run(scenario())
