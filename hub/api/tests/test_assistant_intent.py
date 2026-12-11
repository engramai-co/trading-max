import json
from dataclasses import replace
from typing import get_args

import pytest
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.messages import (
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.profiles.openai import OpenAIJsonSchemaTransformer
from pydantic_ai.usage import RunUsage
from trading_max_api.agent import events, roles, service, tools
from trading_max_api.agent.deps import TurnState
from trading_max_api.agent.facts import mint_slots
from trading_max_api.agent.runtime import build_assistant_agent

from tools import assistant_eval_suite_a as suite
from tools.assistant_eval_fixture import (
    FAILED_JOB_ID,
    PUBLISHED_AT,
    build_eval_workspace_with_overrides,
)
from tools.assistant_fixture import DATES

OBSERVED = PUBLISHED_AT.isoformat()
WINDOW = {"start": "2026-02-02", "end": "2026-02-06"}
SCOPE = {"scope": "invest"}
BROKER = {"scope": "broker_total"}
SECURITY = {"ticker": "TEST"}
REGION = {"observed": OBSERVED, "market": "us"}
SECTOR = {**REGION, "grouping": "gics", "sector": "45"}
SERIES = {**SECURITY, "published_series_id": "$series"}
PAGES = (None, *get_args(service.PageHint))
NAMES = {
    "read_portfolio",
    "read_exposure",
    "read_performance",
    "read_events",
    "read_earnings",
    "read_security_research",
    "read_price_moments",
    "read_decisions",
    "read_market_board",
    "read_data_status",
}


@pytest.fixture(scope="module")
def workspace(tmp_path_factory):
    return build_eval_workspace_with_overrides(
        tmp_path_factory.mktemp("intent"),
        extra_artifacts_overrides={
            tools.FINANCIALS: {
                "rows": [
                    {
                        "ticker": "TEST",
                        "financials": {
                            "evidence": {
                                "filings": [
                                    {
                                        "date": "2026-02-03",
                                        "form": "10-Q",
                                        "url": "https://example.invalid/filing",
                                    }
                                ]
                            }
                        },
                    }
                ]
            },
        },
    )


@pytest.fixture
def registry():
    return tools.RoleToolset(tools.build_assistant_toolset(), mint_facts=True)


def _ctx(workspace, page=None):
    return RunContext(
        deps=workspace.deps_for_run(page, tool_profile="intent"),
        model=TestModel(),
        usage=RunUsage(),
        max_retries=1,
    )


ROUTES = [
    ("read_portfolio", "view", "overview", "portfolio_overview", SCOPE, {}),
    ("read_portfolio", "view", "holdings", "list_holdings", SCOPE, {}),
    ("read_portfolio", "view", "position", "position_detail", SCOPE | SECURITY, {}),
    ("read_exposure", None, "current", "lookthrough_exposure", {"dimension": "country"}, BROKER),
    (
        "read_exposure",
        None,
        "dated",
        "dated_exposure",
        {"dimension": "country", "on_or_before": "2026-02-03"},
        BROKER,
    ),
    (
        "read_exposure",
        "include_benchmark",
        True,
        "exposure_benchmark",
        {"dimension": "country", "category": "United States"},
        {},
    ),
    ("read_performance", "view", "period", "period_performance", SCOPE | {"range": "ALL"}, {}),
    (
        "read_performance",
        "view",
        "benchmarks",
        "compare_benchmarks",
        SCOPE | {"range": "1M", "benchmark": "VOO"},
        {},
    ),
    ("read_performance", "view", "daily", "daily_returns", SCOPE | {"range": "1M"}, {}),
    (
        "read_performance",
        "view",
        "fx_split",
        "holding_fx_split",
        {"scope": "isa", "period": "1D"},
        {},
    ),
    (
        "read_events",
        "mode",
        "calendar",
        "upcoming_events",
        SCOPE | WINDOW | {"market": "US", "kinds": ["macro"]},
        {},
    ),
    ("read_events", "mode", "timeline", "news_and_events", SCOPE | WINDOW, {}),
    ("read_earnings", None, "latest", "research_earnings", SECURITY, {}),
    (
        "read_earnings",
        "include_history",
        True,
        "read_research_lens",
        SECURITY | {"limit": 1},
        {"field": "earningsEvents"},
    ),
    (
        "read_security_research",
        "section",
        "coverage",
        "read_research_lens",
        SECURITY,
        {"discover": True},
    ),
    ("read_security_research", "section", "profile", "company_profile", SECURITY, {}),
    (
        "read_security_research",
        "section",
        "valuation_inputs",
        "read_valuation_evidence",
        SECURITY | {"listing": "US:TEST"},
        {},
    ),
    *[
        ("read_security_research", "section", lens, "read_research_lens", SECURITY, {"lens": lens})
        for lens in (
            "overview",
            "fundamentals",
            "technical",
            "analyst",
            "valuation",
            "options",
            "ledger",
        )
    ],
    ("read_price_moments", "view", "moments", "price_key_moments", BROKER | SERIES | WINDOW, {}),
    (
        "read_price_moments",
        "view",
        "headline",
        "research_headline",
        SECURITY | {"date": "2026-02-03", "reference": "https://example.invalid/outlook"},
        {},
    ),
    ("read_price_moments", "view", "since_trade", "research_position", SERIES, {}),
    ("read_decisions", "view", "recent", "recent_decisions", SCOPE, {}),
    ("read_decisions", "view", "timing", "decision_timing_and_habits", SCOPE, {}),
    ("read_decisions", "view", "habits", "review_patterns", SCOPE, {}),
    ("read_market_board", "view", "regions", "global_map", REGION, {}),
    ("read_market_board", "view", "sector", "market_sector", SECTOR, {}),
    (
        "read_market_board",
        "include_headline",
        True,
        "sector_headline",
        SECTOR | {"view": "sector"},
        {},
    ),
    *[
        ("read_data_status", "domain", domain, "data_freshness", SCOPE, {"domain": domain})
        for domain in ("portfolio", "history", "research", "decisions")
    ],
    (
        "read_data_status",
        "domain",
        "update",
        "update_issue",
        {"job": FAILED_JOB_ID},
        {"issue": "job"},
    ),
]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "selector", "view", "operation", "params", "fixed"),
    [pytest.param(*route, id=f"{route[0]}-{route[1]}-{route[2]}") for route in ROUTES],
)
async def test_intent_dispatch_matches_original_read(
    workspace, registry, name, selector, view, operation, params, fixed
):
    ctx = _ctx(workspace, "sectors")
    old_tool = registry.wrapped.tools[operation]
    original = registry.wrapped.tool_for_tool_def(old_tool.tool_def, ctx=ctx)
    params = {k: workspace.test_series_id if v == "$series" else v for k, v in params.items()}
    raw = {selector: view, **params} if selector else params
    legacy = {k: v for k, v in params.items() if k != "view"} | fixed
    old_args = original.args_validator.validate_python(legacy)
    old_deps = replace(ctx.deps, tool_profile="tuned", turn_state=TurnState())
    old = await registry._call_read(operation, old_args, replace(ctx, deps=old_deps), original)
    old = mint_slots(old_deps, operation, old, tool_args=old_args["args"].model_dump(mode="json"))

    tool = (await registry.get_tools(ctx))[name]
    call = tool.args_validator.validate_json(json.dumps(raw))
    assert tool.branches[call["intent_view"]].tool.tool_def.timeout == old_tool.timeout
    result = await registry.call_tool(name, call, ctx, tool)
    assert result.pop("tool") == name
    assert result.pop("view") == raw.get("view", call["intent_view"])
    assert result.pop("evidence_kind") == operation
    assert result == old
    assert ctx.deps.turn_state.facts.slots == old_deps.turn_state.facts.slots
    for slot in ctx.deps.turn_state.facts.slots.values():
        assert slot.evidence.tool == operation
        assert slot.evidence.evidence_id == old["evidence_id"]


