import asyncio
import json

import httpx2
import pytest
from trading_max.llm.model import ModelConnection, _make_model
from trading_max_api.agent.intent import _INTENTS

from tools import assistant_eval_bench as bench
from tools import assistant_eval_chat as chat
from tools import assistant_eval_suite_a as sa


def _budget(provider: str, model: str) -> bench.BudgetLedger:
    return bench.BudgetLedger(
        limit=bench.BudgetLimit(
            max_cost_usd=15,
            input_price_per_mtok_usd=1,
            output_price_per_mtok_usd=1,
        ),
        provider=provider,
        model_id=model,
    )


@pytest.mark.parametrize(
    "provider,model",
    [
        ("openai", "gpt-6-luna"),
        ("lmstudio", "local-model"),
        ("ollama", "llama3"),
        ("openrouter", "openai/gpt-4o-mini"),
    ],
)
@pytest.mark.parametrize("language,greeting", [("en", "Hello there!"), ("zh", "你好！")])
def test_suite_a_api_greeting_reaches_transport_with_intent_tools(
    provider, model, language, greeting
):
    sent = []

    def capture(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(400, json={"error": {"message": "synthetic-stop"}})

    connection = ModelConnection(
        provider=provider,
        model=model,
        base_url="https://example.invalid/v1",
        api_key="synthetic-secret",
    )
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(capture))
    adapter = _make_model(connection, connection.base_url, client, timeout_s=5)
    question = sa.SuiteAQuestion(
        id="synthetic-greeting",
        language=language,
        category="greeting",
        page_context={"page": "overview"},
        question=greeting,
        allowed_tools=(),
        required_tools=(),
        param_constraints=(),
        forbidden_tools=("*",),
    )
    try:
        turn = sa.run_suite_a_turn(
            question, model_for=lambda _q, _ws: adapter, budget=_budget(provider, model)
        )
    finally:
        asyncio.run(client.aclose())

    assert len(sent) == 1, turn.trace.get("budget_exceeded_reason")
    assert _INTENTS.keys() <= {tool.get("function", tool)["name"] for tool in sent[0]["tools"]}


def test_wire_guard_accepts_exact_compact_utf8_bytes_and_blocks_one_extra_space():
    payload = {"输入": ["你 好", {}, [], None]}
    size = len('{"输入":["你 好",{},[],null]}'.encode())
    assert chat._wire_json_utf8_bytes(payload) == size
    budget = _budget("openai", "gpt-6-luna")
    token = chat._WIRE_INPUT_BUDGET_CTX.set((size, budget, {}))

    def check_body() -> None:
        body = json.dumps(payload, ensure_ascii=True, indent=2).encode()
        request = httpx2.Request("POST", "https://example.invalid", content=body)
        asyncio.run(chat._wire_input_budget_request_hook(request))

    try:
        check_body()
        payload["输入"][0] = "你  好"
        with pytest.raises(
            bench.BudgetExceededError, match="candidate_wire_input_exceeds_reservation"
        ):
            check_body()
    finally:
        chat._WIRE_INPUT_BUDGET_CTX.reset(token)
