import asyncio
from pathlib import Path

import pytest
from pydantic_ai.messages import ToolReturnPart

from .harness import MaxAIHarness
from .scripted_model import TextStep, tool_then_answer


@pytest.mark.parametrize(
    ("scope", "prompt", "wrong", "correct", "amount"),
    [
        ("invest", "What is my total?", " is my ISA total.", " is my Invest total.", "£1,005.66"),
        ("isa", "总额是多少？", "是投资账户总额。", "是 ISA 总额。", "£420.00"),
    ],
)
def test_trailing_account_mismatch_is_repaired_before_stream_and_save(
    tmp_path: Path, scope: str, prompt: str, wrong: str, correct: str, amount: str
) -> None:
    def draft(returns: list[ToolReturnPart]) -> tuple[str, str]:
        slot = next(
            entry
            for entry in returns[0].content["fact_slots"]
            if entry["scope"] == scope and entry["field"] == "total_value_gbp"
        )
        token = f"[[{slot['id']}]]"
        script.enqueue(TextStep(chunks=(token, correct)))
        return token, wrong

    async def scenario() -> None:
        async with MaxAIHarness(tmp_path, scripted_model=script) as harness:
            turn = await harness.chat(
                "attribution", prompt, context={"page": "overview", "scope": scope}
            )
            assert turn.text() == amount + correct
            assert len(script.calls) == 3
            assert "without re-reading another account" in str(script.calls[-1].messages)
            (block,) = turn.blocks()
            (citation,) = block["data"]["citations"]
            assert citation["arguments"]["scope"] == scope
            assert citation["arguments"]["field"] == "/data/total_value_gbp"
            saved = (await harness.get_conversation("attribution")).json()
            parts = saved["messages"][-1]["parts"]
            assert [part for part in parts if part["type"] == "data-maxai-block"] == [block]
            assert wrong not in str(turn.events)
            assert wrong not in str(saved)

    script = tool_then_answer("read_portfolio", {"view": "overview", "scope": scope}, draft)
    asyncio.run(scenario())