@pytest.mark.anyio
async def test_definitions_are_fixed_across_pages_and_selected_card_is_bound(workspace, registry):
    def definitions(available):
        return {name: tool.tool_def for name, tool in available.items()}

    base = definitions(await registry.get_tools(_ctx(workspace)))
    assert set(base) == NAMES
    assert all(
        d.strict and not d.parameters_json_schema["additionalProperties"] for d in base.values()
    )
    payload = [
        {
            "name": d.name,
            "description": d.description,
            "parameters": d.parameters_json_schema,
            "strict": d.strict,
        }
        for d in base.values()
    ]
    assert len(json.dumps(payload, separators=(",", ":")).encode()) < 10_000
    for tool in payload:
        tool["parameters"] = OpenAIJsonSchemaTransformer(tool["parameters"], strict=True).walk()
        tool["type"] = "function"
    assert len(json.dumps(payload, separators=(",", ":")).encode()) < 10_000

    for page in PAGES:
        ctx = _ctx(workspace, page)
        bindings, meta = service._page_context_bindings(
            service.ChatContext(page=page, scope="invest", ticker="TEST")
        )
        ctx = replace(ctx, deps=replace(ctx.deps, page_bindings=bindings, page_binding_meta=meta))
        assert definitions(await registry.get_tools(ctx)) == base

    for role_name, operation, raw in [
        ("attribution", "selected_daily", dict(scope="invest", benchmark="VOO", **WINDOW)),
        ("attribution", "selected_money", dict(scope="invest", benchmark="VOO", **WINDOW)),
        ("attribution", "selected_fx", dict(scope="invest", benchmark="VOO", **WINDOW)),
        ("exposure", "selected_exposure", {"dimension": "country", "category": "United States"}),
        ("earnings-brief", "research_earnings", SECURITY),
    ]:
        role = roles.role_registry()[role_name]
        ctx = _ctx(workspace, role.page)
        deps = role.bind(ctx.deps, role.context_schema.model_validate(raw))
        ctx = replace(ctx, deps=deps)
        available = await registry.get_tools(ctx)
        selected = available.pop("read_selected_card")
        assert definitions(available) == base
        assert not set(deps.role_bindings[operation]) & selected.tool_def.parameters_json_schema[
            "properties"
        ].keys() - {"view"}
        call = selected.args_validator.validate_python({"view": operation})
        result = await registry.call_tool("read_selected_card", call, ctx, selected)
        original = roles.RoleTools.pinned(deps, role.allowed_tools).read(
            registry.wrapped.tools[operation].function.__wrapped__, {}
        )
        assert result["evidence_kind"] == operation
        assert result["evidence_id"] == original["evidence_id"]
        assert result["bound_arguments"] == original["bound_arguments"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "raw", "invalid", "allowed"),
    [
        (
            "read_portfolio",
            {"view": "overview", "ticker": "TEST"},
            "ticker",
            ("view", ["holdings", "position"]),
        ),
        (
            "read_events",
            {"mode": "calendar", **SCOPE, **WINDOW, "kinds": ["own_trade"]},
            "kinds",
            ("kinds", ["macro", "earnings", "dividend", "exchange"]),
        ),
        (
            "read_earnings",
            {**SECURITY, "include_history": "true"},
            "include_history",
            ("include_history", [True, False]),
        ),
        (
            "read_exposure",
            {"include_benchmark": True, "on_or_before": "2026-02-03"},
            "on_or_before",
            ("include_benchmark", [False]),
        ),
        (
            "read_market_board",
            {"view": "regions", "include_headline": True},
            "include_headline",
            ("view", ["sector"]),
        ),
        (
            "read_decisions",
            {"view": "timing", **BROKER, **SECURITY, "decision_date": "2026-02-03", "side": "buy"},
            "scope",
            ("scope", ["invest", "isa"]),
        ),
        (
            "read_market_board",
            {"view": "sector", **SECTOR, "market": "cn"},
            "market",
            ("market", ["us", "uk", "hk", "kr", "jp", "eu", "tw", "in", "ca", "au", "global"]),
        ),
    ],
)
async def test_wrong_field_combinations_give_structured_corrections(
    workspace, registry, tool, raw, invalid, allowed
):
    available = await registry.get_tools(_ctx(workspace))
    with pytest.raises(ModelRetry) as error:
        available[tool].args_validator.validate_python(raw)
    payload = json.loads(error.value.message)
    assert payload["error_code"] == "tool_invalid_arguments"
    assert invalid in payload["invalid"]
    assert payload["allowed"][allowed[0]] == allowed[1]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("kind", "artifact"),
    [
        ("own_trade", events.MARKERS),
        ("filing", tools.FINANCIALS),
        ("rating_change", tools.ANALYST),
    ],
)
async def test_timeline_reads_selected_kinds(workspace, registry, monkeypatch, kind, artifact):
    ctx = _ctx(workspace)
    seen = set()
    read = ctx.deps.store.read_json

    def track(run, key):
        seen.add(key)
        return read(run, key)

    monkeypatch.setattr(ctx.deps.store, "read_json", track)
    tool = (await registry.get_tools(ctx))["read_events"]
    dates = {**WINDOW, "start": DATES[0]} if kind != "filing" else WINDOW
    args = tool.args_validator.validate_python(
        {"mode": "timeline", **SCOPE, **dates, **SECURITY, "kinds": [kind]}
    )
    result = await registry.call_tool("read_events", args, ctx, tool)
    assert result["evidence_kind"] == "news_and_events"
    assert {row["kind"] for row in result["data"]["items"]} == {kind}
    assert seen == {artifact, tools.COVERAGE}


