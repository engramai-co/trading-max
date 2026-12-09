"""Strict xfail integration specs for upcoming Step 1 and Step 2 MaxAI protocol contracts."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from .harness import MaxAIHarness
from .scripted_model import ErrorStep, Gate, ScriptedModel, TextStep, text_reply, tool_then_answer


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Step 1: canonical prompt with greeting/concept zero-tool routing and removal of "
        "unconditional page-context override (runtime.py:220-221) and 2-4 line rules is not yet implemented"
    ),
)
def test_greeting_and_concept_questions_require_zero_tools_step1(tmp_path: Path) -> None:
    async def scenario() -> None:
        script = ScriptedModel(
            [
                TextStep(chunks=("Hi! What would you like to look at?",)),
                TextStep(
                    chunks=(
                        "Time-weighted return (TWR) measures portfolio performance independent "
                        "of deposit and withdrawal timing.",
                    )
                ),
            ]
        )
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            greeting = await harness.chat(
                "step1-greeting",
                "hi",
                context={"page": "overview", "scope": "invest", "timezone": "Europe/London"},
            )
            assert greeting.status_code == 200
            assert greeting.tool_inputs() == []

            concept = await harness.chat(
                "step1-concept",
                "What does TWR mean?",
                context={"page": "analytics", "scope": "invest", "timezone": "Europe/London"},
            )
            assert concept.status_code == 200
            assert concept.tool_inputs() == []

            assert len(script.calls) == 2
            for call in script.calls:
                instructions = (call.instructions or "").lower()
                zero_tools_enforced = len(call.tool_names) == 0 or (
                    "greeting" in instructions
                    and "concept" in instructions
                    and "two to four" not in instructions
                    and "[inference]" not in instructions
                    and "use what the page shows when the question does not say otherwise."
                    not in instructions
                )
                assert zero_tools_enforced, (
                    "Expected zero-tool routing or Step 1 canonical prompt instructions; "
                    f"tools={len(call.tool_names)}, instructions={call.instructions!r}"
                )

    asyncio.run(scenario())


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Step 1: server-committed incremental block streaming (data-maxai-block) before stream "
        "completion is not yet implemented"
    ),
)
def test_first_verified_block_reaches_client_before_stream_ends_step1(tmp_path: Path) -> None:
    async def scenario() -> None:
        gate = Gate()

        def build_two_blocks(returns: list[Any]) -> tuple[str, ...]:
            payload = returns[0].content
            ev_id = payload["evidence_id"]
            total = payload["data"]["total_value_gbp"]
            return (
                f"Your Invest account total is £{total:,.2f} [{ev_id}]. ",
                f"Cash balance is £{payload['data']['cash_gbp']:,.2f} [{ev_id}].",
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
            assert stream.response.status_code == 200
            try:
                await gate.wait_until_reached()
                assert gate.continued is False
                await stream.drain_for(0.15)
                pre_gate_blocks = [
                    event for event in stream.events if event.get("type") == "data-maxai-block"
                ]
                assert len(pre_gate_blocks) >= 1, (
                    "Expected at least one committed data-maxai-block event before gate "
                    f"release; observed types={stream.event_types()!r}"
                )
                first_block_data = pre_gate_blocks[0].get("data", {})
                assert "block_id" in first_block_data or "blockId" in first_block_data
                assert "seq" in first_block_data
            finally:
                gate.open()
            await stream.drain()
            assert gate.continued is True
            all_blocks = [
                event for event in stream.events if event.get("type") == "data-maxai-block"
            ]
            assert len(all_blocks) >= 2

    asyncio.run(scenario())


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Step 2: per-sentence fact-slot verification that drops only the failing sentence and "
        "preserves valid blocks with partial outcome is not yet implemented"
    ),
)
def test_single_sentence_verification_failure_preserves_valid_block_step2(tmp_path: Path) -> None:
    async def scenario() -> None:
        def build_mixed_answer(returns: list[Any]) -> tuple[str, ...]:
            payload = returns[0].content
            fact_slots = payload.get("fact_slots") or payload.get("facts") or {}
            first_slot = next(iter(fact_slots), None) if isinstance(fact_slots, dict) else None
            valid_sentence = (
                f"Your Invest account total is [[{first_slot}]]. "
                if first_slot
                else f"Your Invest account total is £{payload['data']['total_value_gbp']:,.2f} "
                f"[{payload['evidence_id']}]. "
            )
            invalid_sentence = "Your dividend yield last week was £999,999.00 [[f999]]."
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
            assert turn.status_code == 200
            blocks = [event for event in turn.events if event.get("type") == "data-maxai-block"]
            assert len(blocks) >= 1, (
                f"Expected valid sentence to survive as data-maxai-block; observed={turn.event_types()!r}"
            )
            rendered = " ".join(str(block.get("data", {})) for block in blocks)
            assert "999,999" not in rendered
            assert "[[f999]]" not in rendered

            outcomes = [event for event in turn.events if event.get("type") == "data-turn-outcome"]
            assert len(outcomes) == 1
            assert outcomes[0].get("data", {}).get("outcome") == "partial"

            reloaded = (await harness.get_conversation("step2-partial-drop")).json()
            assert "999,999" not in str(reloaded)

    asyncio.run(scenario())


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Step 2: explicit data-turn-outcome terminal event (answered/partial/unable/interrupted/failed) "
        "distinct from SDK finish is not yet implemented"
    ),
)
def test_turn_outcome_event_emitted_distinct_from_sdk_finish_step2(tmp_path: Path) -> None:
    async def scenario() -> None:
        from pydantic_ai.exceptions import ModelHTTPError

        ok_script = text_reply("Direct grounded answer.")
        async with MaxAIHarness(tmp_path / "ok", scripted_model=ok_script) as harness:
            ok_turn = await harness.chat("step2-outcome-ok", "Hello.")
            assert ok_turn.status_code == 200
            ok_outcomes = [
                event for event in ok_turn.events if event.get("type") == "data-turn-outcome"
            ]
            assert len(ok_outcomes) == 1, (
                f"Expected one data-turn-outcome event; observed={ok_turn.event_types()!r}"
            )
            assert ok_outcomes[0].get("data", {}).get("outcome") == "answered"

        err_script = ScriptedModel(
            [ErrorStep(ModelHTTPError(status_code=503, model_name="synthetic-local-model"))]
        )
        async with MaxAIHarness(tmp_path / "err", scripted_model=err_script) as err_harness:
            err_turn = await err_harness.chat("step2-outcome-err", "Fail please.")
            assert err_turn.status_code == 200
            err_outcomes = [
                event for event in err_turn.events if event.get("type") == "data-turn-outcome"
            ]
            assert len(err_outcomes) == 1
            assert err_outcomes[0].get("data", {}).get("outcome") == "failed"

    asyncio.run(scenario())
