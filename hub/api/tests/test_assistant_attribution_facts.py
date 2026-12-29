import json

import pytest
from fastapi.testclient import TestClient
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall
from trading_max_api.agent import attribution_role, tools
from trading_max_api.agent.deps import AssistantDepsFactory
from trading_max_api.agent.facts import mint_slots
from trading_max_api.agent.runtime import build_assistant_agent
from trading_max_api.artifacts import ArtifactStore

from tools.assistant_fixture import DATES, publication

from .test_assistant_facts import _StubDeps
from .test_assistant_page_roles import page_figure_outputs
from .test_assistant_runtime import block_text, events, make_app, user_turn

SELECTION = attribution_role.AttributionContext(
    scope="invest", benchmark="VOO", start=DATES[0], end=DATES[2], range="1M"
)


def chat(tmp_path, reply):
    calls = ["selected_money", "selected_daily"]
    results = {}

    async def stream(messages, info):
        for part in messages[-1].parts:
            if isinstance(part, ToolReturnPart) and part.tool_call_id in calls:
                results[part.tool_call_id] = part.content
        if not results:
            yield {
                i: DeltaToolCall(
                    name="read_selected_card",
                    json_args=json.dumps({"view": name}),
                    tool_call_id=name,
                )
                for i, name in enumerate(calls)
            }
            return
        ids = {
            slot["field"]: "[[" + slot["id"] + "]]"
            for result in results.values()
            for slot in result.get("fact_slots", [])
        }
        yield reply.format(ids)

    store = ArtifactStore(tmp_path)
    publication(store)
    factory = AssistantDepsFactory(store)
    deps = factory.for_run()
    app, service = make_app(tmp_path, stream)
    service.agent = build_assistant_agent([tools.build_assistant_toolset()])
    service.deps_for_run = factory.for_run
    body = user_turn("attribution", "u", "What was the P&L and return for this interval?")
    body["context"] = {
        "role": "attribution",
        "page": "analytics",
        "scope": SELECTION.scope,
        "range": SELECTION.range,
        "benchmark": SELECTION.benchmark,
        "object": SELECTION.model_dump(),
        "snapshotId": deps.snapshot_id,
    }
    client = TestClient(app)
    response = client.post("/v1/assistant/chat", json=body)
    assert response.status_code == 200
    return client, deps, results, events(response.text)


def test_selected_chart_figures_keep_card_evidence_in_chat_history(tmp_path):
    client, deps, results, chunks = chat(
        tmp_path,
        "From {0[start]} to {0[end]}, Invest gained {0[pnl]} and returned "
        "{0[window_twr_fraction]} vs VOO {0[window_benchmarks.VOO]}.",
    )
    reader = attribution_role.ATTRIBUTION.reader(deps, SELECTION)
    for tool in (attribution_role.selected_money, attribution_role.selected_daily):
        result = results[tool.__name__]
        card = reader.read(tool, {})
        assert result["data"] == card["data"]
        assert result["evidence_id"] == card["evidence_id"]
        assert result["fact_slots"]
        assert all(s["period"] == "2026-01-28..2026-01-30" for s in result["fact_slots"])
    assert (
        block_text(chunks)
        == "From 2026-01-28 to 2026-01-30, Invest gained £50.00 and returned 5.00% vs VOO 4.00%."
    )
    live = [c for c in chunks if c["type"] == "data-maxai-block"]
    saved = client.get("/v1/assistant/conversations/attribution").json()["messages"][-1]["parts"]
    assert [p for p in saved if p["type"] == "data-maxai-block"] == live
    citations = live[0]["data"]["citations"]
    assert citations[-1]["source"] == "market"
    assert citations[-1]["arguments"]["benchmark_basis"] == "adjusted_price_gbp"
    assert citations[-1]["arguments"]["benchmark_currency"] == "GBP"
    assert [c["arguments"]["field"] for c in citations] == [
        "/data/start",
        "/data/end",
        "/data/pnl",
        "/data/window_twr_fraction",
        "/data/window_benchmarks/VOO",
    ]
    for citation in citations:
        result = results[citation["tool"]]
        assert citation["evidenceId"] == result["evidence_id"]
        assert citation["arguments"].items() >= result["bound_arguments"].items()


@pytest.mark.parametrize("reply", ["ISA gained {0[pnl]}.", "Invest gained £50.00."])
def test_selected_chart_rejects_another_account_or_literal_money(tmp_path, reply):
    _, _, _, chunks = chat(tmp_path, reply)
    assert "£50.00" not in block_text(chunks)
    assert [c["data"]["outcome"] for c in chunks if c["type"] == "data-turn-outcome"] == ["unable"]


def test_daily_slots_keep_observation_counts_without_an_unsupported_comparison(tmp_path):
    result = page_figure_outputs(tmp_path)["selected_daily"]
    result["data"]["benchmark_basis"] = None
    deps = _StubDeps(snapshot_id=result["snapshot_id"])
    slots = mint_slots(deps, "selected_daily", result, tool_args=result["bound_arguments"])
    assert {s["field"] for s in slots["fact_slots"]} == {
        "window_start",
        "window_end",
        "window_twr_fraction",
        "worst_day.date",
        "worst_day.return_fraction",
        "observed_intervals",
        "total_intervals",
        "total_items",
    }


def test_selected_fx_requires_the_same_publication_account_and_endpoints(tmp_path):
    result = page_figure_outputs(tmp_path)["selected_fx"]
    args = result["bound_arguments"]
    deps = _StubDeps(snapshot_id=result["snapshot_id"])
    for changed in ({"scope": "invest"}, {"start": DATES[0]}, {"end": DATES[2]}):
        assert "fact_slots" not in mint_slots(deps, "selected_fx", result, tool_args=args | changed)
    stale = result | {"snapshot_id": "other"}
    assert "fact_slots" not in mint_slots(deps, "selected_fx", stale, tool_args=args)
    slots = mint_slots(deps, "selected_fx", result, tool_args=args)["fact_slots"]
    assert {s["field"]: s["value"] for s in slots} == {
        "start": args["start"],
        "end": args["end"],
        "fx_effect_gbp": -34,
        "local_price_effect_gbp": 10,
    }
