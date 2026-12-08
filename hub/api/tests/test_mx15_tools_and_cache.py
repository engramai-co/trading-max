"""Unit and integration tests for MX-15 menus, bindings, turn cache, and error taxonomy."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from pydantic_ai import Agent, FunctionToolset, ModelRetry, RunContext
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RunUsage
from trading_max.infrastructure.artifacts import ArtifactIntegrityError
from trading_max.infrastructure.snapshots import SnapshotIntegrityError
from trading_max_api.agent import events, insights, research_tools, tools
from trading_max_api.agent.cache import TurnSnapshotCache, turn_cache
from trading_max_api.agent.deps import AssistantDepsFactory
from trading_max_api.agent.service import ChatContext, _page_context_bindings
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.research import ResearchLedger
from trading_max_api.watchlist import WatchlistStore

from tools.assistant_fixture import AS_OF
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

    store = ArtifactStore(tmp_path / "full")
    publish_fixture(store)
    deps = AssistantDepsFactory(store).for_run("analytics")
    unsupported_res = tools.compare_benchmarks(
        _ctx(deps), tools.BenchmarkArgs(scope="cfd", range="ALL", benchmark="VOO")
    )
    assert unsupported_res["status"] == "not_applicable"
    assert unsupported_res["quality"]["error_category"] == "unsupported"
    assert unsupported_res["quality"]["error_code"] == "tool_operation_unsupported"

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

    with pytest.raises(ModelRetry, match="tool_timed_out"):
        asyncio.run(
            toolset.call_tool("slow_tool", parsed, _ctx(deps, retry=0, max_retries=1), slow)
        )

    exhausted = asyncio.run(
        toolset.call_tool("slow_tool", parsed, _ctx(deps, retry=1, max_retries=1), slow)
    )
    assert exhausted["status"] == "unavailable"
    assert exhausted["quality"]["reason_code"] == "tool_timed_out"
    assert exhausted["quality"]["error_category"] == "timeout"
    assert exhausted["quality"]["error_code"] == "tool_timed_out"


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
