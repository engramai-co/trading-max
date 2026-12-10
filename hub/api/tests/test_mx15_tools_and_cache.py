"""Unit and integration tests for MX-15 menus, bindings, turn cache, and error taxonomy."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from pydantic_ai import Agent, FunctionToolset, ModelRetry, RunContext, ToolFailed
from pydantic_ai.messages import (
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RunUsage
from trading_max.infrastructure.artifacts import ArtifactIntegrityError
from trading_max.infrastructure.snapshots import SnapshotIntegrityError
from trading_max.infrastructure.sqlite import SqliteDatabase
from trading_max.research.coverage import build_coverage_payload
from trading_max.research.news import NEWS_KEY, NEWS_STATUS_KEY
from trading_max.research.venues import VenueClaim
from trading_max_api.agent import events, insights, research_tools, tools
from trading_max_api.agent.cache import TurnSnapshotCache, turn_cache
from trading_max_api.agent.deps import AssistantDepsFactory, bind_page_defaults
from trading_max_api.agent.runtime import build_assistant_agent
from trading_max_api.agent.service import (
    AssistantService,
    BoundModel,
    ChatContext,
    ChatObservation,
    _page_context_bindings,
)
from trading_max_api.agent.store import SqliteConversationStore
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.index_models import IndexHistory, IndexIdentity, IndexPoint
from trading_max_api.research import ResearchLedger
from trading_max_api.research_listing import PinnedListing
from trading_max_api.routes.assistant import router as assistant_router
from trading_max_api.routes.research import router as research_router
from trading_max_api.watchlist import WatchlistStore

from tools.assistant_eval_fixture import _page_sources
from tools.assistant_fixture import AS_OF, DATES
from tools.assistant_fixture import publication as publish_fixture


def _ctx(deps, *, retry: int = 0, max_retries: int = 1):
    return RunContext(
        deps=deps,
        model=FunctionModel(lambda _messages, _info: ModelResponse(parts=[])),
        usage=RunUsage(),
        retry=retry,
        max_retries=max_retries,
    )


@pytest.mark.parametrize(
    "page",
    ["overview", "holdings", "analytics", "sectors", "research", "review", "health", "settings"],
)
def test_each_page_initial_menu_stays_under_twenty_tools_with_fallback(tmp_path, page):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)
    toolset = tools.RoleToolset(tools.build_assistant_toolset())
    deps_tuned = AssistantDepsFactory(store, tool_profile="tuned").for_run(page)
    exposed_tuned = asyncio.run(toolset.get_tools(_ctx(deps_tuned)))
    assert len(exposed_tuned) < 20
    assert tools.CROSS_PAGE_TOOL in exposed_tuned
    for tool_name in tools.PAGE_TOOL_MENUS[page]:
        assert tool_name in exposed_tuned
    for tool_name in tools.PAGE_TOOLS:
        assert tool_name not in exposed_tuned

    deps_with_page_sources = replace(deps_tuned, page_sources=object())
    exposed_with_sources = asyncio.run(toolset.get_tools(_ctx(deps_with_page_sources)))
    assert len(exposed_with_sources) < 20
    assert tools.CROSS_PAGE_TOOL in exposed_with_sources
    for tool_name, owner_page in tools.PAGE_TOOLS.items():
        if owner_page == page:
            assert tool_name in exposed_with_sources
        else:
            assert tool_name not in exposed_with_sources

    deps_legacy = AssistantDepsFactory(store, tool_profile="legacy").for_run(page)
    exposed_legacy = asyncio.run(toolset.get_tools(_ctx(deps_legacy)))
    assert tools.CROSS_PAGE_TOOL not in exposed_legacy
    assert len(exposed_legacy) > len(exposed_tuned)


def test_cross_page_fallback_unlocks_target_page_tools_within_same_turn(tmp_path):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)
    toolset = tools.RoleToolset(tools.build_assistant_toolset())
    deps = AssistantDepsFactory(store, tool_profile="tuned").for_run("settings")

    step = {"count": 0}
    seen_tool_names: list[set[str]] = []

    def scripted(_messages, info):
        seen_tool_names.append({t.name for t in info.function_tools})
        step["count"] += 1
        if step["count"] == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name=tools.CROSS_PAGE_TOOL,
                        args={"page": "research"},
                        tool_call_id="unlock_1",
                    )
                ]
            )
        if step["count"] == 2:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="read_research_lens",
                        args={"ticker": "TEST", "lens": "analyst"},
                        tool_call_id="read_2",
                    )
                ]
            )
        return ModelResponse(parts=[TextPart(content="Cross-page lookup completed.")])

    agent = Agent(FunctionModel(scripted), deps_type=type(deps), toolsets=[toolset])
    result = asyncio.run(agent.run("Check analyst lens for TEST", deps=deps))
    assert result.output == "Cross-page lookup completed."
    assert "read_research_lens" not in seen_tool_names[0]
    assert tools.CROSS_PAGE_TOOL in seen_tool_names[0]
    assert "read_research_lens" in seen_tool_names[1]
    assert "research" in deps.turn_state.unlocked_pages


def test_page_context_bindings_inject_defaults_and_allow_clean_overrides(tmp_path):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)
    research_ctx = ChatContext(
        page="research",
        scope="invest",
        ticker="TEST",
        listing="US:TEST",
        publishedSeriesId="0123456789abcdef0123",
        lens="analyst",
        range="3M",
        start="2026-01-01",
        end="2026-02-03",
    )
    bindings, meta = _page_context_bindings(research_ctx)
    assert bindings["read_research_lens"] == {"ticker": "TEST", "lens": "analyst"}
    assert bindings["read_valuation_evidence"] == {"ticker": "TEST", "listing": "US:TEST"}
    assert bindings["price_key_moments"] == {
        "scope": "invest",
        "ticker": "TEST",
        "published_series_id": "0123456789abcdef0123",
        "start": "2026-01-01",
        "end": "2026-02-03",
    }
    assert meta["ticker"] == "TEST"
    assert meta["range"] == "3M"

    deps = replace(
        AssistantDepsFactory(store, tool_profile="tuned").for_run("research"),
        page_bindings=bindings,
        page_binding_meta=meta,
    )
    toolset = tools.RoleToolset(tools.build_assistant_toolset())
    ctx = _ctx(deps)
    exposed = asyncio.run(toolset.get_tools(ctx))

    lens_tool = exposed["read_research_lens"]
    parsed_default = lens_tool.args_validator.validate_python({})
    assert parsed_default["args"].ticker == "TEST"
    assert parsed_default["args"].lens == "analyst"

    res_default = asyncio.run(
        toolset.call_tool("read_research_lens", parsed_default, ctx, lens_tool)
    )
    assert res_default["status"] == "ok"
    assert res_default["data"]["lens"] == "analyst"
    assert res_default["bound_arguments"]["ticker"] == "TEST"
    assert res_default["bound_arguments"]["lens"] == "analyst"

    parsed_discover = lens_tool.args_validator.validate_python({"discover": True})
    assert parsed_discover["args"].ticker == "TEST"
    assert parsed_discover["args"].lens is None
    assert parsed_discover["args"].discover is True

    moments_tool = exposed["price_key_moments"]
    parsed_page_moments = moments_tool.args_validator.validate_python({})
    assert parsed_page_moments["args"].ticker == "TEST"
    assert parsed_page_moments["args"].published_series_id == "0123456789abcdef0123"
    assert parsed_page_moments["args"].start == "2026-01-01"
    assert parsed_page_moments["args"].end == "2026-02-03"

    parsed_override_ticker = moments_tool.args_validator.validate_python(
        {"ticker": "OTHER", "start": "2026-01-01", "end": "2026-02-03"}
    )
    assert parsed_override_ticker["args"].ticker == "OTHER"
    assert parsed_override_ticker["args"].published_series_id is None
    assert parsed_override_ticker["args"].scope == "invest"

    parsed_override_dates = moments_tool.args_validator.validate_python(
        {"start": "2025-12-01", "end": "2026-01-15"}
    )
    assert parsed_override_dates["args"].ticker == "TEST"
    assert parsed_override_dates["args"].start == "2025-12-01"
    assert parsed_override_dates["args"].end == "2026-01-15"

    analytics_ctx = ChatContext(
        page="analytics",
        scope="isa",
        range="6M",
        benchmark="QQQ",
        start="2026-01-01",
        end="2026-02-03",
    )
    analytics_bindings, _ = _page_context_bindings(analytics_ctx)
    assert analytics_bindings["period_performance"] == {"scope": "isa", "range": "6M"}
    assert analytics_bindings["compare_benchmarks"] == {
        "scope": "isa",
        "range": "6M",
        "benchmark": "QQQ",
    }
    assert analytics_bindings["daily_returns"] == {
        "scope": "isa",
        "range": "6M",
        "benchmark": "QQQ",
        "start": "2026-01-01",
        "end": "2026-02-03",
    }

    index_ctx = ChatContext(
        page="research",
        indexId="sp500",
        publishedSeriesId="0123456789abcdef0123",
        start="2026-01-01",
        end="2026-02-03",
    )
    index_bindings, index_meta = _page_context_bindings(index_ctx)
    assert index_bindings["price_key_moments"]["index_id"] == "sp500"
    assert index_bindings["price_key_moments"]["published_series_id"] == "0123456789abcdef0123"
    assert index_meta["index_id"] == "sp500"

    review_ctx = ChatContext(
        page="review",
        scope="invest",
        range="1Y",
        horizon="20_sessions",
        habit="before_earnings",
    )
    review_bindings, _ = _page_context_bindings(review_ctx)
    assert review_bindings["review_patterns"] == {
        "scope": "invest",
        "horizon": "20_sessions",
        "habit": "before_earnings",
    }
    assert review_bindings["recent_decisions"] == {"scope": "invest", "range": "1Y"}


def test_turn_cache_byte_cap_eviction_oversized_skip_single_flight_and_receipt_parity(tmp_path):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)

    uncached_deps = AssistantDepsFactory(store, tool_profile="legacy").for_run("analytics")
    cached_deps = AssistantDepsFactory(store, tool_profile="tuned").for_run("analytics")

    calls = [
        (tools.period_performance, tools.PeriodArgs(scope="broker_total", range="ALL")),
        (
            tools.compare_benchmarks,
            tools.BenchmarkArgs(scope="broker_total", range="ALL", benchmark="VOO"),
        ),
        (tools.period_performance, tools.PeriodArgs(scope="broker_total", range="ALL")),
        (tools.list_holdings, tools.HoldingsArgs(scope="broker_total", limit=10)),
        (tools.list_holdings, tools.HoldingsArgs(scope="broker_total", limit=10)),
    ]
    for fn, args in calls:
        r_uncached = fn(_ctx(uncached_deps), args)
        r_cached = fn(_ctx(cached_deps), args)
        assert r_cached == r_uncached

    uncached_stats = turn_cache(uncached_deps.store).stats()
    cached_stats = turn_cache(cached_deps.store).stats()
    assert cached_stats.physical_reads < uncached_stats.physical_reads
    assert cached_stats.hits > 0

    class CountingStore:
        def __init__(self):
            self.calls = 0
            self.lock = threading.Lock()

        def read_json(self, run_id: str, key: str) -> dict:
            with self.lock:
                self.calls += 1
            time.sleep(0.03)
            return {"key": key, "payload": "x" * 200}

        def read_text(self, run_id: str, key: str) -> str:
            with self.lock:
                self.calls += 1
            return "a" * (500 if key == "big" else 120)

    backing = CountingStore()
    bounded = TurnSnapshotCache(backing, max_bytes=320)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: bounded.read_json("r1", "k1"), range(6)))
    assert backing.calls == 1
    assert all(item == results[0] for item in results)
    assert bounded.stats().hits == 5
    assert bounded.stats().current_bytes <= 320

    bounded.read_text("r1", "big")
    assert bounded.stats().skipped_oversized == 1
    assert bounded.stats().current_bytes <= 320

    bounded.read_text("r1", "small1")
    bounded.read_text("r1", "small2")
    bounded.read_text("r1", "small3")
    stats = bounded.stats()
    assert stats.evictions >= 1
    assert stats.current_bytes <= 320


def test_error_taxonomy_covers_all_five_categories_and_both_integrity_exceptions(
    tmp_path, monkeypatch
):
    empty_store = ArtifactStore(tmp_path / "empty")
    empty_deps = AssistantDepsFactory(empty_store).for_run("overview")
    empty_res = tools.list_holdings(
        _ctx(empty_deps), tools.HoldingsArgs(scope="broker_total", limit=10)
    )
    assert empty_res["status"] == "unavailable"
    assert empty_res["quality"]["error_category"] == "empty"
    assert empty_res["quality"]["error_code"] == "tool_data_empty"
    assert empty_res["quality"]["retryable"] is False
    assert empty_res["quality"]["next_action"] == "continue_without"

    store = ArtifactStore(tmp_path / "full")
    publish_fixture(store)
    deps = AssistantDepsFactory(store).for_run("analytics")
    unsupported_res = tools.compare_benchmarks(
        _ctx(deps), tools.BenchmarkArgs(scope="cfd", range="ALL", benchmark="VOO")
    )
    assert unsupported_res["status"] == "not_applicable"
    assert unsupported_res["quality"]["error_category"] == "unsupported"
    assert unsupported_res["quality"]["error_code"] == "tool_operation_unsupported"
    assert unsupported_res["quality"]["retryable"] is False
    assert unsupported_res["quality"]["next_action"] == "continue_without"

    ledger = ResearchLedger(store, WatchlistStore(tmp_path / "full"))
    expired_deps = AssistantDepsFactory(
        store,
        bind_price_series=ledger.bind_price_series,
    ).for_run("research")
    expired_res = insights.price_key_moments(
        _ctx(expired_deps),
        insights.MomentsArgs(
            scope="invest",
            ticker="TEST",
            start="2026-01-27",
            end="2026-02-03",
            published_series_id="0123456789abcdef0123",
        ),
    )
    assert expired_res["status"] == "unavailable"
    assert expired_res["quality"]["reason_code"] == "displayed_price_series_mismatch"
    assert expired_res["quality"]["error_category"] == "expired"
    assert expired_res["quality"]["error_code"] == "tool_selection_expired"
    assert expired_res["quality"]["retryable"] is False
    assert expired_res["quality"]["next_action"] == "continue_without"

    for exc_cls in (ArtifactIntegrityError, SnapshotIntegrityError):
        corrupted_store = ArtifactStore(tmp_path / f"corrupt_{exc_cls.__name__}")
        publish_fixture(corrupted_store)

        def fail_json(_run_id, _key, *, _exc=exc_cls):
            raise _exc("corrupted checksum")

        def fail_text(_run_id, _key, *, _exc=exc_cls):
            raise _exc("corrupted csv")

        monkeypatch.setattr(corrupted_store, "read_json", fail_json)
        monkeypatch.setattr(corrupted_store, "read_text", fail_text)
        corrupted_ledger = ResearchLedger(
            corrupted_store, WatchlistStore(tmp_path / f"corrupt_{exc_cls.__name__}")
        )
        c_deps = AssistantDepsFactory(
            corrupted_store, bind_price_series=corrupted_ledger.bind_price_series
        ).for_run("overview")

        holdings_err = tools.list_holdings(
            _ctx(c_deps), tools.HoldingsArgs(scope="broker_total", limit=10)
        )
        assert holdings_err["status"] == "unavailable"
        assert holdings_err["quality"]["error_category"] == "integrity"
        assert holdings_err["quality"]["error_code"] == "tool_data_integrity_error"

        perf_err = tools.period_performance(
            _ctx(c_deps), tools.PeriodArgs(scope="broker_total", range="ALL")
        )
        assert perf_err["status"] == "unavailable"
        assert perf_err["quality"]["error_category"] == "integrity"
        assert perf_err["quality"]["error_code"] == "tool_data_integrity_error"

        lens_err = tools.read_research_lens(
            _ctx(c_deps), tools.ResearchArgs(ticker="TEST", lens="analyst")
        )
        assert lens_err["status"] == "unavailable"
        assert lens_err["quality"]["error_category"] == "integrity"
        assert lens_err["quality"]["error_code"] == "tool_data_integrity_error"

        daily_err = insights.daily_returns(
            _ctx(c_deps),
            insights.DailyArgs(scope="broker_total", start="2026-01-27", end="2026-02-03"),
        )
        assert daily_err["status"] == "unavailable"
        assert daily_err["quality"]["error_category"] == "integrity"
        assert daily_err["quality"]["error_code"] == "tool_data_integrity_error"

        pos_err = research_tools.research_position(
            _ctx(c_deps),
            research_tools.PositionArgs(ticker="TEST", published_series_id="0123456789abcdef0123"),
        )
        assert pos_err["status"] == "unavailable"
        assert pos_err["quality"]["error_category"] == "integrity"
        assert pos_err["quality"]["error_code"] == "tool_data_integrity_error"

        ev_err = events.event_data(
            c_deps,
            events.EventArgs(scope="invest", start="2026-01-01", end="2026-02-28"),
            upcoming=True,
        )
        assert ev_err["status"] == "unavailable"
        assert ev_err["quality"]["error_category"] == "integrity"
        assert ev_err["quality"]["error_code"] == "tool_data_integrity_error"


def test_timeout_retry_preserves_recovery_and_exhausted_returns_typed_timeout(tmp_path):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)
    deps = AssistantDepsFactory(store).for_run("overview")
    inner = FunctionToolset(timeout=0.02)

    @inner.tool
    def slow_tool(_ctx: tools.Context, args: tools.Scoped) -> tools.Json:
        time.sleep(0.15)
        return {"status": "ok", "scope": args.scope}

    toolset = tools.RoleToolset(inner)

    exposed = asyncio.run(toolset.get_tools(_ctx(deps)))
    slow = exposed["slow_tool"]
    parsed = slow.args_validator.validate_python({"scope": "invest"})

    with pytest.raises(ModelRetry, match="tool_timed_out") as first_timeout:
        asyncio.run(
            toolset.call_tool("slow_tool", parsed, _ctx(deps, retry=0, max_retries=1), slow)
        )
    retry_payload = json.loads(str(first_timeout.value.message))
    assert retry_payload["error_code"] == "tool_timed_out"
    assert retry_payload["retryable"] is True
    assert retry_payload["next_action"] == "retry_once"

    exhausted = asyncio.run(
        toolset.call_tool("slow_tool", parsed, _ctx(deps, retry=1, max_retries=1), slow)
    )
    assert exhausted["status"] == "unavailable"
    assert exhausted["quality"]["reason_code"] == "tool_timed_out"
    assert exhausted["quality"]["error_category"] == "timeout"
    assert exhausted["quality"]["error_code"] == "tool_timed_out"
    assert exhausted["quality"]["retryable"] is False
    assert exhausted["quality"]["next_action"] == "use_alternative"


def test_clean_pagination_with_next_cursor_is_ok_not_partial(tmp_path):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)
    deps = AssistantDepsFactory(store).for_run("research")
    page1 = tools.read_research_lens(
        _ctx(deps), tools.ResearchArgs(ticker="TEST", lens="fundamentals", limit=1)
    )
    assert page1["data"]["total_items"] > 1
    assert page1["data"]["next_cursor"] == 1
    assert page1["quality"]["issues"] == []
    assert page1["status"] == "ok"

    page2 = tools.read_research_lens(
        _ctx(deps), tools.ResearchArgs(ticker="TEST", lens="fundamentals", limit=1, cursor=1)
    )
    assert page2["status"] == "ok"
    assert AS_OF in page1["sources"][0]["as_of"]


def test_derived_cache_enforces_real_byte_cap_and_evicts_with_backing_artifact(tmp_path):
    store = ArtifactStore(tmp_path)
    huge_summary = "S" * 10_000
    stored = [
        store.immutable_artifacts.put_json(
            key=tools.FUNDAMENTALS,
            payload={
                "rows": [{"ticker": "TEST", "name": "Test Co", "business_summary": huge_summary}]
            },
        ),
        store.immutable_artifacts.put_json(
            key=tools.COVERAGE,
            payload=build_coverage_payload(
                {
                    "fundamentals": (
                        {
                            "rows": [
                                {
                                    "ticker": "TEST",
                                    "name": "Test Co",
                                    "business_summary": huge_summary,
                                }
                            ]
                        },
                        AS_OF,
                    )
                }
            ),
            kind="research-coverage",
            producer_version="research-coverage-v1",
        ),
    ]
    store.publish_typed(scope="research", source="cache-cap", artifacts=stored)

    tiny_deps = AssistantDepsFactory(store, turn_cache_bytes=128).for_run("research")
    cache = turn_cache(tiny_deps.store)
    assert cache is not None

    first = tools.read_research_lens(
        _ctx(tiny_deps), tools.ResearchArgs(ticker="TEST", lens="fundamentals")
    )
    assert first["status"] == "ok"
    stats_after_first = cache.stats()
    assert stats_after_first.current_bytes <= 128
    assert stats_after_first.skipped_oversized >= 2
    reads_after_first = stats_after_first.physical_reads

    second = tools.read_research_lens(
        _ctx(tiny_deps), tools.ResearchArgs(ticker="TEST", lens="fundamentals")
    )
    assert second["status"] == "ok"
    stats_after_second = cache.stats()
    assert stats_after_second.physical_reads > reads_after_first
    assert stats_after_second.current_bytes <= 128

    recomputes = {"count": 0}

    def oversized_derived():
        recomputes["count"] += 1
        return {"blob": "B" * 10_000}

    assert cache.derived("oversized-probe", oversized_derived)["blob"] == "B" * 10_000
    assert cache.derived("oversized-probe", oversized_derived)["blob"] == "B" * 10_000
    assert recomputes["count"] == 2
    assert cache.stats().current_bytes <= 128

    class SmallStore:
        def __init__(self):
            self.calls = 0

        def read_json(self, run_id: str, key: str) -> dict:
            self.calls += 1
            return {"rows": [{"ticker": key, "v": "x" * 80}]}

        def read_text(self, run_id: str, key: str) -> str:
            self.calls += 1
            return "z" * 240

    backing = SmallStore()
    coupled = TurnSnapshotCache(backing, max_bytes=320)
    raw_a = coupled.read_json("r1", "a")
    derived_builds = {"count": 0}

    def build_idx():
        derived_builds["count"] += 1
        return {raw_a["rows"][0]["ticker"]: 0}

    assert coupled.derived("idx-a", build_idx, depends_on=(("json", "r1", "a"),)) == {"a": 0}
    assert coupled.derived("idx-a", build_idx, depends_on=(("json", "r1", "a"),)) == {"a": 0}
    assert derived_builds["count"] == 1
    assert coupled.stats().current_bytes <= 320

    coupled.read_text("r1", "evictor")
    assert coupled.stats().evictions >= 2
    assert coupled.stats().current_bytes <= 320

    assert coupled.derived("idx-a", build_idx, depends_on=(("json", "r1", "a"),)) == {"a": 0}
    assert derived_builds["count"] == 2

    cal_store = ArtifactStore(tmp_path / "cal_cap")
    publish_fixture(cal_store)
    cal_deps = AssistantDepsFactory(cal_store, turn_cache_bytes=2048).for_run("overview")
    cal_cache = turn_cache(cal_deps.store)
    assert cal_cache is not None
    cal_args = events.EventArgs(scope="invest", start="2026-01-01", end="2026-03-01", limit=10)
    cal_first = events.event_data(cal_deps, cal_args, upcoming=True)
    assert cal_first["status"] in {"ok", "partial"}
    assert cal_cache.stats().current_bytes <= 2048
    cal_reads_1 = cal_cache.stats().physical_reads
    events.event_data(cal_deps, cal_args, upcoming=True)
    assert cal_cache.stats().physical_reads > cal_reads_1
    assert cal_cache.stats().current_bytes <= 2048


def test_switching_scope_or_ticker_clears_dependent_decision_filters(tmp_path):
    store = ArtifactStore(tmp_path)
    stored = [
        store.immutable_artifacts.put_json(
            key=tools.DECISIONS,
            payload={
                "accounts": {
                    "A": {
                        "status": "available",
                        "as_of": AS_OF,
                        "decisions": [
                            {
                                "date": "2026-01-10",
                                "ticker": "TEST",
                                "side": "buy",
                                "listing": "TEST",
                                "effect_horizon_gbp": 25.0,
                                "horizon_complete": True,
                            },
                            {
                                "date": "2026-01-22",
                                "ticker": "OTHER",
                                "side": "sell",
                                "listing": "OTHER",
                                "effect_horizon_gbp": 40.0,
                                "horizon_complete": True,
                            },
                        ],
                    },
                    "B": {
                        "status": "available",
                        "as_of": AS_OF,
                        "decisions": [
                            {
                                "date": "2026-01-10",
                                "ticker": "TEST",
                                "side": "buy",
                                "listing": "TEST",
                                "effect_horizon_gbp": -99.0,
                                "horizon_complete": True,
                            },
                            {
                                "date": "2026-01-18",
                                "ticker": "ISAONLY",
                                "side": "sell",
                                "listing": "ISAONLY",
                                "effect_horizon_gbp": 75.0,
                                "horizon_complete": True,
                            },
                        ],
                    },
                }
            },
        )
    ]
    manifest = store.publish_typed(scope="all", source="decision-binding", artifacts=stored)
    review_ctx = ChatContext(
        page="review",
        snapshotId=manifest.run_id,
        scope="invest",
        ticker="TEST",
        horizon="20_sessions",
        observation=ChatObservation(
            kind="decision",
            date="2026-01-10",
            side="buy",
            ordinal=0,
        ),
    )
    bindings, meta = _page_context_bindings(review_ctx)
    deps = replace(
        AssistantDepsFactory(store, tool_profile="tuned").for_run("review"),
        page_bindings=bindings,
        page_binding_meta=meta,
    )
    toolset = tools.RoleToolset(tools.build_assistant_toolset())
    ctx = _ctx(deps)
    exposed = asyncio.run(toolset.get_tools(ctx))
    review_tool = exposed["decision_timing_and_habits"]

    parsed_default = review_tool.args_validator.validate_python({})
    assert parsed_default["args"].scope == "invest"
    assert parsed_default["args"].ticker == "TEST"
    assert parsed_default["args"].decision_date == "2026-01-10"
    assert parsed_default["args"].side == "buy"
    assert parsed_default["args"].ordinal == 0

    parsed_isa = review_tool.args_validator.validate_python({"scope": "isa"})
    assert parsed_isa["args"].scope == "isa"
    assert parsed_isa["args"].ticker is None
    assert parsed_isa["args"].decision_date is None
    assert parsed_isa["args"].side is None
    assert parsed_isa["args"].ordinal is None
    isa_result = asyncio.run(
        toolset.call_tool("decision_timing_and_habits", parsed_isa, ctx, review_tool)
    )
    assert isa_result["status"] in {"ok", "partial"}
    assert {row["ticker"] for row in isa_result["data"]["items"]} == {"TEST", "ISAONLY"}

    parsed_other = review_tool.args_validator.validate_python({"ticker": "OTHER"})
    assert parsed_other["args"].scope == "invest"
    assert parsed_other["args"].ticker == "OTHER"
    assert parsed_other["args"].decision_date is None
    assert parsed_other["args"].side is None
    assert parsed_other["args"].ordinal is None
    other_result = asyncio.run(
        toolset.call_tool("decision_timing_and_habits", parsed_other, ctx, review_tool)
    )
    assert [row["ticker"] for row in other_result["data"]["items"]] == ["OTHER"]

    parsed_new_trade = review_tool.args_validator.validate_python(
        {"decision_date": "2026-01-20", "side": "sell"}
    )
    assert parsed_new_trade["args"].decision_date == "2026-01-20"
    assert parsed_new_trade["args"].side == "sell"
    assert parsed_new_trade["args"].ordinal is None

    with pytest.raises(ValueError, match="focused decision"):
        review_tool.args_validator.validate_python({"decision_date": "2026-01-20"})


def test_cross_page_unlock_prepares_authorized_page_tools_sources_and_missing_context(tmp_path):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)
    toolset = tools.RoleToolset(tools.build_assistant_toolset())
    factory = AssistantDepsFactory(
        store,
        bind_page_sources=_page_sources,
        tool_profile="tuned",
    )
    deps = factory.for_run("overview")
    assert deps.page_sources is None
    initial = asyncio.run(toolset.get_tools(_ctx(deps)))
    assert "market_sector" not in initial
    assert "global_map" not in initial
    assert tools.CROSS_PAGE_TOOL in initial

    unlock_res = tools.enable_page_tools(_ctx(deps), tools.CrossPageArgs(page="sectors"))
    assert unlock_res["status"] == "ok"
    assert "market_sector" in unlock_res["data"]["unlocked_tools"]
    assert "global_map" in unlock_res["data"]["unlocked_tools"]
    assert "sector_headline" in unlock_res["data"]["unlocked_tools"]
    assert "observed" in unlock_res["data"]["missing_selection_context"]["global_map"]
    assert "sector" in unlock_res["data"]["missing_selection_context"]["market_sector"]
    assert deps.resolved_page_sources() is not None

    after_unlock = asyncio.run(toolset.get_tools(_ctx(deps)))
    assert "market_sector" in after_unlock
    assert "global_map" in after_unlock
    assert "sector_headline" in after_unlock

    global_map_tool = after_unlock["global_map"]
    with pytest.raises(ModelRetry, match="sectors page; missing context: observed"):
        global_map_tool.args_validator.validate_python({})

    valid_map_args = global_map_tool.args_validator.validate_python({"observed": AS_OF})
    valid_map_res = asyncio.run(
        toolset.call_tool("global_map", valid_map_args, _ctx(deps), global_map_tool)
    )
    assert valid_map_res["status"] == "ok"
    assert valid_map_res["data"]["markets"]

    stale_map_args = global_map_tool.args_validator.validate_python(
        {"observed": "2025-01-01T00:00:00+00:00"}
    )
    stale_map_res = asyncio.run(
        toolset.call_tool("global_map", stale_map_args, _ctx(deps), global_map_tool)
    )
    assert stale_map_res["status"] == "unavailable"
    assert stale_map_res["quality"]["error_category"] == "expired"

    restricted_deps = AssistantDepsFactory(
        store,
        allowed_scopes=frozenset({"invest"}),
        bind_page_sources=_page_sources,
        tool_profile="tuned",
    ).for_run("overview")
    tools.enable_page_tools(_ctx(restricted_deps), tools.CrossPageArgs(page="all"))
    restricted_tools = asyncio.run(toolset.get_tools(_ctx(restricted_deps)))
    assert "market_sector" in restricted_tools
    assert "global_map" in restricted_tools
    assert "sector_headline" not in restricted_tools
    assert "selected_exposure" not in restricted_tools
    assert "exposure_benchmark" not in restricted_tools
    assert "update_issue" not in restricted_tools


def test_historical_news_dedupes_canonical_story_before_window_filter_and_clamps_extreme_dates(
    tmp_path,
):
    store = ArtifactStore(tmp_path)
    duplicate_url = "https://news.example.invalid/duplicate-story"
    feb_url_1 = "https://news.example.invalid/feb-story-1"
    feb_url_2 = "https://news.example.invalid/feb-story-2"
    stored = [
        store.immutable_artifacts.put_json(
            key=tools.BROKER,
            payload={
                "generated_at_utc": AS_OF,
                "accounts": {
                    "A": {
                        "fetched_at": AS_OF,
                        "total_value_gbp": 1000.0,
                        "cash_gbp": 100.0,
                        "investments_value_gbp": 900.0,
                        "positions": [
                            {
                                "ticker": "TEST",
                                "broker_ticker": "TEST_US_EQ",
                                "quantity": 1,
                                "current_price": 100.0,
                                "price_currency": "USD",
                                "current_value_gbp": 900.0,
                                "total_cost_gbp": 800.0,
                                "unrealized_profit_loss_gbp": 100.0,
                                "fx_impact_gbp": 0.0,
                            }
                        ],
                    }
                },
            },
        ),
        store.immutable_artifacts.put_json(
            key=tools.ANALYST,
            payload={
                "rows": [{"ticker": "TEST", "exchange": "NYSE", "mic": "XNYS", "analyst": {}}]
            },
        ),
        store.immutable_artifacts.put_json(
            key=tools.EARNINGS,
            payload={
                "rows": [{"ticker": "TEST", "exchange": "NYSE", "mic": "XNYS", "calendar": {}}]
            },
        ),
        store.immutable_artifacts.put_json(
            key=tools.FUNDAMENTALS,
            payload={
                "rows": [
                    {
                        "ticker": "TEST",
                        "exchange": "NYSE",
                        "mic": "XNYS",
                        "metrics": {"fullExchangeName": "NYSE"},
                    }
                ]
            },
        ),
        store.immutable_artifacts.put_json(
            key=tools.FINANCIALS,
            payload={
                "rows": [{"ticker": "TEST", "exchange": "NYSE", "mic": "XNYS", "financials": {}}]
            },
        ),
        store.immutable_artifacts.put_json(
            key=NEWS_KEY,
            payload={
                "securities": {
                    "TEST": {
                        "as_of": AS_OF,
                        "exchange": "NYSE",
                        "mic": "XNYS",
                        "items": [
                            {
                                "id": "dup-1",
                                "title": "Canonical January story",
                                "publisher": "Wire",
                                "url": duplicate_url,
                                "instant": "2026-01-15T10:00:00Z",
                            },
                            {
                                "id": "dup-1",
                                "title": "Canonical January story republished",
                                "publisher": "Wire",
                                "url": duplicate_url,
                                "instant": "2026-02-03T11:00:00Z",
                            },
                            {
                                "id": "feb-1",
                                "title": "February story one",
                                "publisher": "Wire",
                                "url": feb_url_1,
                                "instant": "2026-02-04T10:00:00Z",
                            },
                            {
                                "id": "feb-2",
                                "title": "February story two",
                                "publisher": "Wire",
                                "url": feb_url_2,
                                "instant": "2026-02-05T10:00:00Z",
                            },
                        ],
                    }
                }
            },
        ),
        store.immutable_artifacts.put_json(
            key=NEWS_STATUS_KEY,
            payload={"securities": {"TEST": {"as_of": AS_OF}}},
        ),
    ]
    store.publish_typed(scope="all", source="news-dedup", artifacts=stored)

    legacy_deps = AssistantDepsFactory(store, tool_profile="legacy").for_run("overview")
    tuned_deps = AssistantDepsFactory(store, tool_profile="tuned").for_run("overview")

    feb3_args = events.EventArgs(scope="invest", start="2026-02-03", end="2026-02-03", limit=10)
    legacy_feb3 = events.event_data(legacy_deps, feb3_args, upcoming=False)
    tuned_feb3 = events.event_data(tuned_deps, feb3_args, upcoming=False)
    assert tuned_feb3["data"]["items"] == []
    assert tuned_feb3 == legacy_feb3

    for cursor in (0, 1):
        page_args = events.EventArgs(
            scope="invest", start="2026-02-01", end="2026-02-10", limit=1, cursor=cursor
        )
        assert events.event_data(tuned_deps, page_args, upcoming=False) == events.event_data(
            legacy_deps, page_args, upcoming=False
        )

    for boundary in ("0001-01-02", "9999-12-30"):
        for upcoming in (False, True):
            boundary_args = events.EventArgs(scope="invest", start=boundary, end=boundary, limit=10)
            legacy_edge = events.event_data(legacy_deps, boundary_args, upcoming=upcoming)
            tuned_edge = events.event_data(tuned_deps, boundary_args, upcoming=upcoming)
            assert tuned_edge["data"] == legacy_edge["data"]
            assert tuned_edge["evidence_id"] == legacy_edge["evidence_id"]


def test_research_discovery_and_explicit_read_share_per_dataset_alias_and_venue_checks(tmp_path):
    store = ArtifactStore(tmp_path / "same_venue")
    analyst_payload = {
        "rows": [
            {
                "ticker": "TEST.L",
                "exchange": "LSE",
                "mic": "XLON",
                "analyst": {"asOf": AS_OF, "priceTargets": {"mean": 120.0}},
            }
        ]
    }
    fundamentals_payload = {
        "rows": [
            {
                "ticker": "TEST",
                "exchange": "LSE",
                "mic": "XLON",
                "currency": "GBP",
                "name": "London Legacy Alias Corp",
                "sector": "Industrials",
                "metrics": {"fullExchangeName": "LSE", "currency": "GBP"},
            }
        ]
    }
    stored = [
        store.immutable_artifacts.put_json(key=tools.ANALYST, payload=analyst_payload),
        store.immutable_artifacts.put_json(key=tools.FUNDAMENTALS, payload=fundamentals_payload),
        store.immutable_artifacts.put_json(
            key=tools.COVERAGE,
            payload=build_coverage_payload(
                {
                    "analyst": (analyst_payload, AS_OF),
                    "fundamentals": (fundamentals_payload, AS_OF),
                }
            ),
            kind="research-coverage",
            producer_version="research-coverage-v1",
        ),
    ]
    store.publish_typed(scope="research", source="alias-parity", artifacts=stored)

    london_pin = PinnedListing(
        requested="TEST.L",
        route="TEST.L",
        ticker="TEST",
        claims=(
            VenueClaim("symbol", "TEST.L", "TEST.L"),
            VenueClaim("mic", "XLON", "TEST.L"),
            VenueClaim("mic", "XLON", "TEST"),
        ),
        aliases=("TEST",),
    )

    legacy_deps = replace(
        AssistantDepsFactory(store, tool_profile="legacy").for_run("research"),
        pin_listing=lambda _t, _m: london_pin,
    )
    tuned_deps = replace(
        AssistantDepsFactory(store, tool_profile="tuned").for_run("research"),
        pin_listing=lambda _t, _m: london_pin,
    )

    legacy_disc = tools.read_research_lens(_ctx(legacy_deps), tools.ResearchArgs(ticker="TEST.L"))
    tuned_disc = tools.read_research_lens(_ctx(tuned_deps), tools.ResearchArgs(ticker="TEST.L"))
    explicit_fund = tools.read_research_lens(
        _ctx(tuned_deps), tools.ResearchArgs(ticker="TEST.L", lens="fundamentals")
    )
    assert explicit_fund["status"] == "ok"
    assert tuned_disc["status"] == "ok"
    assert tuned_disc["data"]["available_lenses"] == legacy_disc["data"]["available_lenses"]
    assert "fundamentals" in tuned_disc["data"]["available_lenses"]
    assert "analyst" in tuned_disc["data"]["available_lenses"]

    conflict_store = ArtifactStore(tmp_path / "cross_venue")
    us_fundamentals = {
        "rows": [
            {
                "ticker": "TEST",
                "exchange": "NYSE",
                "mic": "XNYS",
                "currency": "USD",
                "name": "US Different Listing Corp",
                "metrics": {"fullExchangeName": "NYSE", "currency": "USD"},
            }
        ]
    }
    conflict_stored = [
        conflict_store.immutable_artifacts.put_json(key=tools.ANALYST, payload=analyst_payload),
        conflict_store.immutable_artifacts.put_json(
            key=tools.FUNDAMENTALS, payload=us_fundamentals
        ),
        conflict_store.immutable_artifacts.put_json(
            key=tools.COVERAGE,
            payload=build_coverage_payload(
                {
                    "analyst": (analyst_payload, AS_OF),
                    "fundamentals": (us_fundamentals, AS_OF),
                }
            ),
            kind="research-coverage",
            producer_version="research-coverage-v1",
        ),
    ]
    conflict_store.publish_typed(
        scope="research", source="venue-conflict", artifacts=conflict_stored
    )
    conflict_deps = replace(
        AssistantDepsFactory(conflict_store, tool_profile="tuned").for_run("research"),
        pin_listing=lambda _t, _m: london_pin,
    )
    conflict_disc = tools.read_research_lens(
        _ctx(conflict_deps), tools.ResearchArgs(ticker="TEST.L")
    )
    conflict_fund = tools.read_research_lens(
        _ctx(conflict_deps), tools.ResearchArgs(ticker="TEST.L", lens="fundamentals")
    )
    assert conflict_disc["data"]["available_lenses"] == ["analyst"]
    assert conflict_fund["status"] == "unavailable"


def test_chart_headline_propagates_expired_and_integrity_errors_without_masking_as_empty(
    tmp_path,
):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)

    evicted_deps = AssistantDepsFactory(
        store,
        index_history=lambda _index, _series: None,
    ).for_run("research")
    evicted_res = research_tools.research_headline(
        _ctx(evicted_deps),
        research_tools.HeadlineArgs(
            ticker="INDEX",
            date="2026-02-03",
            reference="https://news.example.invalid/story",
            index_id="sp500",
            published_series_id="0123456789abcdef0123",
            start="2026-01-27",
            end="2026-02-03",
        ),
    )
    assert evicted_res["status"] == "unavailable"
    assert evicted_res["quality"]["reason_code"] == "displayed_index_series_unavailable"
    assert evicted_res["quality"]["error_category"] == "expired"
    assert evicted_res["quality"]["error_code"] == "tool_selection_expired"

    ledger = ResearchLedger(store, WatchlistStore(tmp_path))
    mismatch_deps = AssistantDepsFactory(store, bind_price_series=ledger.bind_price_series).for_run(
        "research"
    )
    mismatch_res = research_tools.research_headline(
        _ctx(mismatch_deps),
        research_tools.HeadlineArgs(
            ticker="TEST",
            date="2026-02-03",
            reference="https://news.example.invalid/story",
            published_series_id="0123456789abcdef0123",
            start="2026-01-27",
            end="2026-02-03",
        ),
    )
    assert mismatch_res["status"] == "unavailable"
    assert mismatch_res["quality"]["reason_code"] == "displayed_price_series_mismatch"
    assert mismatch_res["quality"]["error_category"] == "expired"
    assert mismatch_res["quality"]["error_code"] == "tool_selection_expired"
    assert mismatch_res["sources"]

    for exc_cls in (ArtifactIntegrityError, SnapshotIntegrityError):

        def broken_price_series(_ticker, _manifest, *, limit=2000, _exc=exc_cls):
            raise _exc("corrupted price bars")

        corrupt_deps = replace(
            AssistantDepsFactory(store).for_run("research"),
            price_series=broken_price_series,
        )
        with pytest.raises(exc_cls):
            corrupt_deps.displayed_price_series("TEST", "0123456789abcdef0123")

        corrupt_res = research_tools.research_headline(
            _ctx(corrupt_deps),
            research_tools.HeadlineArgs(
                ticker="TEST",
                date="2026-02-03",
                reference="https://news.example.invalid/story",
                published_series_id="0123456789abcdef0123",
                start="2026-01-27",
                end="2026-02-03",
            ),
        )
        assert corrupt_res["status"] == "unavailable"
        assert corrupt_res["quality"]["error_category"] == "integrity"
        assert corrupt_res["quality"]["error_code"] == "tool_data_integrity_error"
        assert corrupt_res["sources"]


def test_fallback_integrity_receipts_preserve_scope_bindings_and_never_collide(tmp_path):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)
    inner = FunctionToolset()

    @inner.tool
    def failing_holdings(_ctx: tools.Context, args: tools.Scoped) -> tools.Json:
        raise ArtifactIntegrityError("corrupt holdings for " + args.scope)

    @inner.tool
    def failing_research(_ctx: tools.Context, args: tools.ResearchArgs) -> tools.Json:
        raise SnapshotIntegrityError("corrupt research for " + args.ticker)

    toolset = tools.RoleToolset(inner)
    deps = replace(
        AssistantDepsFactory(store, tool_profile="tuned").for_run("holdings"),
        page_bindings={"failing_holdings": {"scope": "invest"}},
    )
    ctx = _ctx(deps)
    exposed = asyncio.run(toolset.get_tools(ctx))

    h_tool = exposed["failing_holdings"]
    invest_args = h_tool.args_validator.validate_python({})
    isa_args = h_tool.args_validator.validate_python({"scope": "isa"})
    res_invest = asyncio.run(toolset.call_tool("failing_holdings", invest_args, ctx, h_tool))
    res_isa = asyncio.run(toolset.call_tool("failing_holdings", isa_args, ctx, h_tool))

    assert res_invest["scope"] == "invest"
    assert res_isa["scope"] == "isa"
    assert res_invest["evidence_id"] != res_isa["evidence_id"]
    assert res_invest["bound_arguments"]["scope"] == "invest"
    assert "bound_arguments" not in res_isa
    assert res_invest["quality"]["error_category"] == "integrity"

    r_tool = exposed["failing_research"]
    r1 = asyncio.run(
        toolset.call_tool(
            "failing_research",
            r_tool.args_validator.validate_python({"ticker": "TEST"}),
            ctx,
            r_tool,
        )
    )
    r2 = asyncio.run(
        toolset.call_tool(
            "failing_research",
            r_tool.args_validator.validate_python({"ticker": "OTHER"}),
            ctx,
            r_tool,
        )
    )
    assert r1["evidence_id"] != r2["evidence_id"]
    assert r1["scope"] == "workspace"


def test_legacy_arm_restores_baseline_schema_reading_order_and_visible_context(tmp_path):
    store = ArtifactStore(tmp_path / "read_order")
    analyst_payload = {"rows": [{"ticker": "TEST", "analyst": {"priceTargets": {"mean": 100.0}}}]}
    stored = [
        store.immutable_artifacts.put_json(key=tools.ANALYST, payload=analyst_payload),
        store.immutable_artifacts.put_json(
            key=tools.COVERAGE,
            payload={
                "rows": [
                    {
                        "ticker": "TEST",
                        "datasets": {"analyst": {"state": "missing", "reason": "upstream-404"}},
                    }
                ]
            },
            kind="research-coverage",
            producer_version="research-coverage-v1",
        ),
    ]
    store.publish_typed(scope="research", source="legacy-order", artifacts=stored)

    read_log: list[str] = []
    orig_read_json = store.read_json

    def traced_read_json(run_id: str, key: str) -> dict:
        read_log.append(key)
        return orig_read_json(run_id, key)

    store.read_json = traced_read_json

    tuned_deps = AssistantDepsFactory(store, tool_profile="tuned").for_run("research")
    read_log.clear()
    tuned_res = tools.read_research_lens(
        _ctx(tuned_deps), tools.ResearchArgs(ticker="TEST", lens="analyst")
    )
    assert tuned_res["status"] == "unavailable"
    assert tools.ANALYST not in read_log

    legacy_deps = AssistantDepsFactory(store, tool_profile="legacy").for_run("research")
    read_log.clear()
    legacy_res = tools.read_research_lens(
        _ctx(legacy_deps), tools.ResearchArgs(ticker="TEST", lens="analyst")
    )
    assert legacy_res["status"] == "unavailable"
    assert tools.ANALYST in read_log

    toolset = tools.RoleToolset(tools.build_assistant_toolset())
    legacy_tools = asyncio.run(toolset.get_tools(_ctx(legacy_deps)))
    tuned_tools = asyncio.run(toolset.get_tools(_ctx(tuned_deps)))
    assert (
        "discover"
        in tuned_tools["read_research_lens"].tool_def.parameters_json_schema["properties"]
    )
    assert (
        "discover"
        not in legacy_tools["read_research_lens"].tool_def.parameters_json_schema["properties"]
    )
    with pytest.raises(ModelRetry, match="discover"):
        legacy_tools["read_research_lens"].args_validator.validate_python(
            {"ticker": "TEST", "discover": True}
        )

    captured_instructions: dict[str, str] = {}
    for profile in ("legacy", "tuned"):
        db = SqliteDatabase(tmp_path / f"{profile}.db")
        conv_store = SqliteConversationStore(db)

        async def capture_model(messages, _info, *, _profile=profile):
            captured_instructions[_profile] = "\n".join(
                getattr(msg, "instructions", "") or "" for msg in messages
            )
            yield "ok [inference]"

        async def bind_model(_tier, *, _fn=capture_model):
            return BoundModel(FunctionModel(stream_function=_fn), ModelSettings())

        factory = AssistantDepsFactory(store, tool_profile=profile)
        service = AssistantService(
            agent=build_assistant_agent([tools.build_assistant_toolset()]),
            store=conv_store,
            bind_model=bind_model,
            deps_for_run=factory.for_run,
            clock=lambda: datetime(2026, 2, 3, 16, 0, tzinfo=UTC),
            tool_profile=profile,
        )
        app = FastAPI()
        app.state.settings = type("S", (), {"api_token": None})()
        app.state.assistant = service
        app.include_router(assistant_router)
        with TestClient(app) as client:
            resp = client.post(
                "/v1/assistant/chat",
                json={
                    "id": f"conv_{profile}",
                    "trigger": "submit-message",
                    "messages": [
                        {
                            "id": "u1",
                            "role": "user",
                            "parts": [{"type": "text", "text": "check"}],
                        }
                    ],
                    "context": {
                        "page": "research",
                        "ticker": "TEST",
                        "listing": "US:TEST",
                        "start": "2026-01-27",
                        "end": "2026-02-03",
                        "timezone": "Europe/London",
                    },
                },
            )
            assert resp.status_code == 200
        db.close()

    assert "US:TEST" in captured_instructions["tuned"]
    assert "2026-01-27 to 2026-02-03" in captured_instructions["tuned"]
    assert "US:TEST" not in captured_instructions["legacy"]
    assert "2026-01-27 to 2026-02-03" not in captured_instructions["legacy"]


def test_light_listing_falls_back_to_legacy_market_when_current_market_has_zero_rows(tmp_path):
    store = ArtifactStore(tmp_path)
    empty_market = {"technical": {"rows": []}}
    legacy_market = {
        "as_of": "2026-02-03",
        "rows": [{"t": "TEST", "ccy": "GBP", "mic": "XLON", "spot": 80.0}],
    }
    technical = {
        "as_of": "2026-02-03",
        "rows": [
            {
                "ticker": "TEST",
                "mic": "XNYS",
                "currency": "USD",
                "price": 100.0,
                "as_of": "2026-02-03",
            }
        ],
    }
    stored = [
        store.immutable_artifacts.put_json(
            key="research/market_snapshot.json", payload=empty_market
        ),
        store.immutable_artifacts.put_json(key="research/daily_market.json", payload=legacy_market),
        store.immutable_artifacts.put_json(key=tools.TECHNICAL, payload=technical),
        store.immutable_artifacts.put_json(
            key=tools.COVERAGE,
            payload=build_coverage_payload(
                {"technical": (technical, AS_OF)},
                market_payload=empty_market,
            ),
            kind="research-coverage",
            producer_version="research-coverage-v1",
        ),
    ]
    store.publish_typed(scope="research", source="dual-market-conflict", artifacts=stored)

    legacy_ledger = ResearchLedger(store, WatchlistStore(tmp_path))
    legacy_deps = AssistantDepsFactory(
        store,
        bind_price_series=legacy_ledger.bind_price_series,
        tool_profile="legacy",
    ).for_run("research")
    tuned_ledger = ResearchLedger(store, WatchlistStore(tmp_path))
    tuned_deps = AssistantDepsFactory(
        store,
        bind_price_series=tuned_ledger.bind_price_series,
        tool_profile="tuned",
    ).for_run("research")

    legacy_read = tools.read_research_lens(
        _ctx(legacy_deps), tools.ResearchArgs(ticker="TEST", lens="technical")
    )
    tuned_read = tools.read_research_lens(
        _ctx(tuned_deps), tools.ResearchArgs(ticker="TEST", lens="technical")
    )
    tuned_disc = tools.read_research_lens(_ctx(tuned_deps), tools.ResearchArgs(ticker="TEST"))

    assert legacy_read["status"] == "unavailable"
    assert legacy_read["quality"]["reason_code"] == "listing_calendar_unavailable"
    assert tuned_read["status"] == "unavailable"
    assert tuned_read["quality"]["reason_code"] == "listing_calendar_unavailable"
    assert tuned_disc["status"] == "unavailable"
    assert tuned_disc["quality"]["reason_code"] == "listing_calendar_unavailable"

    fallback_coverage = build_coverage_payload(
        {"technical": (technical, AS_OF)},
        market_payload=empty_market,
        legacy_market_payload=legacy_market,
    )
    assert any(
        stub.get("ticker") == "TEST" and stub.get("mic") == "XLON"
        for stub in fallback_coverage["listingSources"]["market"]
    )


def test_light_listing_index_is_reused_with_candidate_specific_fallback(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path)
    technical = {"rows": [{"ticker": t, "mic": "XNYS"} for t in ("TEST", "OTHER", "ALIAS.L")]}
    coverage = build_coverage_payload({"technical": (technical, AS_OF)})
    for row in coverage["rows"]:
        if row["ticker"] != "TEST":
            row["datasetVenues"].pop("technical")
    publish_fixture(store, extra_artifacts={tools.COVERAGE: coverage, tools.TECHNICAL: technical})
    ledger = ResearchLedger(store, WatchlistStore(tmp_path))
    factory = AssistantDepsFactory(store, bind_price_series=ledger.bind_price_series)
    deps = factory.for_run()
    with_build = ledger._light_listing_index
    builds = []

    def build(*args, **kwargs):
        builds.append(1)
        return with_build(*args, **kwargs)

    monkeypatch.setattr(ledger, "_light_listing_index", build)
    assert (
        ledger._light_listing_sources(deps.manifest, store=deps.store, symbols=("OTHER",)) is None
    )
    assert (
        ledger._light_listing_sources(deps.manifest, store=deps.store, symbols=("ALIAS",)) is None
    )
    light = deps.selected_listing("TEST", light=True)
    assert light.same_listing(deps.selected_listing("TEST"))
    assert builds == [1]
    assert factory.for_run().selected_listing("TEST", light=True).same_listing(light)
    assert builds == [1, 1]


def test_partial_nested_venue_conflict_keeps_retained_financials_in_discovery_and_read(tmp_path):
    store = ArtifactStore(tmp_path / "partial_retained")
    technical = {
        "as_of": "2026-02-03",
        "rows": [
            {
                "ticker": "TEST",
                "mic": "XNYS",
                "currency": "USD",
                "price": 100.0,
                "as_of": "2026-02-03",
            }
        ],
    }
    financials = {
        "rows": [
            {
                "ticker": "TEST",
                "mic": "XNYS",
                "financials": {
                    "revenue": 123,
                    "evidence": {
                        "mic": "XLON",
                        "filings": [{"date": "2026-01-10", "id": "uk-filing-1"}],
                    },
                },
                "trailingPeHistory": [{"date": "2026-01-31", "value": 23}],
            }
        ]
    }
    stored = [
        store.immutable_artifacts.put_json(key=tools.TECHNICAL, payload=technical),
        store.immutable_artifacts.put_json(key=tools.FINANCIALS, payload=financials),
        store.immutable_artifacts.put_json(
            key=tools.COVERAGE,
            payload=build_coverage_payload(
                {"technical": (technical, AS_OF), "financials": (financials, AS_OF)}
            ),
            kind="research-coverage",
            producer_version="research-coverage-v1",
        ),
    ]
    store.publish_typed(scope="research", source="partial-financials", artifacts=stored)

    legacy_ledger = ResearchLedger(store, WatchlistStore(tmp_path / "partial_retained"))
    legacy_deps = AssistantDepsFactory(
        store, bind_price_series=legacy_ledger.bind_price_series, tool_profile="legacy"
    ).for_run("research")
    tuned_ledger = ResearchLedger(store, WatchlistStore(tmp_path / "partial_retained"))
    tuned_deps = AssistantDepsFactory(
        store, bind_price_series=tuned_ledger.bind_price_series, tool_profile="tuned"
    ).for_run("research")

    legacy_disc = tools.read_research_lens(_ctx(legacy_deps), tools.ResearchArgs(ticker="TEST"))
    tuned_disc = tools.read_research_lens(_ctx(tuned_deps), tools.ResearchArgs(ticker="TEST"))
    assert legacy_disc["status"] == "ok"
    assert tuned_disc["status"] == "ok"
    assert "fundamentals" in legacy_disc["data"]["available_lenses"]
    assert tuned_disc["data"]["available_lenses"] == legacy_disc["data"]["available_lenses"]
    fin_ref = next(a for a in tuned_deps.manifest.artifacts if a.key == tools.FINANCIALS)
    fin_source_id = tools._short_id("src_", [fin_ref.key, fin_ref.sha256])
    assert any(src["source_id"] == fin_source_id for src in tuned_disc["sources"])

    legacy_fund = tools.read_research_lens(
        _ctx(legacy_deps), tools.ResearchArgs(ticker="TEST", lens="fundamentals")
    )
    tuned_fund = tools.read_research_lens(
        _ctx(tuned_deps), tools.ResearchArgs(ticker="TEST", lens="fundamentals")
    )
    assert legacy_fund["status"] == "ok"
    assert tuned_fund["status"] == "ok"
    assert tuned_fund["data"]["items"] == legacy_fund["data"]["items"]
    by_path = {item["path"]: item["value"] for item in tuned_fund["data"]["items"]}
    assert by_path["/financials"] == {"revenue": 123, "evidence": {}}
    assert by_path["/trailingPeHistory"] == [{"date": "2026-01-31", "value": 23}]

    emptied_store = ArtifactStore(tmp_path / "partial_emptied")
    emptied_financials = {
        "rows": [
            {
                "ticker": "TEST",
                "mic": "XNYS",
                "financials": {"mic": "XLON", "revenue": 999},
            }
        ]
    }
    emptied_stored = [
        emptied_store.immutable_artifacts.put_json(key=tools.TECHNICAL, payload=technical),
        emptied_store.immutable_artifacts.put_json(
            key=tools.FINANCIALS, payload=emptied_financials
        ),
        emptied_store.immutable_artifacts.put_json(
            key=tools.COVERAGE,
            payload=build_coverage_payload(
                {"technical": (technical, AS_OF), "financials": (emptied_financials, AS_OF)}
            ),
            kind="research-coverage",
            producer_version="research-coverage-v1",
        ),
    ]
    emptied_store.publish_typed(
        scope="research", source="emptied-financials", artifacts=emptied_stored
    )

    emptied_ledger = ResearchLedger(emptied_store, WatchlistStore(tmp_path / "partial_emptied"))
    emptied_legacy = AssistantDepsFactory(
        emptied_store, bind_price_series=emptied_ledger.bind_price_series, tool_profile="legacy"
    ).for_run("research")
    emptied_tuned = AssistantDepsFactory(
        emptied_store, bind_price_series=emptied_ledger.bind_price_series, tool_profile="tuned"
    ).for_run("research")
    e_legacy_disc = tools.read_research_lens(
        _ctx(emptied_legacy), tools.ResearchArgs(ticker="TEST")
    )
    e_tuned_disc = tools.read_research_lens(_ctx(emptied_tuned), tools.ResearchArgs(ticker="TEST"))
    assert "fundamentals" not in e_legacy_disc["data"]["available_lenses"]
    assert e_tuned_disc["data"]["available_lenses"] == e_legacy_disc["data"]["available_lenses"]
    e_tuned_read = tools.read_research_lens(
        _ctx(emptied_tuned), tools.ResearchArgs(ticker="TEST", lens="fundamentals")
    )
    assert e_tuned_read["status"] == "unavailable"


def test_legacy_clock_only_coverage_verifies_fields_or_marks_unverified_candidates(tmp_path):
    small_store = ArtifactStore(tmp_path / "legacy_v1_small")
    fundamentals_metrics_only = {
        "rows": [{"ticker": "TEST", "metrics": {"trailingPE": 15.0, "currency": "USD"}}]
    }
    clock_only_coverage = {
        "rows": [
            {
                "ticker": "TEST",
                "datasets": {
                    "fundamentals": {"state": "available", "asOf": "2026-02-03"},
                },
            }
        ]
    }
    small_stored = [
        small_store.immutable_artifacts.put_json(
            key=tools.FUNDAMENTALS, payload=fundamentals_metrics_only
        ),
        small_store.immutable_artifacts.put_json(
            key=tools.COVERAGE,
            payload=clock_only_coverage,
            kind="research-coverage",
            producer_version="research-coverage-v1",
        ),
    ]
    small_store.publish_typed(scope="research", source="legacy-v1-small", artifacts=small_stored)

    legacy_deps = AssistantDepsFactory(small_store, tool_profile="legacy").for_run("research")
    tuned_deps = AssistantDepsFactory(small_store, tool_profile="tuned").for_run("research")
    legacy_disc = tools.read_research_lens(_ctx(legacy_deps), tools.ResearchArgs(ticker="TEST"))
    tuned_disc = tools.read_research_lens(_ctx(tuned_deps), tools.ResearchArgs(ticker="TEST"))
    assert legacy_disc["data"]["available_lenses"] == ["fundamentals"]
    assert tuned_disc["status"] == "ok"
    assert tuned_disc["data"]["available_lenses"] == ["fundamentals"]
    assert "overview" not in tuned_disc["data"]["available_lenses"]
    overview_read = tools.read_research_lens(
        _ctx(tuned_deps), tools.ResearchArgs(ticker="TEST", lens="overview")
    )
    assert overview_read["status"] == "unavailable"
    fund_read = tools.read_research_lens(
        _ctx(tuned_deps), tools.ResearchArgs(ticker="TEST", lens="fundamentals")
    )
    assert fund_read["status"] == "ok"

    large_store = ArtifactStore(tmp_path / "legacy_v1_large")
    large_fundamentals = {
        "rows": [
            {"ticker": "TEST", "metrics": {"trailingPE": 15.0}},
            {
                "ticker": "BULK",
                "business_summary": "X" * (tools._SMALL_UNINDEXED_RESEARCH_BYTES + 1024),
            },
        ]
    }
    large_stored = [
        large_store.immutable_artifacts.put_json(
            key=tools.FUNDAMENTALS, payload=large_fundamentals
        ),
        large_store.immutable_artifacts.put_json(
            key=tools.COVERAGE,
            payload=clock_only_coverage,
            kind="research-coverage",
            producer_version="research-coverage-v1",
        ),
    ]
    large_store.publish_typed(scope="research", source="legacy-v1-large", artifacts=large_stored)
    large_tuned_deps = AssistantDepsFactory(large_store, tool_profile="tuned").for_run("research")
    large_disc = tools.read_research_lens(_ctx(large_tuned_deps), tools.ResearchArgs(ticker="TEST"))
    assert large_disc["status"] == "partial"
    assert "overview" not in large_disc["data"]["available_lenses"]
    assert large_disc["data"]["available_lenses"] == []
    assert "fundamentals" in large_disc["data"]["candidate_lenses"]
    assert "overview" in large_disc["data"]["candidate_lenses"]
    assert "research_index_unavailable" in large_disc["quality"]["issues"]


def test_switching_index_or_ticker_clears_stale_chart_defaults_and_preserves_explicit_args(
    tmp_path,
):
    spy_series = "aaaaaaaaaaaaaaaaaaaa"
    qqq_series = "bbbbbbbbbbbbbbbbbbbb"
    aapl_series = "cccccccccccccccccccc"

    spy_ctx = ChatContext(
        page="research",
        ticker="SPY",
        indexId="sp500",
        publishedSeriesId=spy_series,
        start="2026-01-01",
        end="2026-02-03",
    )
    spy_bindings, spy_meta = _page_context_bindings(spy_ctx)
    merged_from_spy, applied_from_spy = bind_page_defaults(
        {"index_id": "nasdaq100", "published_series_id": qqq_series},
        spy_bindings["research_position"],
        research_tools.PositionArgs,
        page_meta=spy_meta,
    )
    assert "ticker" not in merged_from_spy
    assert merged_from_spy == {"index_id": "nasdaq100", "published_series_id": qqq_series}
    assert applied_from_spy == {}

    aapl_ctx = ChatContext(
        page="research",
        ticker="AAPL",
        listing="US:AAPL",
        publishedSeriesId=aapl_series,
        start="2026-01-01",
        end="2026-02-03",
    )
    aapl_bindings, aapl_meta = _page_context_bindings(aapl_ctx)
    merged_from_stock, applied_from_stock = bind_page_defaults(
        {"index_id": "nasdaq100", "published_series_id": qqq_series},
        aapl_bindings["price_key_moments"],
        insights.MomentsArgs,
        page_meta=aapl_meta,
    )
    assert "ticker" not in merged_from_stock
    assert "start" not in merged_from_stock
    assert "end" not in merged_from_stock
    assert merged_from_stock == {"index_id": "nasdaq100", "published_series_id": qqq_series}
    assert applied_from_stock == {}

    merged_with_explicit, _ = bind_page_defaults(
        {
            "index_id": "nasdaq100",
            "published_series_id": qqq_series,
            "ticker": "QQQ",
            "start": "2026-01-15",
            "end": "2026-01-31",
        },
        aapl_bindings["price_key_moments"],
        insights.MomentsArgs,
        page_meta=aapl_meta,
    )
    assert merged_with_explicit == {
        "index_id": "nasdaq100",
        "published_series_id": qqq_series,
        "ticker": "QQQ",
        "start": "2026-01-15",
        "end": "2026-01-31",
    }

    unnamed_index_ctx = ChatContext(
        page="research",
        indexId="sp500",
        publishedSeriesId=spy_series,
        start="2026-01-01",
        end="2026-02-03",
    )
    unnamed_bindings, unnamed_meta = _page_context_bindings(unnamed_index_ctx)
    merged_stock_headline, _ = bind_page_defaults(
        {"ticker": "AAPL", "date": "2026-01-20", "reference": "story-1"},
        unnamed_bindings["research_headline"],
        research_tools.HeadlineArgs,
        page_meta=unnamed_meta,
    )
    assert merged_stock_headline == {"ticker": "AAPL", "date": "2026-01-20", "reference": "story-1"}

    store = ArtifactStore(tmp_path)
    publish_fixture(store)
    qqq_history = IndexHistory(
        published_series_id=qqq_series,
        index=IndexIdentity(
            id="nasdaq100",
            scope="global",
            name="Nasdaq 100",
            name_zh="纳斯达克 100",
            compiler="Nasdaq",
            compiler_id="NDX",
            symbol="QQQ",
            currency="USD",
            calendar="XNYS",
            basis="price",
            kind="etf-price",
            history_years=5,
            ranges=["1M", "1Y"],
            rights="provider-terms",
            aliases=["QQQ"],
            source="synthetic",
        ),
        range="1M",
        points=[
            IndexPoint(at=datetime(2026, 1, 15, 21, 0, tzinfo=UTC), value=500.0),
            IndexPoint(at=datetime(2026, 1, 30, 21, 0, tzinfo=UTC), value=520.0),
        ],
        currency="USD",
        state="available",
        display_interval="1d",
    )

    def index_lookup(index_id: str, series_id: str) -> IndexHistory | None:
        if index_id == "nasdaq100" and series_id == qqq_series:
            return qqq_history
        return None

    toolset = tools.RoleToolset(tools.build_assistant_toolset())
    for bindings, meta in ((spy_bindings, spy_meta), (aapl_bindings, aapl_meta)):
        deps = replace(
            AssistantDepsFactory(store, index_history=index_lookup, tool_profile="tuned").for_run(
                "research"
            ),
            page_bindings=bindings,
            page_binding_meta=meta,
        )
        ctx = _ctx(deps)
        exposed = asyncio.run(toolset.get_tools(ctx))
        pos_tool = exposed["research_position"]
        with pytest.raises(ValidationError, match="ticker"):
            pos_tool.args_validator.validate_python(
                {"index_id": "nasdaq100", "published_series_id": qqq_series}
            )
        valid_args = pos_tool.args_validator.validate_python(
            {"index_id": "nasdaq100", "published_series_id": qqq_series, "ticker": "QQQ"}
        )
        res = asyncio.run(toolset.call_tool("research_position", valid_args, ctx, pos_tool))
        assert res["status"] == "ok"
        assert res["data"]["ticker"] == "QQQ"
        assert res["data"]["close"] == 520.0


def test_research_headline_citation_resolution_returns_404_for_empty_error_and_200_for_published_story(
    tmp_path,
):
    store = ArtifactStore(tmp_path)
    story = {
        "id": "article",
        "title": "Issuer publishes outlook",
        "publisher": "Example Wire",
        "date": DATES[2],
        "url": "https://example.invalid/outlook",
    }
    publish_fixture(
        store,
        extra_artifacts={
            NEWS_KEY: {"securities": {"TEST": {"items": [story]}}},
        },
    )
    ledger = ResearchLedger(store, WatchlistStore(tmp_path))
    factory = AssistantDepsFactory(
        store,
        bind_price_series=ledger.bind_price_series,
        observed_prices=ledger.observed_prices,
        listing_markers=ledger.trade_markers,
        index_history=lambda _index, _series: None,
    )
    deps = factory.for_run("research")
    series = ledger.price_series("TEST", deps.manifest, limit=2000)
    assert series.published_series_id is not None

    expired_res = research_tools.research_headline(
        _ctx(deps),
        research_tools.HeadlineArgs(
            ticker="INDEX",
            date=DATES[2],
            reference=story["id"],
            index_id="sp500",
            published_series_id="0123456789abcdef0123",
            start=DATES[0],
            end=DATES[-1],
        ),
    )
    assert expired_res["status"] == "unavailable"
    assert expired_res["data"] is None
    assert expired_res["quality"]["error_category"] == "expired"
    assert expired_res["quality"]["error_code"] == "tool_selection_expired"

    published_res = research_tools.research_headline(
        _ctx(deps),
        research_tools.HeadlineArgs(
            ticker="TEST",
            date=DATES[2],
            reference=story["id"],
            published_series_id=series.published_series_id,
            start=DATES[0],
            end=DATES[-1],
        ),
    )
    assert published_res["status"] == "ok"
    assert published_res["data"]["title"] == story["title"]

    app = FastAPI()
    app.include_router(research_router)
    app.state.store = store
    app.state.research = ledger
    app.state.assistant = SimpleNamespace(deps_for_run=factory.for_run)
    with TestClient(app) as client:
        error_resp = client.get(
            "/v1/research/INDEX/citation",
            params={
                "tool": "research_headline",
                "snapshotId": expired_res["snapshot_id"],
                "evidenceId": expired_res["evidence_id"],
                "series": "0123456789abcdef0123",
                "index": "sp500",
                "date": DATES[2],
                "start": DATES[0],
                "end": DATES[-1],
                "reference": story["id"],
            },
        )
        assert error_resp.status_code == 404
        assert error_resp.json()["detail"] == "cited-research-unavailable"

        ok_resp = client.get(
            "/v1/research/TEST/citation",
            params={
                "tool": "research_headline",
                "snapshotId": published_res["snapshot_id"],
                "evidenceId": published_res["evidence_id"],
                "series": series.published_series_id,
                "date": DATES[2],
                "start": DATES[0],
                "end": DATES[-1],
                "reference": story["id"],
            },
        )
        assert ok_resp.status_code == 200
        body = ok_resp.json()
        assert body["output"]["evidence_id"] == published_res["evidence_id"]
        assert body["output"]["data"]["title"] == story["title"]


@pytest.mark.parametrize("exc_cls", [ArtifactIntegrityError, SnapshotIntegrityError])
def test_partial_source_integrity_failure_preserves_trusted_data_and_reports_failed_source(
    tmp_path, exc_cls
):
    store = ArtifactStore(tmp_path / exc_cls.__name__)
    fundamentals = {
        "rows": [
            {
                "ticker": "TEST",
                "mic": "XNYS",
                "name": "Synthetic Test Corp",
                "sector": "Technology",
                "metrics": {"trailingPE": 18.5, "currency": "USD"},
            }
        ]
    }
    financials = {
        "rows": [
            {
                "ticker": "TEST",
                "mic": "XNYS",
                "financials": {"revenue": 500},
                "trailingPeHistory": [{"date": "2026-01-31", "value": 18.5}],
            }
        ]
    }
    technical = {
        "as_of": "2026-02-03",
        "rows": [
            {
                "ticker": "TEST",
                "mic": "XNYS",
                "currency": "USD",
                "price": 100.0,
                "as_of": "2026-02-03",
            }
        ],
    }
    stored = [
        store.immutable_artifacts.put_json(key=tools.TECHNICAL, payload=technical),
        store.immutable_artifacts.put_json(key=tools.FUNDAMENTALS, payload=fundamentals),
        store.immutable_artifacts.put_json(key=tools.FINANCIALS, payload=financials),
        store.immutable_artifacts.put_json(
            key=tools.COVERAGE,
            payload=build_coverage_payload(
                {
                    "technical": (technical, AS_OF),
                    "fundamentals": (fundamentals, AS_OF),
                    "financials": (financials, AS_OF),
                }
            ),
            kind="research-coverage",
            producer_version="research-coverage-v1",
        ),
    ]
    store.publish_typed(scope="research", source="partial-integrity", artifacts=stored)

    orig_read_json = store.read_json

    def failing_financials(run_id: str, key: str) -> dict:
        if key == tools.FINANCIALS:
            raise exc_cls("corrupted financials payload")
        return orig_read_json(run_id, key)

    store.read_json = failing_financials

    ledger = ResearchLedger(store, WatchlistStore(tmp_path / exc_cls.__name__))
    deps = AssistantDepsFactory(
        store,
        bind_price_series=ledger.bind_price_series,
        tool_profile="tuned",
    ).for_run("research")
    res = tools.read_research_lens(
        _ctx(deps),
        tools.ResearchArgs(ticker="TEST", lens="fundamentals"),
    )
    assert res["status"] == "partial"
    by_path = {item["path"]: item["value"] for item in res["data"]["items"]}
    assert by_path["/name"] == "Synthetic Test Corp"
    assert by_path["/sector"] == "Technology"
    assert "artifact_integrity_error" in res["quality"]["issues"]
    assert res["quality"]["reason_code"] == "artifact_integrity_error"
    assert res["quality"]["error_category"] == "integrity"
    assert res["quality"]["error_code"] == "tool_data_integrity_error"
    assert res["quality"]["failed_sources"] == ["financials"]

    store.read_json = orig_read_json
    clean_store = ArtifactStore(tmp_path / (exc_cls.__name__ + "_stale"))
    stale_cov = build_coverage_payload({"fundamentals": (fundamentals, AS_OF)})
    stale_cov["rows"][0]["datasets"]["fundamentals"]["state"] = "stale"
    clean_store.publish_typed(
        scope="research",
        source="stale-partial",
        artifacts=[
            clean_store.immutable_artifacts.put_json(key=tools.FUNDAMENTALS, payload=fundamentals),
            clean_store.immutable_artifacts.put_json(
                key=tools.COVERAGE,
                payload=stale_cov,
                kind="research-coverage",
                producer_version="research-coverage-v1",
            ),
        ],
    )
    stale_deps = AssistantDepsFactory(clean_store, tool_profile="tuned").for_run("research")
    stale_res = tools.read_research_lens(
        _ctx(stale_deps),
        tools.ResearchArgs(ticker="TEST", lens="fundamentals"),
    )
    assert stale_res["status"] == "partial"
    assert "retained_research_row" in stale_res["quality"]["issues"]
    assert "error_category" not in stale_res["quality"]
    assert "error_code" not in stale_res["quality"]
    assert "failed_sources" not in stale_res["quality"]


@pytest.mark.parametrize("exc_cls", [ArtifactIntegrityError, SnapshotIntegrityError])
def test_daily_returns_names_only_the_corrupt_history_file(tmp_path, monkeypatch, exc_cls):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)
    corrupt = tools.HISTORY_KEYS[1]
    original_json = store.read_json
    original_text = store.read_text

    def read_json(run_id, key, *args, **kwargs):
        if key == corrupt:
            raise exc_cls("corrupt isa history")
        return original_json(run_id, key, *args, **kwargs)

    def read_text(run_id, key, *args, **kwargs):
        if key == corrupt:
            raise exc_cls("corrupt isa history")
        return original_text(run_id, key, *args, **kwargs)

    monkeypatch.setattr(store, "read_json", read_json)
    monkeypatch.setattr(store, "read_text", read_text)
    deps = AssistantDepsFactory(store).for_run("analytics")
    result = insights.daily_returns(_ctx(deps), insights.DailyArgs(scope="invest", range="3M"))
    assert result["quality"]["error_category"] == "integrity"
    assert result["quality"]["failed_sources"] == ["isa_daily_nav"]


def test_unattributed_history_integrity_error_names_no_source(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)

    def fail_series(*_args, **_kwargs):
        raise ArtifactIntegrityError("corrupt series outside the probed files")

    monkeypatch.setattr(insights, "nav_series", fail_series)
    deps = AssistantDepsFactory(store).for_run("analytics")
    result = insights.daily_returns(_ctx(deps), insights.DailyArgs(scope="invest", range="3M"))
    assert result["quality"]["error_category"] == "integrity"
    assert result["quality"]["error_code"] == "tool_data_integrity_error"
    assert "failed_sources" not in result["quality"]


def test_unread_account_history_is_never_named_after_an_unattributed_error(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)
    corrupt = tools.HISTORY_KEYS[1]
    original_text = store.read_text

    def read_text(run_id, key, *args, **kwargs):
        if key == corrupt:
            raise ArtifactIntegrityError("corrupt isa history")
        return original_text(run_id, key, *args, **kwargs)

    def fail_series(*_args, **_kwargs):
        raise ArtifactIntegrityError("corrupt series outside the read files")

    monkeypatch.setattr(store, "read_text", read_text)
    monkeypatch.setattr(insights, "nav_series", fail_series)
    deps = AssistantDepsFactory(store).for_run("analytics")
    result = insights.daily_returns(_ctx(deps), insights.DailyArgs(scope="invest", range="ALL"))
    assert result["quality"]["error_category"] == "integrity"
    assert "failed_sources" not in result["quality"]


def test_period_performance_does_not_name_unread_files_after_a_projection_error(
    tmp_path, monkeypatch
):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)

    def fail_history(*_args, **_kwargs):
        raise ArtifactIntegrityError("corrupt projection")

    monkeypatch.setattr(tools, "load_history", fail_history)
    deps = AssistantDepsFactory(store).for_run("analytics")
    result = tools.period_performance(_ctx(deps), tools.PeriodArgs(scope="invest", range="ALL"))
    assert result["quality"].get("error_category") == "integrity"
    assert result["quality"]["retryable"] is False
    assert result["quality"]["next_action"] == "continue_without"
    assert "failed_sources" not in result["quality"]


def test_mx2_classifications_and_scope_denial_retry_then_fail(tmp_path):
    store = ArtifactStore(tmp_path / "fund")
    publish_fixture(
        store,
        extra_artifacts={
            tools.FUNDAMENTALS: {
                "rows": [
                    {
                        "ticker": "TEST",
                        "currency": "USD",
                        "metrics": {
                            "quoteType": "ETF",
                            "fullExchangeName": "NYSE",
                            "exchangeTimezoneName": "America/New_York",
                            "regularMarketPrice": 30,
                        },
                    }
                ]
            }
        },
    )
    fund_deps = AssistantDepsFactory(store, tool_profile="legacy").for_run("research")
    fund_res = tools.read_valuation_evidence(
        _ctx(fund_deps), tools.ValuationArgs(ticker="TEST", listing="US:TEST")
    )
    assert fund_res["status"] == "not_applicable"
    assert fund_res["quality"]["reason_code"] == "equity_valuation_not_applicable_to_fund"
    assert fund_res["quality"]["error_category"] == "unsupported"
    assert fund_res["quality"]["error_code"] == "tool_operation_unsupported"
    assert fund_res["quality"]["retryable"] is False
    assert fund_res["quality"]["next_action"] == "continue_without"

    partial_res = tools.portfolio_overview(_ctx(fund_deps), tools.Scoped(scope="invest"))
    assert partial_res["status"] == "partial"
    assert "retryable" not in partial_res["quality"]
    assert "next_action" not in partial_res["quality"]

    ok_res = tools.enable_page_tools(_ctx(fund_deps), tools.CrossPageArgs(page="holdings"))
    assert ok_res["status"] == "ok"
    assert "retryable" not in ok_res["quality"]
    assert "next_action" not in ok_res["quality"]

    missing_res = tools.read_research_lens(
        _ctx(AssistantDepsFactory(store).for_run("research")),
        tools.ResearchArgs(ticker="UNKNOWN", lens="analyst"),
    )
    assert missing_res["status"] == "unavailable"
    assert missing_res["quality"]["error_category"] == "empty"
    assert missing_res["quality"]["error_code"] == "tool_data_empty"
    assert missing_res["quality"]["retryable"] is False
    assert missing_res["quality"]["next_action"] == "continue_without"

    toolset = tools.RoleToolset(tools.build_assistant_toolset())
    invest_deps = AssistantDepsFactory(store, allowed_scopes=frozenset({"invest"})).for_run(
        "overview"
    )
    overview_tool = asyncio.run(toolset.get_tools(_ctx(invest_deps)))["portfolio_overview"]
    bad_args = overview_tool.args_validator.validate_python({"scope": "isa"})

    with pytest.raises(ModelRetry) as retry_exc:
        asyncio.run(
            toolset.call_tool(
                "portfolio_overview",
                bad_args,
                _ctx(invest_deps, retry=0, max_retries=1),
                overview_tool,
            )
        )
    retry_body = json.loads(str(retry_exc.value.message))
    assert retry_body["error_code"] == "tool_scope_denied"
    assert retry_body["category"] == "denied"
    assert retry_body["retryable"] is True
    assert retry_body["next_action"] == "correct_arguments"
    assert retry_body["allowed_scopes"] == ["invest"]
    assert "account scope is not available" in retry_body["message"]

    with pytest.raises(ToolFailed) as fail_exc:
        asyncio.run(
            toolset.call_tool(
                "portfolio_overview",
                bad_args,
                _ctx(invest_deps, retry=1, max_retries=1),
                overview_tool,
            )
        )
    fail_body = json.loads(fail_exc.value.message)
    assert fail_body["error_code"] == "tool_scope_denied"
    assert fail_body["category"] == "denied"
    assert fail_body["retryable"] is False
    assert fail_body["next_action"] == "continue_without"

    no_scope_deps = AssistantDepsFactory(store, allowed_scopes=frozenset()).for_run("overview")
    with pytest.raises(ToolFailed) as immediate_fail:
        asyncio.run(
            toolset.call_tool(
                "portfolio_overview",
                bad_args,
                _ctx(no_scope_deps, retry=0, max_retries=1),
                overview_tool,
            )
        )
    immediate_body = json.loads(immediate_fail.value.message)
    assert immediate_body["error_code"] == "tool_scope_denied"
    assert immediate_body["retryable"] is False
    assert immediate_body["next_action"] == "continue_without"


def test_mx2_timeout_boundary_leaves_real_cancel_timeout_error_and_text_untouched(tmp_path):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)
    deps = AssistantDepsFactory(store).for_run("overview")
    registered = tools.build_assistant_toolset()
    assert registered.tools["portfolio_overview"].function_schema.is_async is True

    inner = FunctionToolset(timeout=0.5)
    worker_finished = threading.Event()

    @inner.tool(timeout=2.0)
    def raises_timeout(_ctx: tools.Context, _args: tools.Scoped) -> tools.Json:
        raise TimeoutError("ordinary internal timeout")

    @inner.tool(timeout=2.0)
    def raises_timeout_text(_ctx: tools.Context, _args: tools.Scoped) -> tools.Json:
        raise ModelRetry("Timed out talking to upstream service")

    async def check_async() -> None:
        loop = asyncio.get_running_loop()
        worker_started = asyncio.Event()

        def slow_sync(_ctx: tools.Context, args: tools.Scoped) -> tools.Json:
            loop.call_soon_threadsafe(worker_started.set)
            time.sleep(0.8)
            worker_finished.set()
            return {"status": "ok", "scope": args.scope}

        cancellable_inner = FunctionToolset()
        cancellable_inner.add_function(
            tools._async_tool(slow_sync),
            name="slow_sync",
            takes_ctx=True,
            timeout=2.0,
        )
        c_role = tools.RoleToolset(cancellable_inner)
        c_exposed = await c_role.get_tools(_ctx(deps))
        c_tool = c_exposed["slow_sync"]
        c_args = c_tool.args_validator.validate_python({"scope": "invest"})

        task = asyncio.create_task(
            c_role.call_tool("slow_sync", c_args, _ctx(deps, retry=0, max_retries=1), c_tool)
        )
        await asyncio.wait_for(worker_started.wait(), timeout=2.0)
        started_cancel = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.monotonic() - started_cancel < 0.3
        assert not worker_finished.is_set()

        t_role = tools.RoleToolset(inner)
        t_exposed = await t_role.get_tools(_ctx(deps))
        err_tool = t_exposed["raises_timeout"]
        err_args = err_tool.args_validator.validate_python({"scope": "invest"})
        with pytest.raises(TimeoutError, match="ordinary internal timeout"):
            await t_role.call_tool(
                "raises_timeout", err_args, _ctx(deps, retry=0, max_retries=1), err_tool
            )

        txt_tool = t_exposed["raises_timeout_text"]
        with pytest.raises(ModelRetry, match="Timed out talking"):
            await t_role.call_tool(
                "raises_timeout_text", err_args, _ctx(deps, retry=0, max_retries=1), txt_tool
            )
        with pytest.raises(ToolFailed) as txt_failed:
            await t_role.call_tool(
                "raises_timeout_text", err_args, _ctx(deps, retry=1, max_retries=1), txt_tool
            )
        assert json.loads(txt_failed.value.message)["error_code"] == "tool_execution_failed"

    asyncio.run(check_async())


def test_mx2_validation_capability_sanitizes_fields_and_exhausts_to_tool_failed(tmp_path):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)
    deps = AssistantDepsFactory(store).for_run("holdings")
    step = {"count": 0}
    seen_parts: list[object] = []

    def scripted(messages, _info):
        step["count"] += 1
        if step["count"] == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "list_holdings",
                        {"scope": "SECRET_RAW_VALUE", "extra_bad": 123},
                        tool_call_id="call_val_1",
                    )
                ]
            )
        seen_parts.extend(messages[-1].parts)
        if step["count"] == 2:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "list_holdings",
                        {"scope": "STILL_BAD_RAW_VALUE"},
                        tool_call_id="call_val_1",
                    )
                ]
            )
        return ModelResponse(parts=[TextPart("Handled validation failure gracefully.")])

    agent = build_assistant_agent([tools.build_assistant_toolset()])
    result = asyncio.run(
        agent.run(
            "List holdings",
            deps=deps,
            model=FunctionModel(scripted),
            model_settings=ModelSettings(tool_choice="auto"),
        )
    )
    assert "Handled validation failure gracefully." in result.output

    retry_parts = [
        p
        for p in seen_parts
        if (
            isinstance(p, RetryPromptPart)
            or (isinstance(p, ToolReturnPart) and getattr(p, "outcome", None) == "retried")
        )
        and p.tool_call_id == "call_val_1"
    ]
    assert len(retry_parts) == 1
    first_text = retry_parts[0].content
    assert "SECRET_RAW_VALUE" not in str(first_text)
    first_json = json.loads(str(first_text))
    assert first_json["error_code"] == "tool_invalid_arguments"
    assert first_json["retryable"] is True
    assert first_json["next_action"] == "correct_arguments"
    assert first_json["invalid"] == ["scope"]
    assert first_json["unsupported"] == ["unknown_field"]
    assert set(first_json["allowed"]["scope"]) == {
        "invest",
        "isa",
        "broker_total",
        "household",
        "cfd",
    }

    failed_parts = [
        p
        for p in seen_parts
        if isinstance(p, ToolReturnPart)
        and p.tool_call_id == "call_val_1"
        and p.outcome == "failed"
    ]
    assert len(failed_parts) == 1
    assert "STILL_BAD_RAW_VALUE" not in str(failed_parts[0].content)
    failed_json = json.loads(str(failed_parts[0].content))
    assert failed_json["error_code"] == "tool_invalid_arguments"
    assert failed_json["retryable"] is False
    assert failed_json["next_action"] == "continue_without"
    assert failed_json["invalid"] == ["scope"]


def test_mx2_review_fixes_cover_complete_json_unknown_keys_legacy_and_scope_intersection(
    tmp_path,
):
    store = ArtifactStore(tmp_path)
    publish_fixture(store)
    agent = build_assistant_agent([tools.build_assistant_toolset()])

    json_step = {"count": 0}
    seen_json_parts: list[object] = []

    def complete_bad_json(messages, _info):
        json_step["count"] += 1
        if json_step["count"] <= 2:
            if json_step["count"] == 2:
                seen_json_parts.extend(messages[-1].parts)
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "upcoming_events",
                        '{"scope":"invest",}',
                        tool_call_id="call_json_complete",
                    )
                ],
                finish_reason="tool_call",
            )
        seen_json_parts.extend(messages[-1].parts)
        return ModelResponse(parts=[TextPart("Completed after ToolFailed.")])

    overview_deps = AssistantDepsFactory(store).for_run("overview")
    json_res = asyncio.run(
        agent.run(
            "Check upcoming events",
            deps=overview_deps,
            model=FunctionModel(complete_bad_json),
            model_settings=ModelSettings(tool_choice="auto"),
        )
    )
    assert "Completed after ToolFailed." in json_res.output
    failed_json_parts = [
        p
        for p in seen_json_parts
        if isinstance(p, ToolReturnPart)
        and p.tool_call_id == "call_json_complete"
        and p.outcome == "failed"
    ]
    assert len(failed_json_parts) == 1
    assert json.loads(str(failed_json_parts[0].content)) == {
        "error_code": "tool_invalid_arguments",
        "retryable": False,
        "next_action": "continue_without",
        "invalid": ["arguments"],
    }

    key_step = {"count": 0}
    seen_key_parts: list[object] = []

    def unknown_key_model(messages, _info):
        key_step["count"] += 1
        if key_step["count"] == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "portfolio_overview",
                        {"scope": "invest", "private synthetic note in key": True},
                        tool_call_id="call_secret_key",
                    )
                ]
            )
        seen_key_parts.extend(messages[-1].parts)
        return ModelResponse(parts=[TextPart("Checked key validation.")])

    key_res = asyncio.run(
        agent.run(
            "Check overview",
            deps=overview_deps,
            model=FunctionModel(unknown_key_model),
            model_settings=ModelSettings(tool_choice="auto"),
        )
    )
    assert "Checked key validation." in key_res.output
    key_retry = [
        p
        for p in seen_key_parts
        if (
            isinstance(p, RetryPromptPart)
            or (isinstance(p, ToolReturnPart) and getattr(p, "outcome", None) == "retried")
        )
        and p.tool_call_id == "call_secret_key"
    ]
    assert len(key_retry) == 1
    assert "private synthetic note in key" not in str(key_retry[0].content)
    assert json.loads(str(key_retry[0].content)) == {
        "error_code": "tool_invalid_arguments",
        "retryable": True,
        "next_action": "correct_arguments",
        "unsupported": ["unknown_field"],
    }

    toolset = tools.RoleToolset(tools.build_assistant_toolset())

    cfd_deps = AssistantDepsFactory(store, allowed_scopes=frozenset({"cfd"})).for_run("review")
    review_tool = asyncio.run(toolset.get_tools(_ctx(cfd_deps)))["review_patterns"]
    review_args = review_tool.args_validator.validate_python({"scope": "invest"})
    with pytest.raises(ToolFailed) as cfd_fail:
        asyncio.run(
            toolset.call_tool(
                "review_patterns", review_args, _ctx(cfd_deps, retry=0, max_retries=1), review_tool
            )
        )
    cfd_body = json.loads(cfd_fail.value.message)
    assert cfd_body["error_code"] == "tool_scope_denied"
    assert cfd_body["category"] == "denied"
    assert cfd_body["retryable"] is False
    assert cfd_body["next_action"] == "continue_without"
    assert "allowed_scopes" not in cfd_body

    bound_deps = replace(
        AssistantDepsFactory(store, allowed_scopes=frozenset({"invest"})).for_run("overview"),
        role_bindings={"portfolio_overview": {"scope": "isa"}},
    )
    bound_tool = asyncio.run(toolset.get_tools(_ctx(bound_deps)))["portfolio_overview"]
    bound_args = bound_tool.args_validator.validate_python({})
    with pytest.raises(ToolFailed) as bound_fail:
        asyncio.run(
            toolset.call_tool(
                "portfolio_overview",
                bound_args,
                _ctx(bound_deps, retry=0, max_retries=1),
                bound_tool,
            )
        )
    bound_body = json.loads(bound_fail.value.message)
    assert bound_body["error_code"] == "tool_scope_denied"
    assert bound_body["category"] == "denied"
    assert bound_body["retryable"] is False
    assert bound_body["next_action"] == "continue_without"
    assert "allowed_scopes" not in bound_body

    mixed_deps = AssistantDepsFactory(store, allowed_scopes=frozenset({"invest", "cfd"})).for_run(
        "review"
    )
    mixed_tool = asyncio.run(toolset.get_tools(_ctx(mixed_deps)))["review_patterns"]
    mixed_args = mixed_tool.args_validator.validate_python({"scope": "isa"})
    with pytest.raises(ModelRetry) as mixed_retry:
        asyncio.run(
            toolset.call_tool(
                "review_patterns",
                mixed_args,
                _ctx(mixed_deps, retry=0, max_retries=1),
                mixed_tool,
            )
        )
    mixed_body = json.loads(str(mixed_retry.value.message))
    assert mixed_body["error_code"] == "tool_scope_denied"
    assert mixed_body["retryable"] is True
    assert mixed_body["next_action"] == "correct_arguments"
    assert mixed_body["allowed_scopes"] == ["invest"]
