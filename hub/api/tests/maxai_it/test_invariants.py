"""Current-baseline invariants that must hold today across streaming, storage, and isolation."""

from __future__ import annotations

import asyncio
import gc
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai import ModelRetry
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall
from trading_max.llm import ModelConnection
from trading_max.llm import build_model as real_build_model
from trading_max_api import app as app_module

from .harness import MaxAIHarness
from .openai_stub import (
    CapturedStubRequest,
    LocalOpenAIStub,
    StubDynamicResponse,
    StubTextStream,
    StubToolCall,
    StubToolCallsStream,
)
from .scripted_model import (
    DynamicStep,
    ErrorStep,
    Gate,
    ScriptedModel,
    TextStep,
    ToolCallSpec,
    ToolCallsStep,
    latest_retry_prompts,
    latest_tool_returns,
    retry_after_tool_error,
    tool_then_answer,
    tool_then_answer_steps,
)


def _slot_id(payload: dict[str, Any], field: str, scope: str | None = None) -> str:
    for entry in payload.get("fact_slots", ()):
        if entry.get("field") == field and (scope is None or entry.get("scope") == scope):
            return str(entry["id"])
    raise AssertionError(f"Missing slot for field={field!r}, scope={scope!r} in {payload!r}")


def _assistant_texts(reloaded_body: dict[str, Any]) -> list[str]:
    texts: list[str] = []
    for msg in reloaded_body["messages"]:
        if msg["role"] != "assistant":
            continue
        combined = "".join(
            part["data"]["text"]
            if part.get("type") == "data-maxai-block"
            else part.get("text", "")
            if part.get("type") == "text"
            else ""
            for part in msg["parts"]
        )
        if combined:
            texts.append(combined)
    return texts


def test_gate_proves_first_segment_arrives_before_second_is_generated(tmp_path: Path) -> None:
    async def scenario() -> None:
        gate = Gate()
        script = tool_then_answer(
            "read_portfolio",
            {"view": "overview", "scope": "invest"},
            lambda returns: (
                f"First live block [[{_slot_id(returns[0].content, 'total_value_gbp', 'invest')}]]. ",
                f"Second gated block [[{_slot_id(returns[0].content, 'cash_gbp', 'invest')}]].",
            ),
            gate=gate,
            gate_after_index=1,
        )
        async with (
            MaxAIHarness(tmp_path, scripted_model=script) as harness,
            harness.open_chat_stream(
                "gate-live-1",
                "Stream two parts.",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            ) as stream,
        ):
            assert stream.response is not None
            assert stream.response.status_code == 200
            first_block = await stream.next_matching(
                lambda event: event.get("type") == "data-maxai-block"
            )
            assert first_block["data"]["text"] == "First live block £1,005.66."
            await gate.wait_until_reached()
            assert gate.continued is False
            assert "Second gated block" not in stream.text()

            gate.open()
            await stream.drain()
            assert gate.continued is True
            assert stream.saw_done is True
            assert stream.done_at_end is True
            assert stream.text() == "First live block £1,005.66. Second gated block £100.00."
            assert not any(
                event.get("type") in {"text-start", "text-delta", "text-end"}
                for event in stream.events
            )

    asyncio.run(scenario())


