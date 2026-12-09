"""Current-baseline invariants that must hold today across streaming, storage, and isolation."""

from __future__ import annotations

import asyncio
import gc
from pathlib import Path
from typing import Any

import pytest
from trading_max.llm import ModelConnection
from trading_max.llm import build_model as real_build_model
from trading_max_api import app as app_module

from .gaps import KnownProductionDefect
from .harness import MaxAIHarness
from .openai_stub import LocalOpenAIStub, StubTextStream
from .scripted_model import (
    Gate,
    ScriptedModel,
    TextStep,
    ToolCallSpec,
    latest_retry_prompts,
    retry_after_tool_error,
    text_reply,
    tool_then_answer,
    tool_then_answer_steps,
)


def test_gate_proves_first_segment_arrives_before_second_is_generated(tmp_path: Path) -> None:
    async def scenario() -> None:
        gate = Gate()
        script = text_reply("First live chunk. ", "Second gated chunk.", gate=gate)
        async with (
            MaxAIHarness(tmp_path, scripted_model=script) as harness,
            harness.open_chat_stream("gate-live-1", "Stream two parts.") as stream,
        ):
            assert stream.response is not None
            assert stream.response.status_code == 200
            first_delta = await stream.next_matching(
                lambda event: event.get("type") == "text-delta"
            )
            assert first_delta["delta"] == "First live chunk. "
            await gate.wait_until_reached()
            assert gate.continued is False
            assert "Second gated chunk." not in stream.text()

            gate.open()
            await stream.drain()
            assert gate.continued is True
            assert stream.saw_done is True
            assert stream.done_at_end is True
            assert stream.text() == "First live chunk. Second gated chunk."

    asyncio.run(scenario())