@pytest.mark.anyio
async def test_original_deadline_applies_in_agent_loop(workspace, registry):
    ctx = _ctx(workspace)
    registry.wrapped.tools["read_research_lens"].timeout = 0
    calls = 0

    def respond(messages, _info):
        nonlocal calls
        calls += 1
        if calls == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "read_security_research",
                        {"section": "profile", **SECURITY, "listing": "US:TEST"},
                    )
                ]
            )
        if calls == 2:
            assert isinstance(retry := messages[-1].parts[0], ToolReturnPart)
            assert retry.outcome == "retried"
            assert json.loads(retry.content)["invalid"] == ["listing"]
            return ModelResponse(
                parts=[ToolCallPart("read_security_research", {"section": "technical", **SECURITY})]
            )
        assert isinstance(result := messages[-1].parts[0], ToolReturnPart)
        assert result.content["evidence_kind"] == "read_research_lens"
        assert result.content["quality"]["reason_code"] == "tool_timed_out"
        return ModelResponse(parts=[TextPart("Done.")])

    model = FunctionModel(respond)
    agent = build_assistant_agent([registry.wrapped])
    with agent.override(model=model):
        await agent.run("Read about this company.", deps=ctx.deps)
    assert calls == 3


def test_suite_a_service_selects_intent_and_applies_page_defaults():
    q = suite.SuiteAQuestion(
        id="intent-service",
        language="en",
        category="single_fact",
        question="What is the cash balance on this page?",
        page_context={"page": "overview", "scope": "invest"},
        allowed_tools=("read_portfolio",),
        required_tools=(("read_portfolio",),),
        forbidden_tools=(),
        param_constraints=(),
    )
    transcript = suite.chat.OfflineTranscript(
        (suite.chat.ToolCallSpec("read_portfolio", {"view": "overview"}),), "Cash is [[f1]]."
    )
    turn = suite.run_suite_a_turn(
        q,
        tool_profile="intent",
        model_for=lambda _q, ws: suite.chat.scripted_model_from_transcript(transcript, ws),
    )
    calls = suite._scan_sse(turn.sse_events)[0]
    assert turn.http_status == 200
    assert calls[0].output["evidence_kind"] == "portfolio_overview"
    assert calls[0].output["bound_arguments"]["scope"] == "invest"