def test_stop_mid_stream_blocks_late_content_and_releases_conversation(tmp_path: Path) -> None:
    async def scenario() -> None:
        gate = Gate()
        script = ScriptedModel(
            [
                *tool_then_answer_steps(
                    "read_portfolio",
                    {"scope": "invest", "view": "overview"},
                    lambda returns: (
                        f"Visible before stop [[{_slot_id(returns[0].content, 'total_value_gbp', 'invest')}]]. ",
                        "LATE_FORBIDDEN_TAIL",
                    ),
                    gate=gate,
                    gate_after_index=1,
                ),
                TextStep(chunks=("Fresh turn after stop.",)),
            ]
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            async with harness.open_chat_stream(
                "stop-chat-1",
                "Start answering.",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            ) as stream:
                assert stream.response is not None
                assert stream.response.status_code == 200
                first_block = await stream.next_matching(
                    lambda event: event.get("type") == "data-maxai-block"
                )
                assert first_block["data"]["text"] == "Visible before stop £1,005.66."
                await gate.wait_until_reached()
                assert gate.continued is False

                await stream.close()
                assert "LATE_FORBIDDEN_TAIL" not in stream.text()

            await harness.wait_until_idle()
            gate.open()
            assert gate.cancelled is True
            assert gate.continued is False
            listed = await harness.list_conversations()
            assert listed.status_code == 200
            assert [row["id"] for row in listed.json()] == ["stop-chat-1"]
            partial = await harness.get_conversation("stop-chat-1")
            assert partial.status_code == 200
            partial_body = partial.json()
            assert _assistant_texts(partial_body) == ["Visible before stop £1,005.66."]
            assert [
                part["data"]
                for message in partial_body["messages"]
                for part in message["parts"]
                if part["type"] == "data-turn-outcome"
            ] == [{"attempt_id": first_block["data"]["attempt_id"], "outcome": "interrupted"}]
            assert "LATE_FORBIDDEN_TAIL" not in str(partial_body)

            follow_up = await harness.chat("stop-chat-1", "Try again.", message_id="u2")
            assert follow_up.status_code == 200
            assert follow_up.text() == "Fresh turn after stop."
            stored = (await harness.get_conversation("stop-chat-1")).json()
            assert _assistant_texts(stored) == [
                "Visible before stop £1,005.66.",
                "Fresh turn after stop.",
            ]
            assert "LATE_FORBIDDEN_TAIL" not in str(stored)

    asyncio.run(scenario())


def _model_http_client(model: Any) -> Any:
    provider = getattr(model, "provider", None)
    client = getattr(provider, "_own_http_client", None)
    if client is not None:
        return client
    sdk_client = getattr(model, "client", None)
    return getattr(sdk_client, "_client", None)


def test_stop_during_downstream_asgi_send_releases_slot_and_model_mx25(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    built_models: list[Any] = []

    def capture_build_model(connection: ModelConnection, **kwargs: Any) -> Any:
        model = real_build_model(connection, **kwargs)
        built_models.append(model)
        return model

    monkeypatch.setattr(app_module, "build_model", capture_build_model)

    async def scenario() -> None:
        send_gate = Gate()
        block_count = 0

        def stream_verified_blocks(request: CapturedStubRequest) -> StubTextStream:
            tool_msgs = [m for m in request.json_body["messages"] if m.get("role") == "tool"]
            payload = json.loads(tool_msgs[-1]["content"])
            total_slot = _slot_id(payload, "total_value_gbp", "invest")
            cash_slot = _slot_id(payload, "cash_gbp", "invest")
            return StubTextStream(
                chunks=(
                    f"First chunk visible [[{total_slot}]]. ",
                    f"Second chunk held in downstream send [[{cash_slot}]]. ",
                    "Third chunk queued. ",
                    "Fourth chunk queued. ",
                    "Fifth chunk queued.",
                )
            )

        stub = LocalOpenAIStub(
            [
                StubToolCallsStream(
                    calls=(
                        StubToolCall(
                            "read_portfolio",
                            {"scope": "invest", "view": "overview"},
                            tool_call_id="call_mx25_overview",
                        ),
                    )
                ),
                StubDynamicResponse(stream_verified_blocks),
                StubTextStream(chunks=("Immediate retry succeeded after downstream disconnect.",)),
            ]
        )

        def send_gate_wrapper(app: Any) -> Any:
            async def asgi(scope: Any, receive: Any, send: Any) -> None:
                async def gated_send(message: Any) -> None:
                    nonlocal block_count
                    if scope["type"] == "http" and message["type"] == "http.response.body":
                        body = message.get("body", b"")
                        if b'"data-maxai-block"' in body:
                            block_count += 1
                            if block_count == 2:
                                await send_gate.pause()
                    await send(message)

                await app(scope, receive, gated_send)

            return asgi

        gc_was_enabled = gc.isenabled()
        async with (
            stub,
            MaxAIHarness(
                tmp_path,
                local_stub=stub,
                asgi_wrapper=send_gate_wrapper,
            ) as harness,
        ):
            try:
                async with harness.open_chat_stream(
                    "mx25-disconnect",
                    "Stream chunks.",
                    context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
                ) as stream:
                    assert stream.response is not None
                    assert stream.response.status_code == 200
                    first_block = await stream.next_matching(
                        lambda event: event.get("type") == "data-maxai-block"
                    )
                    assert first_block["data"]["text"] == "First chunk visible £1,005.66."
                    await send_gate.wait_until_reached()
                    assert len(built_models) == 1
                    first_client = _model_http_client(built_models[0])
                    assert first_client is not None
                    assert first_client.is_closed is False
                    gc.disable()
                    await stream.close()

                await asyncio.sleep(0.05)
                send_gate.open()
                await harness.wait_until_requests_drained()

                leaked_slot = "mx25-disconnect" in harness.app.state.assistant._active
                model_client_closed = first_client.is_closed
                assert not leaked_slot
                assert model_client_closed
                follow_up = await harness.chat(
                    "mx25-disconnect",
                    "Retry immediately.",
                    message_id="u2",
                )
                assert follow_up.status_code == 200
                assert follow_up.done_at_end is True
                assert follow_up.text() == "Immediate retry succeeded after downstream disconnect."
                assert len(built_models) == 2
                second_client = _model_http_client(built_models[1])
                assert second_client is not None
                assert second_client.is_closed is True
                assert harness.app.state.assistant._active == {}
            finally:
                send_gate.open()
                if gc_was_enabled:
                    gc.enable()
                    gc.collect()

    asyncio.run(scenario())


def test_persisted_sqlite_conversation_matches_stream_across_app_reload(tmp_path: Path) -> None:
    async def scenario() -> None:
        def turn1_answer(returns: list[Any]) -> tuple[str, ...]:
            payload = returns[0].content
            total_slot = _slot_id(payload, "total_value_gbp", "invest")
            cash_slot = _slot_id(payload, "cash_gbp", "invest")
            return (
                f"Invest total is [[{total_slot}]]. ",
                f"Cash balance is [[{cash_slot}]].",
            )

        script = tool_then_answer(
            "read_portfolio",
            {"view": "overview", "scope": "invest"},
            turn1_answer,
            tool_call_id="call_persist_1",
        )
        script.enqueue(TextStep(chunks=("Follow-up confirmed on the same conversation.",)))

        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            first = await harness.chat(
                "persist-1",
                "Check my Invest overview.",
                message_id="u1",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert first.status_code == 200
            assert first.done_at_end is True
            assert any(e.get("type") == "data-conversation-saved" for e in first.events)
            first_output = first.tool_outputs()[0]["output"]
            assert len(first.blocks()) == 2
            assert "£1,005.66" in first.text()
            assert "£100.00" in first.text()

            second = await harness.chat(
                "persist-1",
                "Thanks, confirm that.",
                message_id="u2",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert second.status_code == 200
            assert second.done_at_end is True
            assert any(e.get("type") == "data-conversation-saved" for e in second.events)

            live_reload = await harness.get_conversation("persist-1")
            assert live_reload.status_code == 200
            live_messages = live_reload.json()["messages"]

        async with MaxAIHarness(tmp_path, scripted_model=ScriptedModel([])) as fresh_harness:
            reopened = await fresh_harness.get_conversation("persist-1")
            assert reopened.status_code == 200
            reopened_body = reopened.json()
            assert reopened_body["id"] == "persist-1"
            assert reopened_body["messages"] == live_messages

            roles = [msg["role"] for msg in reopened_body["messages"]]
            assert roles == ["user", "assistant", "user", "assistant"]

            all_parts = [part for msg in reopened_body["messages"] for part in msg.get("parts", [])]
            tool_parts = [part for part in all_parts if part.get("toolCallId") == "call_persist_1"]
            assert len(tool_parts) == 1
            assert tool_parts[0]["output"] == first_output

            turn1_blocks = [
                part
                for part in reopened_body["messages"][1]["parts"]
                if part.get("type") == "data-maxai-block"
            ]
            turn2_blocks = [
                part
                for part in reopened_body["messages"][3]["parts"]
                if part.get("type") == "data-maxai-block"
            ]
            assert turn1_blocks == first.blocks()
            assert turn2_blocks == second.blocks()

            user_texts = [
                "".join(part.get("text", "") for part in msg["parts"] if part.get("type") == "text")
                for msg in reopened_body["messages"]
                if msg["role"] == "user"
            ]
            assert user_texts == ["Check my Invest overview.", "Thanks, confirm that."]
            assert _assistant_texts(reopened_body) == [first.text(), second.text()]

    asyncio.run(scenario())


def test_cross_account_isolation_blocks_unauthorized_isa_and_broker_total(tmp_path: Path) -> None:
    async def scenario() -> None:
        invest_only_script = retry_after_tool_error(
            bad_call=ToolCallSpec(
                "read_portfolio",
                {"scope": "isa", "view": "overview"},
                tool_call_id="call_forbidden_isa",
            ),
            fixed_call=ToolCallSpec(
                "read_portfolio",
                {"scope": "invest", "view": "overview"},
                tool_call_id="call_allowed_invest",
            ),
            answer=lambda returns: (
                f"Invest only: [[{_slot_id(returns[0].content, 'total_value_gbp', 'invest')}]].",
            ),
            expected_error_substring="account scope is not available",
        )
        async with MaxAIHarness(
            tmp_path,
            scripted_model=invest_only_script,
            allowed_scopes=frozenset({"invest"}),
        ) as harness:
            turn = await harness.chat(
                "iso-account-1",
                "Compare my ISA and Invest totals.",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert turn.status_code == 200
            assert turn.done_at_end is True

            retry_feedback = " ".join(
                str(part.content)
                for part in latest_retry_prompts(invest_only_script.calls[1].messages)
            )
            assert "account scope is not available" in retry_feedback
            assert "FICT" not in retry_feedback
            assert "420" not in retry_feedback
            assert "320" not in retry_feedback

            outputs = turn.tool_outputs()
            assert len(outputs) == 1
            assert outputs[0]["toolCallId"] == "call_allowed_invest"
            payload = outputs[0]["output"]
            assert payload["scope"] == "invest"
            data = payload["data"]
            assert data["currency"] == "GBP"
            assert round(data["total_value_gbp"], 3) == 1005.657
            assert round(data["invested_gbp"], 3) == 900.657
            assert round(data["cash_gbp"], 3) == 100.0
            components = data["components"]
            assert [component["scope"] for component in components] == ["invest"]
            assert round(components[0]["total_value_gbp"], 3) == 1005.657
            assert round(components[0]["invested_gbp"], 3) == 900.657

        broker_total_script = retry_after_tool_error(
            bad_call=ToolCallSpec(
                "read_portfolio",
                {"scope": "broker_total", "view": "holdings"},
                tool_call_id="call_forbidden_combined",
            ),
            fixed_call=ToolCallSpec(
                "read_portfolio",
                {"scope": "invest", "view": "holdings"},
                tool_call_id="call_allowed_holdings",
            ),
            answer=lambda returns: (
                f"Invest holding [[{_slot_id(returns[0].content, 'ticker', 'invest')}]].",
            ),
            expected_error_substring="account scope is not available",
        )
        async with MaxAIHarness(
            tmp_path / "second",
            scripted_model=broker_total_script,
            allowed_scopes=frozenset({"invest"}),
        ) as harness2:
            turn2 = await harness2.chat(
                "iso-account-2",
                "List all my holdings.",
                context={"page": "holdings", "scope": "invest", "timezone": "Europe/London"},
            )
            assert turn2.status_code == 200
            assert turn2.done_at_end is True

            retry_feedback2 = " ".join(
                str(part.content)
                for part in latest_retry_prompts(broker_total_script.calls[1].messages)
            )
            assert "account scope is not available" in retry_feedback2
            assert "FICT" not in retry_feedback2
            assert "420" not in retry_feedback2

            outputs2 = turn2.tool_outputs()
            assert len(outputs2) == 1
            assert outputs2[0]["toolCallId"] == "call_allowed_holdings"
            payload2 = outputs2[0]["output"]
            assert payload2["scope"] == "invest"
            items = payload2["data"]["items"]
            assert [row["ticker"] for row in items] == ["TEST"]
            assert {row["scope"] for row in items} == {"invest"}
            assert all(row["ticker"] != "FICT" for row in items)

    asyncio.run(scenario())


def test_cross_snapshot_isolation_pins_older_snapshot_after_newer_publish(tmp_path: Path) -> None:
    async def scenario() -> None:
        script = ScriptedModel()
        script.enqueue(
            *tool_then_answer_steps(
                "read_portfolio",
                {"scope": "invest", "view": "overview"},
                lambda returns: (
                    f"First snapshot [[{_slot_id(returns[0].content, 'total_value_gbp', 'invest')}]].",
                ),
                tool_call_id="call_snap_1",
            ),
            *tool_then_answer_steps(
                "read_portfolio",
                {"scope": "invest", "view": "overview"},
                lambda returns: (
                    f"Second snapshot [[{_slot_id(returns[0].content, 'total_value_gbp', 'invest')}]].",
                ),
                tool_call_id="call_snap_2",
            ),
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            snap_1 = harness.workspace.primary_snapshot_id
            snap_2 = harness.workspace.publish_newer_snapshot(invest_total=1555.0)
            assert snap_2 != snap_1

            pinned_turn = await harness.chat(
                "snap-pinned-1",
                "Check the older snapshot.",
                context={
                    "page": "overview",
                    "scope": "invest",
                    "snapshotId": snap_1,
                    "timezone": "Europe/London",
                },
            )
            assert pinned_turn.status_code == 200
            assert pinned_turn.done_at_end is True
            assert pinned_turn.headers.get("x-assistant-snapshot-id") == snap_1
            pinned_output = pinned_turn.tool_outputs()[0]["output"]
            assert pinned_output["snapshot_id"] == snap_1
            assert round(pinned_output["data"]["total_value_gbp"], 3) == 1005.657

            latest_turn = await harness.chat(
                "snap-latest-1",
                "Check the latest snapshot.",
                context={
                    "page": "overview",
                    "scope": "invest",
                    "timezone": "Europe/London",
                },
            )
            assert latest_turn.status_code == 200
            assert latest_turn.done_at_end is True
            assert latest_turn.headers.get("x-assistant-snapshot-id") == snap_2
            latest_output = latest_turn.tool_outputs()[0]["output"]
            assert latest_output["snapshot_id"] == snap_2
            assert round(latest_output["data"]["total_value_gbp"], 3) == 1560.0

            missing = await harness.chat(
                "snap-missing-1",
                "Check unknown snapshot.",
                context={"page": "overview", "snapshotId": "nonexistent_snapshot_id"},
            )
            assert missing.status_code == 404

    asyncio.run(scenario())


def test_bilingual_chinese_english_multibyte_streaming_and_reload_without_truncation(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        prompt = "请用简体中文和 English 总结：投资账户（Invest）今日盈亏 £8.76 与 ¥123.45 📊"
        expected = (
            "投资账户（Invest）总资产为 £1,005.66，"
            "折合参考符号 ¥ 与 € 无乱码，"
            "包含四字节表情 📈📊 与英文混合句子 OK。"
        )
        script = tool_then_answer(
            "read_portfolio",
            {"view": "overview", "scope": "invest"},
            lambda returns: (
                f"投资账户（Invest）总资产为 [[{_slot_id(returns[0].content, 'total_value_gbp', 'invest')}]]，",
                "折合参考符号 ¥ 与 € 无乱码，",
                "包含四字节表情 📈📊 与英文混合句子 OK。",
            ),
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "utf8-bilingual-1",
                prompt,
                context={"page": "overview", "scope": "invest", "timezone": "Asia/Shanghai"},
            )
            assert turn.status_code == 200
            assert turn.saw_done is True
            assert turn.done_at_end is True
            assert turn.text() == expected
            assert "\ufffd" not in turn.text()

            listed = (await harness.list_conversations()).json()
            assert listed[0]["id"] == "utf8-bilingual-1"
            assert "投资账户（Invest）" in listed[0]["title"]
            assert "\ufffd" not in listed[0]["title"]

            reloaded = (await harness.get_conversation("utf8-bilingual-1")).json()
            user_text = reloaded["messages"][0]["parts"][0]["text"]
            assert user_text == prompt
            assert _assistant_texts(reloaded) == [expected]

    asyncio.run(scenario())


def test_rejected_sentence_canary_never_enters_sse_or_sqlite(tmp_path: Path) -> None:
    async def scenario() -> None:
        mixed_canary = "CANARY_BAD_MIXED_SENTENCE £999,999.00 [[f999]]."
        zero_fact_preface = "CANARY_ORPHAN_PREFACE_HELD. "
        zero_fact_bad = "CANARY_BAD_ZERO_FACT 42.5%."
        script = ScriptedModel(
            [
                *tool_then_answer_steps(
                    "read_portfolio",
                    {"scope": "invest", "view": "overview"},
                    lambda returns: (
                        f"Your Invest total is [[{_slot_id(returns[0].content, 'total_value_gbp', 'invest')}]]. ",
                        mixed_canary,
                    ),
                ),
                *tool_then_answer_steps(
                    "read_portfolio",
                    {"scope": "invest", "view": "overview"},
                    lambda _returns: (zero_fact_preface, zero_fact_bad),
                ),
                TextStep(chunks=("CANARY_BAD_RETRY 68%.",)),
                *tool_then_answer_steps(
                    "read_portfolio",
                    {"scope": "invest", "view": "overview"},
                    lambda returns: (
                        "Here is your Invest overview. ",
                        f"Total value is [[{_slot_id(returns[0].content, 'total_value_gbp', 'invest')}]].",
                    ),
                ),
            ]
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            mixed = await harness.chat(
                "canary-mixed",
                "Check total and dividend yield.",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert mixed.status_code == 200
            assert mixed.done_at_end is True
            assert [block["data"]["text"] for block in mixed.blocks()] == [
                "Your Invest total is £1,005.66.",
                "\n\nCould not verify the remaining requested data.",
            ]
            assert "CANARY_BAD_MIXED_SENTENCE" not in str(mixed.events)
            assert "999,999" not in str(mixed.events)
            reloaded_mixed = (await harness.get_conversation("canary-mixed")).json()
            assert _assistant_texts(reloaded_mixed) == [mixed.text()]
            assert "CANARY_BAD_MIXED_SENTENCE" not in str(reloaded_mixed)

            rejected_only = await harness.chat(
                "canary-zero-fact",
                "请核实股息率。",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert rejected_only.status_code == 200
            assert rejected_only.done_at_end is True
            assert rejected_only.text() == "未能核实请求的数据。"
            assert [
                event["data"]["outcome"]
                for event in rejected_only.events
                if event["type"] == "data-turn-outcome"
            ] == ["unable"]
            assert len(script.calls) == 5
            assert not script.errors
            assert "CANARY_ORPHAN_PREFACE_HELD" not in str(rejected_only.events)
            assert "CANARY_BAD_ZERO_FACT" not in str(rejected_only.events)
            rejected_reload = (await harness.get_conversation("canary-zero-fact")).json()
            assert _assistant_texts(rejected_reload) == [rejected_only.text()]
            assert "CANARY_BAD_RETRY" not in str(rejected_reload)

            with_preface = await harness.chat(
                "canary-preface",
                "Summarise Invest.",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert with_preface.status_code == 200
            assert len(with_preface.blocks()) == 2
            assert with_preface.text() == "Here is your Invest overview. Total value is £1,005.66."
            reloaded_preface = (await harness.get_conversation("canary-preface")).json()
            assert [m["role"] for m in reloaded_preface["messages"]] == ["user", "assistant"]
            assert _assistant_texts(reloaded_preface) == [with_preface.text()]

            db = harness.app.state.assistant.store._database
            with db.read() as connection:
                entry_jsons = [
                    row[0]
                    for row in connection.execute(
                        "SELECT entry_json FROM assistant_conversation_entries"
                    ).fetchall()
                ]
                record_jsons = [
                    row[0]
                    for row in connection.execute(
                        "SELECT record_json FROM assistant_conversations"
                    ).fetchall()
                ]
            assert entry_jsons
            assert record_jsons
            raw_rows = "\n".join((*entry_jsons, *record_jsons))
            assert "Your Invest total is £1,005.66." in raw_rows
            for forbidden in (
                "CANARY_BAD_MIXED_SENTENCE",
                "CANARY_ORPHAN_PREFACE_HELD",
                "CANARY_BAD_ZERO_FACT",
                "999,999",
            ):
                assert forbidden not in raw_rows

    asyncio.run(scenario())


def test_tool_call_boundary_closes_text_buffer_before_minting_new_slots(tmp_path: Path) -> None:
    async def scenario() -> None:
        async def _borrow_step1(
            _messages: list[Any], _info: AgentInfo
        ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
            yield "Your cash is [[f1]]."
            yield {
                0: DeltaToolCall(
                    name="read_portfolio",
                    json_args='{"scope":"invest","view":"overview"}',
                    tool_call_id="call_borrow_1",
                )
            }

        async def _borrow_step2(
            messages: list[Any], _info: AgentInfo
        ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
            returns = latest_tool_returns(messages)
            total_slot = _slot_id(returns[0].content, "total_value_gbp", "invest")
            yield f" Your account total is [[{total_slot}]]."

        async def _poison_step1(
            _messages: list[Any], _info: AgentInfo
        ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
            yield "Your cash is £999"
            yield {
                0: DeltaToolCall(
                    name="read_portfolio",
                    json_args='{"scope":"invest","view":"overview"}',
                    tool_call_id="call_poison_1",
                )
            }

        async def _poison_step2(
            messages: list[Any], _info: AgentInfo
        ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
            returns = latest_tool_returns(messages)
            total_slot = _slot_id(returns[0].content, "total_value_gbp", "invest")
            yield f"Your verified balance is [[{total_slot}]]."

        async def _preface_step1(
            _messages: list[Any], _info: AgentInfo
        ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
            yield "Checking your Invest account."
            yield {
                0: DeltaToolCall(
                    name="read_portfolio",
                    json_args='{"scope":"invest","view":"overview"}',
                    tool_call_id="call_preface_1",
                )
            }

        async def _preface_step2(
            messages: list[Any], _info: AgentInfo
        ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
            returns = latest_tool_returns(messages)
            total_slot = _slot_id(returns[0].content, "total_value_gbp", "invest")
            yield f" Your account total is [[{total_slot}]]."

        async def _chain_step1(
            _messages: list[Any], _info: AgentInfo
        ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
            yield {
                0: DeltaToolCall(
                    name="read_portfolio",
                    json_args='{"scope":"invest","view":"overview"}',
                    tool_call_id="call_chain_1",
                )
            }

        async def _chain_step2(
            messages: list[Any], _info: AgentInfo
        ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
            returns = latest_tool_returns(messages)
            total_slot = _slot_id(returns[0].content, "total_value_gbp", "invest")
            yield f"Your Invest total is [[{total_slot}]]. Unclosed tail £888"
            yield {
                0: DeltaToolCall(
                    name="read_portfolio",
                    json_args='{"scope":"invest","view":"holdings"}',
                    tool_call_id="call_chain_2",
                )
            }

        async def _chain_step3(
            messages: list[Any], _info: AgentInfo
        ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
            returns = latest_tool_returns(messages)
            ticker_slot = _slot_id(returns[0].content, "ticker", "invest")
            yield f" Your holding is [[{ticker_slot}]]."

        script = ScriptedModel(
            [
                DynamicStep(_borrow_step1),
                DynamicStep(_borrow_step2),
                DynamicStep(_poison_step1),
                DynamicStep(_poison_step2),
                DynamicStep(_preface_step1),
                DynamicStep(_preface_step2),
                DynamicStep(_chain_step1),
                DynamicStep(_chain_step2),
                DynamicStep(_chain_step3),
            ]
        )
        ctx = {"page": "overview", "scope": "invest", "timezone": "Europe/London"}
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            borrowed = await harness.chat("boundary-borrow", "Check cash and total.", context=ctx)
            assert borrowed.status_code == 200
            assert borrowed.done_at_end is True
            assert [block["data"]["text"] for block in borrowed.blocks()] == [
                " Your account total is £1,005.66.",
                "\n\nCould not verify the remaining requested data.",
            ]
            assert "Your cash is" not in str(borrowed.events)
            reloaded_borrowed = (await harness.get_conversation("boundary-borrow")).json()
            assert _assistant_texts(reloaded_borrowed) == [borrowed.text()]
            assert "Your cash is" not in str(reloaded_borrowed)

            poisoned = await harness.chat("boundary-poison", "Check verified balance.", context=ctx)
            assert poisoned.status_code == 200
            assert poisoned.done_at_end is True
            assert poisoned.text() == "Your verified balance is £1,005.66."
            assert "£999" not in str(poisoned.events)
            reloaded_poisoned = await harness.get_conversation("boundary-poison")
            assert reloaded_poisoned.status_code == 200
            assert _assistant_texts(reloaded_poisoned.json()) == [
                "Your verified balance is £1,005.66."
            ]

            prefaced = await harness.chat("boundary-preface", "Check Invest total.", context=ctx)
            assert prefaced.status_code == 200
            assert prefaced.done_at_end is True
            assert len(prefaced.blocks()) == 2
            assert (
                prefaced.text() == "Checking your Invest account. Your account total is £1,005.66."
            )
            reloaded_prefaced = (await harness.get_conversation("boundary-preface")).json()
            assert _assistant_texts(reloaded_prefaced) == [prefaced.text()]

            chained = await harness.chat("boundary-chain", "Check total and holdings.", context=ctx)
            assert chained.status_code == 200
            assert chained.done_at_end is True
            assert [b["data"]["text"] for b in chained.blocks()] == [
                "Your Invest total is £1,005.66.",
                " Your holding is TEST.",
            ]
            assert "£888" not in str(chained.events)
            reloaded_chained = (await harness.get_conversation("boundary-chain")).json()
            assert _assistant_texts(reloaded_chained) == [chained.text()]

            db = harness.app.state.assistant.store._database
            with db.read() as connection:
                raw_rows = "\n".join(
                    row[0]
                    for row in connection.execute(
                        "SELECT entry_json FROM assistant_conversation_entries"
                    ).fetchall()
                )
            assert "Your account total is £1,005.66." in raw_rows
            assert "Your cash is" not in raw_rows
            assert "£999" not in raw_rows
            assert "£888" not in raw_rows

    asyncio.run(scenario())


def test_bad_sentence_before_first_fact_preserves_valid_preface(tmp_path: Path) -> None:
    async def scenario() -> None:
        script = tool_then_answer(
            "read_portfolio",
            {"view": "overview", "scope": "invest"},
            lambda returns: (
                "Here is your account summary. ",
                "CANARY_MID_BAD_SENTENCE £999. ",
                f"Total is [[{_slot_id(returns[0].content, 'total_value_gbp', 'invest')}]].",
            ),
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "preface-after-bad",
                "Summarise my Invest account.",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert turn.status_code == 200
            assert turn.done_at_end is True
            assert [b["data"]["text"] for b in turn.blocks()] == [
                "Here is your account summary.",
                " Total is £1,005.66.",
                "\n\nCould not verify the remaining requested data.",
            ]
            assert "CANARY_MID_BAD_SENTENCE" not in str(turn.events)
            assert "£999" not in str(turn.events)
            reloaded = (await harness.get_conversation("preface-after-bad")).json()
            assert _assistant_texts(reloaded) == [turn.text()]
            assert "CANARY_MID_BAD_SENTENCE" not in str(reloaded)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("finish_reason", "expected_sdk_reason"),
    [("length", "length"), ("content_filter", "content-filter")],
)
def test_truncated_finish_reason_drops_tail_and_preface_but_keeps_committed_blocks(
    tmp_path: Path, finish_reason: str, expected_sdk_reason: str
) -> None:
    def _answer_after_tool(request: CapturedStubRequest) -> StubTextStream:
        tool_msg = next(
            msg for msg in reversed(request.json_body["messages"]) if msg.get("role") == "tool"
        )
        payload = json.loads(tool_msg["content"])
        total_slot = _slot_id(payload, "total_value_gbp", "invest")
        return StubTextStream(
            chunks=(
                f"Your Invest total is [[{total_slot}]]. ",
                "Your cash is still",
            ),
            finish_reason=finish_reason,
        )

    async def scenario() -> None:
        stub = LocalOpenAIStub(
            [
                StubTextStream(chunks=("Your cash is still",), finish_reason=finish_reason),
                StubTextStream(
                    chunks=("Here is your summary. ", "Your cash is still"),
                    finish_reason=finish_reason,
                ),
                StubToolCallsStream(
                    calls=(
                        StubToolCall(
                            "read_portfolio",
                            {"scope": "invest", "view": "overview"},
                            tool_call_id=f"call_trunc_{finish_reason}",
                        ),
                    )
                ),
                StubDynamicResponse(_answer_after_tool),
            ]
        )
        ctx = {"page": "overview", "scope": "invest", "timezone": "Europe/London"}
        async with stub, MaxAIHarness(tmp_path, local_stub=stub) as harness:
            tail_only = await harness.chat(
                f"trunc-tail-{finish_reason}", "Check cash.", context=ctx
            )
            assert tail_only.status_code == 200
            assert tail_only.done_at_end is True
            assert tail_only.blocks() == []
            assert "Your cash is still" not in str(tail_only.events)
            assert not any(ev.get("type") == "data-conversation-saved" for ev in tail_only.events)
            assert any(
                ev.get("type") == "finish" and ev.get("finishReason") == expected_sdk_reason
                for ev in tail_only.events
            )
            assert (
                await harness.get_conversation(f"trunc-tail-{finish_reason}")
            ).status_code == 404

            preface_only = await harness.chat(
                f"trunc-preface-{finish_reason}", "Summarise.", context=ctx
            )
            assert preface_only.status_code == 200
            assert preface_only.done_at_end is True
            assert preface_only.blocks() == []
            assert "Here is your summary" not in str(preface_only.events)
            assert "Your cash is still" not in str(preface_only.events)
            assert not any(
                ev.get("type") == "data-conversation-saved" for ev in preface_only.events
            )
            assert (
                await harness.get_conversation(f"trunc-preface-{finish_reason}")
            ).status_code == 404

            partial = await harness.chat(
                f"trunc-partial-{finish_reason}", "Check total and cash.", context=ctx
            )
            assert partial.status_code == 200
            assert partial.done_at_end is True
            assert [b["data"]["text"] for b in partial.blocks()] == [
                "Your Invest total is £1,005.66."
            ]
            assert "Your cash is still" not in str(partial.events)
            assert not any(ev.get("type") == "data-conversation-saved" for ev in partial.events)
            assert any(
                ev.get("type") == "finish" and ev.get("finishReason") == expected_sdk_reason
                for ev in partial.events
            )
            reloaded = await harness.get_conversation(f"trunc-partial-{finish_reason}")
            assert reloaded.status_code == 200
            assert _assistant_texts(reloaded.json()) == ["Your Invest total is £1,005.66."]
            assert "Your cash is still" not in str(reloaded.json())

    asyncio.run(scenario())


def test_followup_outbound_history_strips_prior_fact_slots_and_merges_v2_blocks(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        script = ScriptedModel(
            [
                *tool_then_answer_steps(
                    "read_portfolio",
                    {"scope": "invest", "view": "overview"},
                    lambda returns: (
                        f"Invest total is [[{_slot_id(returns[0].content, 'total_value_gbp', 'invest')}]]. ",
                        f"Cash is [[{_slot_id(returns[0].content, 'cash_gbp', 'invest')}]].",
                    ),
                    tool_call_id="call_slot_turn1",
                ),
                *tool_then_answer_steps(
                    "read_portfolio",
                    {"scope": "invest", "view": "overview"},
                    lambda returns: (
                        f"Confirmed Invest total [[{_slot_id(returns[0].content, 'total_value_gbp', 'invest')}]].",
                    ),
                    tool_call_id="call_slot_turn2",
                ),
            ]
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn1 = await harness.chat(
                "slot-strip-it",
                "Check Invest total and cash.",
                message_id="u1",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert turn1.status_code == 200
            assert len(turn1.blocks()) == 2
            assert turn1.tool_outputs()[0]["output"]["fact_slots"]

            turn2 = await harness.chat(
                "slot-strip-it",
                "Check Invest total again.",
                message_id="u2",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert turn2.status_code == 200
            assert turn2.text() == "Confirmed Invest total £1,005.66."

            final_outbound = script.calls[-1].messages
            tool_returns = {
                part.tool_call_id: part.content
                for msg in final_outbound
                if isinstance(msg, ModelRequest)
                for part in msg.parts
                if isinstance(part, ToolReturnPart)
            }
            assert "fact_slots" not in tool_returns["call_slot_turn1"]
            assert "scope=invest" in tool_returns["call_slot_turn1"]
            assert "total_value_gbp" not in tool_returns["call_slot_turn1"]
            assert tool_returns["call_slot_turn2"]["fact_slots"]

            outbound_text_responses = [
                "".join(p.content for p in msg.parts if isinstance(p, TextPart))
                for msg in final_outbound
                if isinstance(msg, ModelResponse)
                and any(isinstance(p, TextPart) for p in msg.parts)
            ]
            assert outbound_text_responses == ["Invest total is £1,005.66. Cash is £100.00."]

            reloaded = (await harness.get_conversation("slot-strip-it")).json()
            reloaded_parts = [p for msg in reloaded["messages"] for p in msg["parts"]]
            persisted_turn1_tool = next(
                p for p in reloaded_parts if p.get("toolCallId") == "call_slot_turn1"
            )
            assert persisted_turn1_tool["output"]["fact_slots"]
            assert persisted_turn1_tool["output"]["data"]["total_value_gbp"] > 0

    asyncio.run(scenario())


def test_zero_fact_retry_reuses_slots_and_keeps_draft_out_of_followup(tmp_path: Path) -> None:
    async def scenario() -> None:
        slot: list[str] = []

        def draft(returns: list[ToolReturnPart]) -> tuple[str, ...]:
            slot.append(_slot_id(returns[0].content, "total_value_gbp", "invest"))
            return ("CANARY_RETRY_PREFACE. ", "CANARY_RETRY_DRAFT [[f999]]. 31%.")

        async def draft_and_tool(_messages: list[Any], _info: AgentInfo):
            yield "CANARY_RETRY_TOOL_DRAFT 50%. "
            yield {
                0: DeltaToolCall(
                    name="read_portfolio", json_args='{"scope":"invest","view":"overview"}'
                )
            }

        async def repair(messages: list[Any], _info: AgentInfo) -> AsyncIterator[str]:
            assert "CANARY_RETRY" not in str(messages)
            feedback = [
                part.content
                for message in messages
                if isinstance(message, ModelRequest)
                for part in message.parts
                if isinstance(part, UserPromptPart)
                and "Rewrite the answer using verified facts" in str(part.content)
            ]
            assert len(feedback) == 1
            assert "Unknown fact slot f999." in feedback[0]
            assert "Use fact slots for figures and percentages." in feedback[0]
            assert any(
                part.content.get("fact_slots")
                for message in messages
                if isinstance(message, ModelRequest)
                for part in message.parts
                if isinstance(part, ToolReturnPart)
            )
            yield f"Verified total [[{slot[0]}]]."

        async def draft_reply(messages: list[Any], _info: AgentInfo) -> AsyncIterator[str]:
            for chunk in draft(latest_tool_returns(messages)):
                yield chunk

        script = ScriptedModel(
            [
                DynamicStep(draft_and_tool),
                DynamicStep(draft_reply),
                DynamicStep(repair),
                TextStep(chunks=("Done.",)),
            ]
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            repaired = await harness.chat(
                "grounding-retry", "Check total.", context={"scope": "invest"}
            )
            assert repaired.errors() == [], script.errors
            assert repaired.text() == "Verified total £1,005.66."
            assert len(repaired.tool_outputs()) == 1
            assert [
                event["data"]["outcome"]
                for event in repaired.events
                if event["type"] == "data-turn-outcome"
            ] == ["answered"]
            assert "CANARY_RETRY" not in str(repaired.events)
            loaded = (await harness.get_conversation("grounding-retry")).json()
            assert _assistant_texts(loaded) == [repaired.text()]
            assert "CANARY_RETRY" not in str(loaded)

            followup = await harness.chat("grounding-retry", "Thanks.", message_id="u2")
            assert followup.errors() == []
            assert followup.text() == "Done."
            assert len(script.calls) == 4
            assert not script.errors
            history = str([part for message in script.calls[-1].messages for part in message.parts])
            assert "Verified total £1,005.66." in history
            for excluded in (
                "CANARY_RETRY",
                "Rewrite the answer using verified facts",
                "fact_slots",
            ):
                assert excluded not in history

    asyncio.run(scenario())


@pytest.mark.parametrize("recover", [False, True])
def test_tool_gap_clears_after_the_same_read_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recover: bool
) -> None:
    from trading_max_api.agent import tools as agent_tools

    read_overview = agent_tools.read_portfolio_overview
    reads = 0

    def read_with_initial_gap(deps, args):
        nonlocal reads
        reads += 1
        if reads == 1:
            code = "tool_timed_out" if recover else "tool_invalid_arguments"
            action = "retry_once" if recover else "correct_arguments"
            raise ModelRetry(
                json.dumps({"error_code": code, "retryable": True, "next_action": action})
            )
        return read_overview(deps, args)

    monkeypatch.setattr(agent_tools, "read_portfolio_overview", read_with_initial_gap)

    async def scenario() -> None:
        script = ScriptedModel(
            [ToolCallsStep((ToolCallSpec("read_portfolio", {"view": "overview"}),))]
        )
        if recover:
            script.enqueue(
                *tool_then_answer_steps(
                    "read_portfolio",
                    {"view": "overview"},
                    lambda results: (
                        f"Total [[{_slot_id(results[0].content, 'total_value_gbp', 'invest')}]].",
                    ),
                )
            )
        else:
            script.enqueue(TextStep(chunks=("I'll check the account.",)))

        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "tool-gap",
                "What is my Invest total?",
                context={"page": "overview", "scope": "invest"},
            )
            assert not turn.errors()
            assert turn.text() == (
                "Total £1,005.66." if recover else "Could not verify account overview."
            )
            assert [
                event["data"]["outcome"]
                for event in turn.events
                if event["type"] == "data-turn-outcome"
            ] == ["answered" if recover else "unable"]
            assert reads == (2 if recover else 1)

    asyncio.run(scenario())


@pytest.mark.parametrize("retry_args", [{}, {"limit": 10}])
def test_holdings_timeout_recovery_uses_validated_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retry_args: dict[str, int]
) -> None:
    from trading_max_api.agent import tools as agent_tools

    position_rows = agent_tools._position_rows
    reads = []

    def timeout_before_read(read, scope):
        reads.append(read.args)
        if len(reads) == 1:
            raise ModelRetry(
                '{"error_code":"tool_timed_out","retryable":true,"next_action":"retry_once"}'
            )
        return position_rows(read, scope)

    monkeypatch.setattr(agent_tools, "_position_rows", timeout_before_read)

    async def scenario() -> None:
        script = ScriptedModel(
            [
                ToolCallsStep((ToolCallSpec("read_portfolio", {"view": "holdings"}),)),
                *tool_then_answer_steps(
                    "read_portfolio",
                    {"view": "holdings", **retry_args},
                    lambda _: ("Holdings are available.",),
                ),
            ]
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "holdings-timeout",
                "List my holdings.",
                context={"page": "holdings", "scope": "invest"},
            )
            expected = agent_tools.HoldingsArgs(scope="invest")
            assert reads == [expected, expected]
            assert not turn.errors()
            assert [
                event["data"]["outcome"]
                for event in turn.events
                if event["type"] == "data-turn-outcome"
            ] == ["answered"]
            assert turn.text() == "Holdings are available."

    asyncio.run(scenario())


def test_tool_success_does_not_clear_a_different_exposure_dimension(tmp_path: Path) -> None:
    from trading_max_api.agent.tools import LOOKTHROUGH

    from tools.assistant_eval_fixture import build_eval_workspace_with_overrides

    async def scenario() -> None:
        workspace = build_eval_workspace_with_overrides(
            tmp_path,
            extra_artifacts_overrides={
                LOOKTHROUGH: {
                    "available": True,
                    "lookthroughCoveragePct": 1,
                    "industryAllocation": [
                        {"industry": "Technology", "valueGbp": 1220, "allocationPct": 1}
                    ],
                }
            },
        )
        script = ScriptedModel(
            [
                ToolCallsStep((ToolCallSpec("read_exposure", {"dimension": "country"}),)),
                *tool_then_answer_steps(
                    "read_exposure",
                    {"dimension": "sector"},
                    lambda _: ("Technology appears in the sector exposure.",),
                ),
            ]
        )
        async with MaxAIHarness(tmp_path, scripted_model=script, workspace=workspace) as harness:
            turn = await harness.chat(
                "exposure-dimensions",
                "Summarize my country and sector exposure.",
                context={"page": "holdings", "scope": "broker_total"},
            )
            assert not turn.errors()
            assert [event["output"]["status"] for event in turn.tool_outputs()] == [
                "unavailable",
                "ok",
            ]
            assert [block["data"]["text"].strip() for block in turn.blocks()] == [
                "Technology appears in the sector exposure.",
                "Could not verify the remaining requested data.",
            ]
            assert [
                event["data"]["outcome"]
                for event in turn.events
                if event["type"] == "data-turn-outcome"
            ] == ["partial"]

    asyncio.run(scenario())


def test_failed_turn_is_visible_on_reload_but_omitted_from_followup(tmp_path: Path) -> None:
    async def scenario() -> None:
        failed_prompt = "CANARY_UNANSWERED_USER_PROMPT"
        script = ScriptedModel(
            [
                TextStep(chunks=("First answer.",)),
                ErrorStep(ModelHTTPError(status_code=503, model_name="synthetic-local")),
                TextStep(chunks=("Next answer.",)),
            ]
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            await harness.chat("failed-turn", "First question.", message_id="u1")
            failed = await harness.chat("failed-turn", failed_prompt, message_id="u2")
            loaded = (await harness.get_conversation("failed-turn")).json()
            assert failed_prompt in str(loaded)
            assert [event for event in failed.events if event["type"] == "data-turn-outcome"] == [
                part
                for msg in loaded["messages"]
                for part in msg["parts"]
                if part["type"] == "data-turn-outcome" and part["data"]["outcome"] == "failed"
            ]
            await harness.chat("failed-turn", "Next question.", message_id="u3")
            history = str(script.calls[2].messages)
            assert failed_prompt not in history
            assert "First answer." in history

    asyncio.run(scenario())