def test_stop_mid_stream_blocks_late_content_and_releases_conversation(tmp_path: Path) -> None:
    async def scenario() -> None:
        gate = Gate()
        script = ScriptedModel(
            [
                TextStep(chunks=("Visible before stop. ", "LATE_FORBIDDEN_TAIL"), gate=gate),
                TextStep(chunks=("Fresh turn after stop.",)),
            ]
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            async with harness.open_chat_stream("stop-chat-1", "Start answering.") as stream:
                assert stream.response is not None
                assert stream.response.status_code == 200
                first_delta = await stream.next_matching(
                    lambda event: event.get("type") == "text-delta"
                )
                assert first_delta["delta"] == "Visible before stop. "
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
            assert listed.json() == []
            missing = await harness.get_conversation("stop-chat-1")
            assert missing.status_code == 404

            follow_up = await harness.chat("stop-chat-1", "Try again.", message_id="u2")
            assert follow_up.status_code == 200
            assert follow_up.text() == "Fresh turn after stop."
            stored = (await harness.get_conversation("stop-chat-1")).json()
            assert "LATE_FORBIDDEN_TAIL" not in str(stored)

    asyncio.run(scenario())


def _model_http_client(model: Any) -> Any:
    provider = getattr(model, "provider", None)
    client = getattr(provider, "_own_http_client", None)
    if client is not None:
        return client
    sdk_client = getattr(model, "client", None)
    return getattr(sdk_client, "_client", None)


@pytest.mark.xfail(
    strict=True,
    raises=KnownProductionDefect,
    reason=(
        "MX-25: client disconnect while StreamingResponse is suspended in downstream ASGI send "
        "exits async-for without closing _closing, retaining the conversation slot and model "
        "client until cyclic GC or the 330s abandoned-run expiry"
    ),
)
def test_stop_during_downstream_asgi_send_releases_slot_and_model_mx25(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built_models: list[Any] = []

    def capture_build_model(connection: ModelConnection, **kwargs: Any) -> Any:
        model = real_build_model(connection, **kwargs)
        built_models.append(model)
        return model

    monkeypatch.setattr(app_module, "build_model", capture_build_model)

    async def scenario() -> None:
        send_gate = Gate()
        delta_count = 0
        stub = LocalOpenAIStub(
            [
                StubTextStream(
                    chunks=(
                        "Chunk 1 visible. ",
                        "Chunk 2 held in downstream send. ",
                        "Chunk 3 queued. ",
                        "Chunk 4 queued. ",
                        "Chunk 5 queued.",
                    )
                ),
                StubTextStream(chunks=("Immediate retry succeeded after downstream disconnect.",)),
            ]
        )

        def send_gate_wrapper(app: Any) -> Any:
            async def asgi(scope: Any, receive: Any, send: Any) -> None:
                async def gated_send(message: Any) -> None:
                    nonlocal delta_count
                    if scope["type"] == "http" and message["type"] == "http.response.body":
                        body = message.get("body", b"")
                        if b'"text-delta"' in body:
                            delta_count += 1
                            if delta_count == 2:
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
                async with harness.open_chat_stream("mx25-disconnect", "Stream chunks.") as stream:
                    assert stream.response is not None
                    assert stream.response.status_code == 200
                    first_delta = await stream.next_matching(
                        lambda event: event.get("type") == "text-delta"
                    )
                    assert first_delta["delta"] == "Chunk 1 visible. "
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
                follow_up = await harness.chat(
                    "mx25-disconnect",
                    "Retry immediately.",
                    message_id="u2",
                )
                assert follow_up.status_code in {200, 409}, (
                    f"Unexpected retry status {follow_up.status_code}: {follow_up.body!r}"
                )
                if follow_up.status_code == 409:
                    assert follow_up.json() == {"detail": {"code": "assistant_busy"}}

                if leaked_slot or not model_client_closed or follow_up.status_code == 409:
                    raise KnownProductionDefect(
                        "MX-25: downstream ASGI send disconnect did not release resources on "
                        f"request completion (leaked_slot={leaked_slot}, "
                        f"model_client_closed={model_client_closed}, "
                        f"retry_status={follow_up.status_code})"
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
            return (
                f"Invest total is £{payload['data']['total_value_gbp']:,.2f} "
                f"[{payload['evidence_id']}].",
            )

        script = tool_then_answer(
            "portfolio_overview",
            {"scope": "invest"},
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
            assert roles[0] == "user"
            assert roles.count("user") == 2
            assert roles[-1] == "assistant"

            all_parts = [part for msg in reopened_body["messages"] for part in msg.get("parts", [])]
            tool_parts = [part for part in all_parts if part.get("toolCallId") == "call_persist_1"]
            assert len(tool_parts) == 1
            assert tool_parts[0]["output"] == first_output

            user_texts = [
                "".join(part.get("text", "") for part in msg["parts"] if part.get("type") == "text")
                for msg in reopened_body["messages"]
                if msg["role"] == "user"
            ]
            assert user_texts == ["Check my Invest overview.", "Thanks, confirm that."]

            assistant_texts = [
                text
                for msg in reopened_body["messages"]
                if msg["role"] == "assistant"
                if (
                    text := "".join(
                        part.get("text", "") for part in msg["parts"] if part.get("type") == "text"
                    )
                )
            ]
            assert assistant_texts == [first.text(), second.text()]

    asyncio.run(scenario())


def test_cross_account_isolation_blocks_unauthorized_isa_and_broker_total(tmp_path: Path) -> None:
    async def scenario() -> None:
        invest_only_script = retry_after_tool_error(
            bad_call=ToolCallSpec(
                "portfolio_overview",
                {"scope": "isa"},
                tool_call_id="call_forbidden_isa",
            ),
            fixed_call=ToolCallSpec(
                "portfolio_overview",
                {"scope": "invest"},
                tool_call_id="call_allowed_invest",
            ),
            answer=lambda returns: (
                f"Invest only: £{returns[0].content['data']['total_value_gbp']:,.2f} "
                f"[{returns[0].content['evidence_id']}].",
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
                "list_holdings",
                {"scope": "broker_total"},
                tool_call_id="call_forbidden_combined",
            ),
            fixed_call=ToolCallSpec(
                "list_holdings",
                {"scope": "invest"},
                tool_call_id="call_allowed_holdings",
            ),
            answer=lambda returns: (
                f"Invest holding {returns[0].content['data']['items'][0]['ticker']} "
                f"[{returns[0].content['evidence_id']}].",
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
                "portfolio_overview",
                {"scope": "invest"},
                lambda returns: (
                    f"Snap1 £{returns[0].content['data']['total_value_gbp']:,.2f} "
                    f"[{returns[0].content['evidence_id']}].",
                ),
                tool_call_id="call_snap_1",
            ),
            *tool_then_answer_steps(
                "portfolio_overview",
                {"scope": "invest"},
                lambda returns: (
                    f"Snap2 £{returns[0].content['data']['total_value_gbp']:,.2f} "
                    f"[{returns[0].content['evidence_id']}].",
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
        chunks = (
            "截至 2026 年 2 月 3 日，",
            "投资账户（Invest）总资产为 £1,005.66，",
            "折合参考符号 ¥ 与 € 无乱码，",
            "包含四字节表情 📈📊 与英文混合句子 OK。",
        )
        expected = "".join(chunks)
        script = text_reply(*chunks)
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "utf8-bilingual-1",
                prompt,
                context={"page": "overview", "timezone": "Asia/Shanghai"},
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
            assistant_text = reloaded["messages"][1]["parts"][0]["text"]
            assert user_text == prompt
            assert assistant_text == expected

    asyncio.run(scenario())