@pytest.mark.anyio
async def test_latest_update_uses_visible_jobs_and_keeps_exact_evidence(workspace, registry):
    ctx = _ctx(workspace, "health")
    sources = ctx.deps.page_sources
    job = sources.job(FAILED_JOB_ID)
    sources = replace(
        sources, recent_jobs=lambda _limit: [job.model_copy(update={"status": "succeeded"}), job]
    )
    ctx = replace(ctx, deps=replace(ctx.deps, page_sources=sources))
    tool = (await registry.get_tools(ctx))["read_data_status"]

    async def read(raw):
        args = tool.args_validator.validate_python({"domain": "update", **raw})
        return await registry.call_tool("read_data_status", args, ctx, tool)

    latest = await read({})
    assert latest["data"]["job_id"] == job.job_id
    assert latest["evidence_id"] == (await read({"job": job.job_id}))["evidence_id"]
    assert (await read({"issue": "stale"}))["evidence_kind"] == "update_issue"


@pytest.mark.anyio
async def test_intent_calendar_exchange_keeps_the_existing_events(workspace, registry):
    ctx = _ctx(workspace)
    raw = {**SCOPE, **SECURITY, "start": "2025-12-24", "end": "2025-12-25", "kinds": ["exchange"]}
    tool = (await registry.get_tools(ctx))["read_events"]
    args = tool.args_validator.validate_python({"mode": "calendar", **raw})
    current = await registry.call_tool("read_events", args, ctx, tool)
    old = events.upcoming_events(
        replace(ctx, deps=replace(ctx.deps, tool_profile="tuned")),
        events.UpcomingEventArgs.model_validate(raw),
    )
    assert current["evidence_id"] == old["evidence_id"]
    assert current["data"]["items"] == old["data"]["items"]
    assert {row["kind"] for row in current["data"]["items"]} == {"holiday", "half_day"}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "raw",
    [
        {"view": "regions", "market": "us"},
        {"view": "sector", "market": "us", "grouping": "gics", "sector": "45"},
        {
            "view": "sector",
            "include_headline": True,
            "market": "us",
            "grouping": "gics",
            "sector": "45",
        },
    ],
)
async def test_market_board_resolves_current_publication_across_pages(workspace, registry, raw):
    ctx = _ctx(workspace, "research")
    tool = (await registry.get_tools(ctx))["read_market_board"]

    async def read(params):
        args = tool.args_validator.validate_python(params)
        return await registry.call_tool("read_market_board", args, ctx, tool)

    current = await read(raw)
    assert current["data"]["observed"] == OBSERVED
    exact = await read({**raw, "observed": OBSERVED})
    assert current["evidence_id"] == exact["evidence_id"]
