from pathlib import Path

import pytest

from .harness import MaxAIHarness
from .scripted_model import ScriptedModel, tool_then_answer_steps


@pytest.mark.anyio
async def test_benchmark_chat_switches_between_selected_dates_and_full_history(tmp_path: Path):
    def answer(returns):
        slots = {slot["field"]: slot["id"] for slot in returns[0].content["fact_slots"]}
        return (
            f"Invest [[{slots['portfolio_twr_fraction']}]] vs VOO [[{slots['return_fraction']}]].",
        )

    script = ScriptedModel()
    context = {
        "page": "analytics",
        "scope": "invest",
        "range": "ALL",
        "start": "2026-01-28",
        "end": "2026-01-30",
        "benchmark": "VOO",
    }
    async with MaxAIHarness(tmp_path, scripted_model=script) as harness:

        async def compare(turn, prompt, filters, expected, start, end):
            script.enqueue(
                *tool_then_answer_steps(
                    "read_performance",
                    {"view": "benchmarks", **filters},
                    answer,
                    tool_call_id=f"compare_{turn}",
                )
            )
            result = await harness.chat(
                "benchmark-window", prompt, message_id=f"u{turn}", context=context
            )
            assert result.errors() == [], script.errors
            assert result.text() == expected
            assert [
                event["data"]["outcome"]
                for event in result.events
                if event["type"] == "data-turn-outcome"
            ] == ["answered"]
            citations = result.blocks()[0]["data"]["citations"]
            assert len(citations) == 2
            for citation in citations:
                assert citation["tool"] == "compare_benchmarks"
                assert citation["arguments"]["start"] == start
                assert citation["arguments"]["end"] == end

        await compare(
            1,
            "Compare this period with VOO.",
            {},
            "Invest 5.00% vs VOO 4.00%.",
            "2026-01-28",
            "2026-01-30",
        )
        filters = {"scope": "invest", "benchmark": "VOO"}
        await compare(
            2,
            "Use all history instead.",
            filters | {"range": "ALL"},
            "Invest 2.00% vs VOO 8.00%.",
            "2026-01-28",
            "2026-02-03",
        )
        await compare(
            3,
            "What about January 29 through 31?",
            filters | {"start": "2026-01-29", "end": "2026-01-31"},
            "Invest 0.00% vs VOO 1.96%.",
            "2026-01-29",
            "2026-01-30",
        )
