"""Current-baseline invariants that must hold today across streaming, storage, and isolation."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from .harness import MaxAIHarness
from .scripted_model import (
    Gate,
    ScriptedModel,
    TextStep,
    ToolCallSpec,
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
            assert any(e.get("type") == "data-conversation-saved" for e in first.events)
            first_output = first.tool_outputs()[0]["output"]

            second = await harness.chat(
                "persist-1",
                "Thanks, confirm that.",
                message_id="u2",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert second.status_code == 200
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
            outputs = turn.tool_outputs()
            assert len(outputs) == 1
            assert outputs[0]["toolCallId"] == "call_allowed_invest"
            assert outputs[0]["output"]["scope"] == "invest"
            serialized_outputs = str(outputs)
            assert "FICT" not in serialized_outputs
            assert "420" not in serialized_outputs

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
            items = turn2.tool_outputs()[0]["output"]["data"]["items"]
            assert [row["ticker"] for row in items] == ["TEST"]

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
