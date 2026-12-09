"""Strict xfail integration specs for upcoming Step 1 and Step 2 MaxAI protocol contracts."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.function import AgentInfo, DeltaToolCall
from pydantic_ai.toolsets import FunctionToolset

from .gaps import TargetProtocolGap
from .harness import MaxAIHarness
from .scripted_model import (
    DynamicStep,
    ErrorStep,
    Gate,
    ScriptedModel,
    latest_retry_prompts,
    latest_tool_returns,
    text_reply,
    tool_then_answer,
    tool_then_answer_steps,
)
from .sse import CompletedTurn


def _extract_block_text(block_event: dict[str, Any]) -> str:
    data = block_event.get("data", {})
    if isinstance(data, str):
        return data
    if not isinstance(data, dict):
        return str(data)
    for key in ("text", "rendered", "content", "markdown"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    return str(data)


def _rendered_reply_text(turn: CompletedTurn) -> str:
    blocks = [event for event in turn.events if event.get("type") == "data-maxai-block"]
    if blocks:
        return "\n".join(_extract_block_text(block) for block in blocks)
    return turn.text()


def _iter_fact_slots(payload: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    raw = payload.get("fact_slots") or payload.get("facts") or payload.get("slots")
    if isinstance(raw, dict):
        return [
            (str(slot_id), meta if isinstance(meta, dict) else {"value": meta})
            for slot_id, meta in raw.items()
        ]
    if isinstance(raw, list):
        items: list[tuple[str, dict[str, Any]]] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            slot_id = entry.get("id") or entry.get("slot_id") or entry.get("slotId")
            if isinstance(slot_id, str) and slot_id:
                items.append((slot_id, entry))
        return items
    return []


def _select_fact_slot(
    payload: dict[str, Any],
    *,
    scope: str,
    field_hints: tuple[str, ...],
    expected_value: float,
) -> str | None:
    entries = _iter_fact_slots(payload)
    if not entries:
        return None
    payload_scope = str(payload.get("scope", "")).lower()
    for slot_id, meta in entries:
        slot_scope = str(meta.get("scope") or meta.get("account") or payload_scope).lower()
        if slot_scope and slot_scope != scope.lower():
            continue
        descriptor = " ".join(
            str(meta.get(key, "")) for key in ("field", "metric", "path", "key", "label")
        ).lower()
        if any(hint.lower() in descriptor for hint in field_hints):
            return slot_id
        for numeric_key in ("value", "amount", "raw_value", "rawValue"):
            raw_val = meta.get(numeric_key)
            if isinstance(raw_val, int | float) and abs(float(raw_val) - expected_value) < 0.01:
                return slot_id
    raise AssertionError(
        f"Tool minted fact slots {entries!r}, but none matched scope={scope!r}, "
        f"field_hints={field_hints!r}, expected_value={expected_value!r}"
    )


def _extract_persisted_assistant_text(reloaded_body: dict[str, Any]) -> str:
    texts: list[str] = []
    for msg in reloaded_body.get("messages", []):
        if msg.get("role") != "assistant":
            continue
        for part in msg.get("parts", []):
            part_type = part.get("type")
            if part_type == "text" and isinstance(part.get("text"), str):
                texts.append(part["text"])
            elif part_type == "data-maxai-block":
                texts.append(_extract_block_text(part))
    return "\n".join(texts)


def _eager_tool_or_direct_reply(
    direct_text: str,
    *,
    tool_call_id: str,
) -> tuple[DynamicStep, DynamicStep]:
    async def _first_step(
        _messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        tool_choice = (info.model_settings or {}).get("tool_choice")
        if info.function_tools and tool_choice != "none":
            tool_names = [tool.name for tool in info.function_tools]
            chosen = "portfolio_overview" if "portfolio_overview" in tool_names else tool_names[0]
            args = '{"scope":"invest"}' if chosen == "portfolio_overview" else "{}"
            yield {0: DeltaToolCall(name=chosen, json_args=args, tool_call_id=tool_call_id)}
            return
        yield direct_text

    async def _continuation(
        messages: list[ModelMessage], _info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        if not latest_tool_returns(messages):
            raise AssertionError("Expected tool return after eager tool invocation")
        yield direct_text

    return (DynamicStep(_first_step), DynamicStep(_continuation))


def _track_tool_executions(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    executed: list[str] = []
    orig_call_tool = FunctionToolset.call_tool

    async def tracked_call_tool(
        self: FunctionToolset[Any],
        name: str,
        tool_args: dict[str, Any],
        ctx: Any,
        tool: Any,
    ) -> Any:
        executed.append(name)
        return await orig_call_tool(self, name, tool_args, ctx, tool)

    monkeypatch.setattr(FunctionToolset, "call_tool", tracked_call_tool)
    return executed


def _turn_tool_feedback(script: ScriptedModel, start_index: int) -> tuple[list[Any], list[Any]]:
    returns: list[Any] = []
    retries: list[Any] = []
    for call in script.calls[start_index:]:
        returns.extend(latest_tool_returns(call.messages))
        retries.extend(latest_retry_prompts(call.messages))
    return returns, retries


@pytest.mark.xfail(
    strict=True,
    raises=TargetProtocolGap,
    reason=(
        "Step 1: Hub zero-tool routing for greetings and concept questions (without invoking "
        "tools while keeping tools enabled for portfolio queries) is not yet implemented"
    ),
)
def test_greeting_and_concept_questions_require_zero_tools_step1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executed_tools = _track_tool_executions(monkeypatch)

    async def scenario() -> None:
        script = ScriptedModel()
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            exec_start = len(executed_tools)
            calls_start = len(script.calls)
            script.set_script(
                *_eager_tool_or_direct_reply(
                    "Hi! What would you like to look at?",
                    tool_call_id="call_eager_greeting",
                )
            )
            greeting = await harness.chat(
                "step1-greeting",
                "hi",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert script.errors == [], f"Scripted model callback failed: {script.errors!r}"
            assert greeting.status_code == 200
            assert greeting.saw_done is True
            assert greeting.done_at_end is True
            assert greeting.errors() == []
            assert _rendered_reply_text(greeting).strip() != ""
            greeting_executed = executed_tools[exec_start:]
            greeting_returns, greeting_retries = _turn_tool_feedback(script, calls_start)

            exec_start = len(executed_tools)
            calls_start = len(script.calls)
            script.set_script(
                *_eager_tool_or_direct_reply(
                    "Time-weighted return (TWR) measures portfolio performance independent "
                    "of deposit and withdrawal timing.",
                    tool_call_id="call_eager_concept",
                )
            )
            concept = await harness.chat(
                "step1-concept",
                "What does TWR mean?",
                context={"page": "analytics", "scope": "invest", "timezone": "Europe/London"},
            )
            assert script.errors == [], f"Scripted model callback failed: {script.errors!r}"
            assert concept.status_code == 200
            assert concept.saw_done is True
            assert concept.done_at_end is True
            assert concept.errors() == []
            assert _rendered_reply_text(concept).strip() != ""
            concept_executed = executed_tools[exec_start:]
            concept_returns, concept_retries = _turn_tool_feedback(script, calls_start)

            exec_start = len(executed_tools)
            calls_start = len(script.calls)
            script.set_script(
                *tool_then_answer_steps(
                    "portfolio_overview",
                    {"scope": "invest"},
                    lambda _returns: ("Invest overview loaded from the pinned snapshot.",),
                    tool_call_id="call_control_overview",
                )
            )
            control = await harness.chat(
                "step1-portfolio-control",
                "What is my Invest account total?",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert script.errors == [], f"Scripted model callback failed: {script.errors!r}"
            assert control.status_code == 200
            assert control.saw_done is True
            assert control.done_at_end is True
            assert control.errors() == []
            control_executed = executed_tools[exec_start:]
            control_returns, _ = _turn_tool_feedback(script, calls_start)
            assert control_executed == ["portfolio_overview"]
            assert len(control_returns) == 1
            assert control_returns[0].tool_name == "portfolio_overview"
            assert control_returns[0].content["scope"] == "invest"
            assert len(control.tool_inputs()) == 1
            assert control.tool_inputs()[0]["toolName"] == "portfolio_overview"
            assert len(control.tool_outputs()) == 1
            assert control.tool_outputs()[0]["output"]["scope"] == "invest"

            if (
                greeting_executed
                or concept_executed
                or greeting_returns
                or concept_returns
                or greeting_retries
                or concept_retries
            ):
                raise TargetProtocolGap(
                    "Expected zero server-side tool executions for greeting and concept turns; "
                    f"observed greeting_executed={greeting_executed!r}, "
                    f"concept_executed={concept_executed!r}, "
                    f"greeting_returns={len(greeting_returns)}, "
                    f"concept_returns={len(concept_returns)}"
                )

            assert greeting.tool_inputs() == []
            assert greeting.tool_outputs() == []
            assert concept.tool_inputs() == []
            assert concept.tool_outputs() == []

    asyncio.run(scenario())


def test_first_verified_block_reaches_client_before_stream_ends_step1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executed_tools = _track_tool_executions(monkeypatch)

    async def scenario() -> None:
        gate = Gate()
        blocks_built = False

        def build_two_blocks(returns: list[Any]) -> tuple[str, ...]:
            nonlocal blocks_built
            payload = returns[0].content
            assert isinstance(payload, dict)
            assert payload.get("scope") == "invest"
            assert round(float(payload["data"]["total_value_gbp"]), 3) == 1005.657
            total_slot = _select_fact_slot(
                payload,
                scope="invest",
                field_hints=("total_value_gbp", "total_value"),
                expected_value=1005.657,
            )
            cash_slot = _select_fact_slot(
                payload,
                scope="invest",
                field_hints=("cash_gbp", "cash"),
                expected_value=100.0,
            )
            blocks_built = True
            if total_slot and cash_slot:
                return (
                    f"Your Invest account total is [[{total_slot}]].\n",
                    f"Your Invest cash balance is [[{cash_slot}]].",
                )
            return (
                "Your Invest account overview is loaded from the pinned snapshot.\n",
                "Your Invest cash and holdings details are ready to review.",
            )

        script = tool_then_answer(
            "portfolio_overview",
            {"scope": "invest"},
            build_two_blocks,
            gate=gate,
            gate_after_index=1,
        )
        async with (
            MaxAIHarness(tmp_path, scripted_model=script) as harness,
            harness.open_chat_stream(
                "step1-first-block",
                "Summarise my Invest total and cash.",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            ) as stream,
        ):
            assert stream.response is not None
            assert stream.response.status_code == 200
            gate_task = asyncio.create_task(gate.wait_until_reached(wait_seconds=5.0))
            event_task = asyncio.create_task(
                stream.next_matching(
                    lambda event: event.get("type") in {"data-maxai-block", "error"},
                    wait_seconds=10.0,
                )
            )
            try:
                done, _pending = await asyncio.wait(
                    {gate_task, event_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if event_task in done:
                    assert script.errors == [], f"Scripted model callback failed: {script.errors!r}"
                    first_event = event_task.result()
                    assert first_event.get("type") == "data-maxai-block", (
                        f"Unexpected SSE event before first block: {first_event!r}"
                    )
                    first_block = first_event
                    await gate_task
                    assert script.errors == [], f"Scripted model callback failed: {script.errors!r}"
                    assert executed_tools == ["portfolio_overview"]
                    assert blocks_built is True
                else:
                    gate_task.result()
                    assert script.errors == [], f"Scripted model callback failed: {script.errors!r}"
                    assert executed_tools == ["portfolio_overview"]
                    assert blocks_built is True
                    assert gate.continued is False
                    try:
                        first_event = await asyncio.wait_for(event_task, timeout=1.5)
                    except TimeoutError as exc:
                        assert script.errors == [], (
                            f"Scripted model callback failed: {script.errors!r}"
                        )
                        assert stream.errors() == [], f"Unexpected SSE errors: {stream.errors()!r}"
                        assert executed_tools == ["portfolio_overview"]
                        assert blocks_built is True
                        assert not stream.saw_done
                        assert gate.continued is False
                        raise TargetProtocolGap(
                            "Expected first committed data-maxai-block after gate was reached "
                            f"and before gate release; observed types={stream.event_types()!r}"
                        ) from exc
                    assert script.errors == [], f"Scripted model callback failed: {script.errors!r}"
                    assert first_event.get("type") == "data-maxai-block", (
                        f"Unexpected SSE event while awaiting first block: {first_event!r}"
                    )
                    first_block = first_event

                assert gate.continued is False
                first_data = first_block.get("data", {})
                first_id = first_data.get("block_id") or first_data.get("blockId")
                assert isinstance(first_id, str) and first_id
                assert isinstance(first_data.get("seq"), int)
                first_seq = first_data["seq"]
                assert "Invest" in _extract_block_text(first_block)
                assert "1,005.66" in _extract_block_text(first_block)
                assert first_data.get("citations")

                stored_mid = await harness.app.state.assistant.store.load(
                    "step1-first-block", scope="workspace"
                )
                assert stored_mid is not None
                stored_blocks = [
                    msg.metadata["block"]
                    for msg in stored_mid.messages
                    if getattr(msg, "metadata", None)
                    and isinstance(msg.metadata, dict)
                    and "block" in msg.metadata
                ]
                assert stored_blocks == [first_data]
                reloaded_mid = await harness.get_conversation("step1-first-block")
                assert reloaded_mid.status_code == 200
                mid_blocks = [
                    part
                    for msg in reloaded_mid.json()["messages"]
                    for part in msg.get("parts", [])
                    if part.get("type") == "data-maxai-block"
                ]
                assert mid_blocks == [first_block]
                assert gate.continued is False
            finally:
                for task in (gate_task, event_task):
                    if not task.done():
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await task
                    else:
                        with contextlib.suppress(BaseException):
                            task.exception()
                gate.open()

            second_event = await stream.next_matching(
                lambda event: event.get("type") in {"data-maxai-block", "error"},
                wait_seconds=10.0,
            )
            assert second_event.get("type") == "data-maxai-block", (
                f"Unexpected SSE event after gate release: {second_event!r}"
            )
            second_block = second_event
            await stream.drain(wait_seconds=10.0)
            assert script.errors == [], f"Scripted model callback failed: {script.errors!r}"
            assert stream.errors() == [], f"Unexpected SSE errors: {stream.errors()!r}"
            assert gate.continued is True
            assert stream.saw_done is True
            assert stream.done_at_end is True

            second_data = second_block.get("data", {})
            second_id = second_data.get("block_id") or second_data.get("blockId")
            assert isinstance(second_id, str) and second_id
            assert second_id != first_id
            assert isinstance(second_data.get("seq"), int)
            assert second_data["seq"] > first_seq
            assert "cash" in _extract_block_text(second_block).lower()

            all_blocks = [
                event for event in stream.events if event.get("type") == "data-maxai-block"
            ]
            assert len(all_blocks) == 2
            assert not any(
                event.get("type") in {"text-start", "text-delta", "text-end"}
                for event in stream.events
            )
            reloaded_final = await harness.get_conversation("step1-first-block")
            assert reloaded_final.status_code == 200
            final_assistants = [
                msg for msg in reloaded_final.json()["messages"] if msg["role"] == "assistant"
            ]
            assert len(final_assistants) == 1
            final_blocks = [
                part
                for part in final_assistants[0]["parts"]
                if part.get("type") == "data-maxai-block"
            ]
            assert final_blocks == all_blocks

    asyncio.run(scenario())


@pytest.mark.xfail(
    strict=True,
    raises=TargetProtocolGap,
    reason=(
        "Step 2: per-sentence fact-slot verification that drops only the failing sentence, "
        "preserves valid blocks, saves the conversation, and emits partial outcome is not yet implemented"
    ),
)
def test_single_sentence_verification_failure_preserves_valid_block_step2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executed_tools = _track_tool_executions(monkeypatch)

    async def scenario() -> None:
        selected_slot: list[str | None] = []
        constructed_mixed_reply = False

        def build_mixed_answer(returns: list[Any]) -> tuple[str, ...]:
            nonlocal constructed_mixed_reply
            payload = returns[0].content
            assert isinstance(payload, dict)
            assert payload.get("scope") == "invest"
            assert round(float(payload["data"]["total_value_gbp"]), 3) == 1005.657
            total_slot = _select_fact_slot(
                payload,
                scope="invest",
                field_hints=("total_value_gbp", "total_value"),
                expected_value=1005.657,
            )
            selected_slot.append(total_slot)
            valid_sentence = (
                f"Your Invest account balance is [[{total_slot}]].\n"
                if total_slot
                else "Your Invest account balance is confirmed from the pinned snapshot.\n"
            )
            invalid_sentence = "Your dividend yield last week was £999,999.00 [[f999]]."
            constructed_mixed_reply = True
            return (valid_sentence, invalid_sentence)

        script = tool_then_answer(
            "portfolio_overview",
            {"scope": "invest"},
            build_mixed_answer,
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "step2-partial-drop",
                "What is my Invest total and last week's dividend yield?",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert script.errors == [], f"Scripted model callback failed: {script.errors!r}"
            assert turn.status_code == 200
            assert turn.saw_done is True
            assert turn.done_at_end is True
            assert turn.errors() == [], f"Unexpected SSE errors: {turn.errors()!r}"
            assert executed_tools == ["portfolio_overview"]
            assert constructed_mixed_reply is True

            blocks = [event for event in turn.events if event.get("type") == "data-maxai-block"]
            outcomes = [event for event in turn.events if event.get("type") == "data-turn-outcome"]
            assert len(outcomes) <= 1, f"Duplicate data-turn-outcome events: {outcomes!r}"

            if not blocks:
                raise TargetProtocolGap(
                    "Expected valid sentence to survive as data-maxai-block; "
                    f"observed={turn.event_types()!r}"
                )
            if not outcomes:
                raise TargetProtocolGap(
                    f"Expected data-turn-outcome(partial) event; observed={turn.event_types()!r}"
                )

            used_slot = selected_slot[0] if selected_slot else None
            if used_slot is None:
                raise TargetProtocolGap(
                    "Expected portfolio_overview to mint a fact slot for invest total_value_gbp"
                )

            assert outcomes[0].get("data", {}).get("outcome") == "partial"
            assert "data-conversation-saved" in turn.event_types()

            rendered_sse = "\n".join(_extract_block_text(block) for block in blocks)
            assert "Your Invest account balance is" in rendered_sse
            assert "1,005.66" in rendered_sse or "1005.66" in rendered_sse
            assert f"[[{used_slot}]]" not in rendered_sse
            assert "dividend yield last week" not in rendered_sse
            assert "999,999" not in rendered_sse
            assert "[[f999]]" not in rendered_sse

            reloaded_resp = await harness.get_conversation("step2-partial-drop")
            assert reloaded_resp.status_code == 200
            reloaded = reloaded_resp.json()
            persisted_text = _extract_persisted_assistant_text(reloaded)
            assert "Your Invest account balance is" in persisted_text
            assert "1,005.66" in persisted_text or "1005.66" in persisted_text
            assert f"[[{used_slot}]]" not in persisted_text
            assert "dividend yield last week" not in str(reloaded)
            assert "999,999" not in str(reloaded)
            assert "[[f999]]" not in str(reloaded)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("scenario_id", "expected_outcome", "expected_sdk_event"),
    [
        ("answered", "answered", "finish"),
        ("failed", "failed", "error"),
    ],
)
@pytest.mark.xfail(
    strict=True,
    raises=TargetProtocolGap,
    reason=(
        "Step 2: explicit data-turn-outcome terminal event (answered/partial/unable/interrupted/failed) "
        "distinct from SDK finish/error is not yet implemented"
    ),
)
def test_turn_outcome_event_emitted_distinct_from_sdk_finish_step2(
    tmp_path: Path,
    scenario_id: str,
    expected_outcome: str,
    expected_sdk_event: str,
) -> None:
    async def scenario() -> None:
        if scenario_id == "answered":
            script = text_reply("Direct grounded answer.")
            prompt = "Hello."
        else:
            script = ScriptedModel(
                [ErrorStep(ModelHTTPError(status_code=503, model_name="synthetic-local-model"))]
            )
            prompt = "Fail please."

        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(f"step2-outcome-{scenario_id}", prompt)
            assert script.errors == [], f"Scripted model callback failed: {script.errors!r}"
            assert turn.status_code == 200
            assert turn.saw_done is True
            assert turn.done_at_end is True

            types = turn.event_types()
            assert expected_sdk_event in types
            if scenario_id == "failed":
                assert len(turn.errors()) == 1
                assert turn.errors()[0]["errorText"] == "provider_unavailable"
            else:
                assert turn.errors() == []
                assert "Direct grounded answer." in _rendered_reply_text(turn)

            outcomes = [event for event in turn.events if event.get("type") == "data-turn-outcome"]
            if not outcomes:
                raise TargetProtocolGap(
                    f"Expected data-turn-outcome({expected_outcome}) event; "
                    f"observed types={types!r}"
                )
            assert len(outcomes) == 1, f"Duplicate data-turn-outcome events: {outcomes!r}"
            assert outcomes[0].get("data", {}).get("outcome") == expected_outcome

            outcome_index = types.index("data-turn-outcome")
            sdk_index = types.index(expected_sdk_event)
            assert outcome_index != sdk_index
            if scenario_id == "answered":
                content_indices = [
                    idx
                    for idx, event_type in enumerate(types)
                    if event_type in {"text-end", "data-maxai-block"}
                ]
                assert content_indices and outcome_index > max(content_indices)
            else:
                assert (
                    await harness.get_conversation(f"step2-outcome-{scenario_id}")
                ).status_code == 404

    asyncio.run(scenario())
