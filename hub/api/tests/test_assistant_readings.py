"""Role selection, immutable cache keys and consent-aware publication scheduling."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic_ai import CancellationToken
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel
from trading_max.infrastructure import SqliteDatabase
from trading_max.llm.spend import MeteredModel
from trading_max_api.agent.background import BriefWriter
from trading_max_api.agent.deps import AssistantDepsFactory
from trading_max_api.agent.overview_roles import OverviewContext, overview_schedule
from trading_max_api.agent.readings import DAILY_BRIEF_LIMIT, ReadingService
from trading_max_api.agent.roles import (
    ReadingEvidence,
    ReadingLine,
    RoleContext,
    RoleTools,
    role_registry,
)
from trading_max_api.agent.runtime import build_assistant_agent
from trading_max_api.agent.service import (
    AssistantService,
    AssistantUnavailable,
    BoundModel,
)
from trading_max_api.agent.tools import Scoped, portfolio_overview
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.models import JobRecord
from trading_max_api.routes.assistant import router

from tools.assistant_fixture import publication

DAILY = "[[f2]]。[[f1]]。[[f3]]。[[f4]]。"


def sample(tmp_path, *, metered=False, daily=False):
    db = SqliteDatabase(tmp_path / "state.db")
    store = ArtifactStore(tmp_path)
    publication(store)
    factory = AssistantDepsFactory(store)
    calls = []
    ready = [True]

    async def bind(tier="complex"):
        calls.append(tier)
        model = (
            TestModel(
                call_tools=["read_observations"],
                custom_output_text=DAILY,
            )
            if daily and len(calls) == 1
            else TestModel(custom_output_args={"indices": [1, 0, 2, 3]})
        )
        return BoundModel(
            MeteredModel(model, db, "openai-codex", "gpt-6-luna") if metered else model, {}
        )

    async def status():
        return {"ready": ready[0], "code": None if ready[0] else "assistant_disabled"}

    service = AssistantService(
        build_assistant_agent([]),
        None,
        bind,
        factory.for_run,
        check_ready=status,
        bind_background_model=bind,
    )
    return ReadingService(service, db), factory.for_run(), calls, ready


@pytest.mark.parametrize("metered", [False, True])
def test_role_endpoint_pins_versions_links_and_refuses_scope_expansion(tmp_path, metered):
    service, deps, calls, ready = sample(tmp_path, metered=metered)
    app = FastAPI()
    app.state.settings = type("Settings", (), {"api_token": None})()
    app.state.assistant_readings = service
    app.include_router(router)
    client = TestClient(app)
    route = "/v1/assistant/roles/weekly/reading"
    import json

    def events(body):
        return [json.loads(s) for s in client.post(route, json=body).text.splitlines()]

    assert events({"cachedOnly": True}) == [{"type": "empty"}]
    first = events({"snapshotId": deps.snapshot_id})
    assert first[0]["type"] == "reading" and first[-1]["type"] == "result"
    assert any(event["type"] == "lines" and event["lines"] for event in first)
    result = first[-1]["reading"]
    assert result["version"] == result["snapshotId"] == deps.snapshot_id
    money = next(row for row in result["lines"] if row["section"] == "portfolio")["evidence"][
        "arguments"
    ]
    assert money["metric"] == "period_pnl_gbp" and money["snapshotId"] == deps.snapshot_id
    assert money["start"] <= money["end"]
    assert result["lines"][0]["section"] == "market"
    assert "VOO" in result["lines"][0]["en"]
    variant = result["lines"][0]["variants"]["QQQ"]
    assert "QQQ" in variant["en"]
    assert variant["evidence"]["arguments"]["benchmark"] == "QQQ"
    assert result["lines"][0]["evidence"]["arguments"]["benchmark"] == "VOO"
    assert all(
        row["evidence"]["arguments"]["snapshotId"] == deps.snapshot_id for row in result["lines"]
    )
    assert all(row["evidence"]["evidenceId"].startswith("ev_") for row in result["lines"])
    assert events({"cachedOnly": True, "latest": True}) == [{"type": "empty"}]
    assert events({"cachedOnly": True, "snapshotId": deps.snapshot_id}) == [first[-1]]
    assert calls == ["complex"]
    assert client.post(route, json={"context": {"account": "outside"}}).status_code == 422
    assert client.post(route, json={"snapshotId": "../x"}).status_code == 422
    ready[0] = False
    assert events({"cachedOnly": True})[0]["code"] == "assistant_disabled"
    with pytest.raises(ValueError, match="read scope"):
        RoleTools(deps, frozenset()).read(portfolio_overview, Scoped(scope="broker_total"))


def test_daily_brief_names_all_benchmarks_when_returns_are_unavailable(tmp_path):
    from trading_max_api.agent import tools

    store = ArtifactStore(tmp_path)
    publication(store, extra_artifacts={tools.TECHNICAL: {"benchmark_series": {}}})
    role = role_registry()["daily"]
    context = OverviewContext()
    reader = role.reader(AssistantDepsFactory(store).for_run(), context)
    market = next(line for line in role.facts(reader, context) if line.section == "market")
    reader.attach_evidence([market])
    assert "VOO" in market.zh and "VOO" in market.en
    variant = market.variants["ALL"]
    assert "全部基准" in variant.zh and "all benchmarks" in variant.en
    assert variant.evidence.arguments["benchmark"] == "ALL"


def job(at, version, trigger="reconciliation"):
    return JobRecord(
        job_id="job",
        scope="all",
        skip_sync=False,
        trigger=trigger,
        status="succeeded",
        created_at=at,
        scheduled_for=at,
        finished_at=at,
        snapshot_run_id=version,
    )


def test_background_daily_weekly_slots_versions_and_budget(tmp_path):
    service, deps, calls, _ready = sample(tmp_path, daily=True)
    at = datetime(2026, 6, 13, 1, tzinfo=UTC)
    record = job(at, deps.snapshot_id)
    assert not overview_schedule(True, job(at - timedelta(minutes=1), deps.snapshot_id))
    assert not overview_schedule(True, job(at + timedelta(days=1), deps.snapshot_id))
    assert not overview_schedule(False, job(at, deps.snapshot_id, "live"))
    jobs = [job(at, deps.snapshot_id, "intraday"), record]
    allowed = [False]
    writer = BriefWriter(service, lambda: allowed[0], lambda: jobs, lambda: at)
    asyncio.run(writer.tick())
    assert not calls
    allowed[0] = True
    asyncio.run(writer.tick())
    asyncio.run(writer.tick())
    assert calls == ["complex", "complex"]
    assert service.cached(role_registry()["weekly"], OverviewContext(), None)
    role = role_registry()["daily"]
    assert (
        sum(
            service.reserve(at.date().isoformat(), role, OverviewContext(), str(i))
            for i in range(20)
        )
        == DAILY_BRIEF_LIMIT - 2
    )
    assert service.reserve(
        (at + timedelta(days=1)).date().isoformat(), role, OverviewContext(), "next-day"
    )


@pytest.mark.parametrize("failure", ["slot", "model", "limit"])
def test_daily_releases_failed_reservations_and_retries(tmp_path, failure, caplog):
    from trading_max.llm.spend import SpendError

    service, deps, _, _ = sample(tmp_path)
    role = role_registry()["daily"]
    at = datetime(2026, 6, 11, 10, tzinfo=UTC)
    record = job(at, deps.snapshot_id)
    slot = overview_schedule(False, record)[0].slot
    attempts = []

    async def step(messages, info):
        assert [tool.name for tool in info.function_tools] == ["read_observations"]
        if len(messages) == 1:
            yield {0: DeltaToolCall("read_observations", "{}")}
        elif len(attempts) > 1:
            yield DAILY
        elif failure == "limit":
            raise SpendError("model_monthly_limit")
        elif failure == "model":
            raise RuntimeError("synthetic")
        else:
            yield DAILY.replace("f4", "f999")

    async def bind():
        attempts.append(1)
        return BoundModel(FunctionModel(stream_function=step), {})

    service.assistant.bind_background_model = bind
    jobs = [record]
    if failure == "limit":
        jobs.insert(0, job(at - timedelta(minutes=1), deps.snapshot_id))
    writer = BriefWriter(service, lambda: True, lambda: jobs, lambda: at)
    with caplog.at_level("INFO", logger="trading_max.assistant.briefs"):
        asyncio.run(writer.tick())
    if failure == "limit":
        assert not any(r.name == "trading_max.assistant.briefs" for r in caplog.records)
    assert len(attempts) == 1 and not service.attempted(role, OverviewContext(), slot)
    with service.database.read() as db:
        assert not db.execute("SELECT 1 FROM assistant_brief_attempts").fetchone()
    assert service.cached(role, OverviewContext(), None) is None
    asyncio.run(writer.tick())
    assert len(attempts) == 2
    assert [line.section for line in service.cached(role, OverviewContext(), None).lines] == [
        "market",
        "portfolio",
        "events",
        "next",
    ]


@pytest.mark.parametrize(("limited", "expected"), [(False, 3), (True, 5)])
def test_background_retry_limit_per_target(tmp_path, caplog, limited, expected):
    from trading_max.llm.spend import SpendError

    service, deps, _, _ = sample(tmp_path)
    now = datetime(2026, 6, 11, 10, tzinfo=UTC)
    record = job(now, deps.snapshot_id)
    attempts = 0

    async def step(messages, info):
        nonlocal attempts
        if len(messages) == 1:
            attempts += 1
            if limited:
                raise SpendError("model_daily_limit")
            yield {0: DeltaToolCall("read_observations", "{}")}
        else:
            yield DAILY.replace("f4", "f999")

    async def bind():
        return BoundModel(FunctionModel(stream_function=step), {})

    service.assistant.bind_background_model = bind
    writer = BriefWriter(service, lambda: True, lambda: [record], lambda: now)
    with caplog.at_level("INFO", logger="trading_max.assistant.briefs"):
        for _ in range(5):
            asyncio.run(writer.tick())
            now += timedelta(seconds=30)
    assert attempts == expected
    logs = [r for r in caplog.records if r.name == "trading_max.assistant.briefs"]
    assert len(logs) == (0 if limited else 1)
    assert not service.attempted(
        role_registry()["daily"], OverviewContext(), overview_schedule(False, record)[0].slot
    )
    now += timedelta(days=1)
    record = job(now, deps.snapshot_id)
    asyncio.run(writer.tick())
    assert attempts == expected + 1


def test_daily_limit_skips_publication_scan_and_model(tmp_path, caplog):
    service, _, calls, _ = sample(tmp_path)
    at = datetime(2026, 6, 11, 10, tzinfo=UTC)
    for i in range(DAILY_BRIEF_LIMIT):
        assert service.reserve("2026-06-11", role_registry()["daily"], OverviewContext(), str(i))
    writer = BriefWriter(service, lambda: True, lambda: pytest.fail("scanned jobs"), lambda: at)
    with caplog.at_level("INFO", logger="trading_max.assistant.briefs"):
        asyncio.run(writer.tick())
        asyncio.run(writer.tick())
    assert not calls and not caplog.records


def test_role_errors_and_cancellation_leave_no_cached_partial(tmp_path):
    service, deps, _, _ = sample(tmp_path)
    role = role_registry()["weekly"]

    def denied():
        return False

    async def scenario():
        run = service.events(role, OverviewContext(), deps)
        assert (await anext(run)).type == "reading"
        await run.aclose()
        assert not service.assistant._active
        refused = [e async for e in service.events(role, OverviewContext(), deps, permitted=denied)]
        assert refused[-1].code == "assistant_disabled"
        unavailable = [
            e async for e in service.events(role, OverviewContext(), replace(deps, manifest=None))
        ]
        assert unavailable[-1].type == "empty"
        token = CancellationToken()
        token.cancel()

        async def revoked(tier):
            return BoundModel(TestModel(custom_output_args={"indices": [1, 0, 2, 3]}), {}, token)

        service.assistant.bind_model = revoked
        expired = [e async for e in service.events(role, OverviewContext(), deps)]
        assert expired[-1].type == "error"
        assert not any(e.type in {"lines", "result"} for e in expired)
        assert not service.cached(role, OverviewContext(), deps.snapshot_id)

    asyncio.run(scenario())


def test_weekly_fold_uses_friday_publication_without_a_saturday_refresh(tmp_path):
    service, deps, calls, _ = sample(tmp_path)
    saturday = datetime(2026, 6, 13, 1, tzinfo=UTC)
    friday = job(saturday - timedelta(hours=4), deps.snapshot_id)
    writer = BriefWriter(service, lambda: True, lambda: [friday], lambda: saturday)
    asyncio.run(writer.tick())
    asyncio.run(writer.tick())
    assert calls == ["complex"]
    assert service.cached(role_registry()["weekly"], OverviewContext(), None)
    assert not service.cached(role_registry()["daily"], OverviewContext(), None)


def test_full_scope_and_midnight_reservation(tmp_path):
    service, deps, _, _ = sample(tmp_path, daily=True)
    before = datetime(2026, 11, 18, 23, 59, 58, tzinfo=UTC)
    after = before + timedelta(seconds=7)
    full = job(before, deps.snapshot_id, "research").model_copy(update={"scope": "research"})
    single = full.model_copy(update={"tickers": ["TEST"]})
    assert not overview_schedule(False, single)
    times = iter([before, after])
    asyncio.run(
        BriefWriter(service, lambda: True, lambda: [full], lambda: next(times, after)).tick()
    )
    with service.database.read() as db:
        assert db.execute("SELECT day FROM assistant_brief_attempts").fetchone()[0] == "2026-11-19"


def test_background_opt_out_while_model_is_binding(tmp_path):
    service, deps, _, _ = sample(tmp_path)
    allowed = [True]
    model = TestModel(custom_output_args={"indices": [1, 0, 2, 3]})

    async def bind(tier="complex"):
        allowed[0] = False
        return BoundModel(model, {})

    service.assistant.bind_model = bind

    async def scenario():
        return [
            e
            async for e in service.events(
                role_registry()["daily"], OverviewContext(), deps, permitted=lambda: allowed[0]
            )
        ]

    result = asyncio.run(scenario())
    assert result[-1].code == "assistant_disabled"
    assert model.last_model_request_parameters is None


def test_weekly_handoff_rejects_wrong_page_scope_and_period():
    from fastapi import HTTPException
    from trading_max_api.agent.service import _context

    context = {
        "page": "overview",
        "role": "weekly",
        "range": "1W",
        "scope": "broker_total",
        "snapshotId": "synthetic",
        "object": {"benchmark": "VOO"},
    }
    assert _context({"context": context}).page == "overview"
    for invalid in (
        {"page": "holdings"},
        {"range": "3M"},
        {"scope": "invest"},
        {"snapshotId": None},
    ):
        with pytest.raises(HTTPException) as error:
            _context({"context": {**context, **invalid}})
        assert error.value.status_code == 422


def test_calendar_windows_and_dated_events_have_distinct_visible_targets(tmp_path):
    from trading_max_api.agent import tools
    from trading_max_api.agent.overview_roles import overview_calendar

    store = ArtifactStore(tmp_path)
    artifacts = {
        tools.EARNINGS: {
            "rows": [
                {
                    "ticker": "TEST",
                    "calendar": {
                        "Earnings Date": ["2026-11-23", "2026-11-26"],
                        "Ex-Dividend Date": "2026-11-28",
                    },
                }
            ]
        }
    }

    role = role_registry()["weekly"]

    def facts():
        publication(store, extra_artifacts=artifacts, created_at=datetime(2026, 11, 18, tzinfo=UTC))
        deps = AssistantDepsFactory(store).for_run()
        first = overview_calendar(role.reader(deps, OverviewContext()))
        return (first, *first.related)

    window, ex_div = facts()
    assert "2026-11-23" in window.en and "2026-11-26" in window.en
    assert ex_div.evidence.arguments["event"] == "exDividend"
    artifacts[tools.ANALYST] = {
        "rows": [
            {
                "ticker": "TEST",
                "analyst": {
                    "earningsEvents": [
                        {"date": "2026-11-25", "id": "TEST-report", "status": "provider-estimate"}
                    ]
                },
            }
        ]
    }
    report, ex_div = facts()
    assert "2026-11-25" in report.en and "2026-11-23" not in report.en
    assert report.evidence.arguments["researchEventId"] == "TEST-report"


def test_follow_up_tools_read_the_original_snapshot_after_a_new_publication(tmp_path):
    from pydantic_ai import FunctionToolset, RunContext
    from trading_max_api.agent.deps import AssistantDeps
    from trading_max_api.agent.runtime import build_assistant_agent

    from .test_assistant_runtime import answer_after_tool, make_app, user_turn

    store = ArtifactStore(tmp_path)
    original = publication(store)
    newer = publication(store, invest_total=1500)
    assert original.run_id != newer.run_id
    observations = []

    from trading_max_api.agent.tools import PeriodArgs

    def period_performance(ctx: RunContext[AssistantDeps], args: PeriodArgs) -> dict:
        """Read the current turn's publication."""
        observations.append(ctx.deps.snapshot_id)
        return {"evidence_id": "ev_test", "data": {}}

    stream, _ = answer_after_tool("period_performance")
    app, service = make_app(tmp_path, stream)
    service.agent = build_assistant_agent([FunctionToolset([period_performance])])
    service.deps_for_run = AssistantDepsFactory(store).for_run
    body = user_turn("old-brief", "u", "Continue this weekly reading")
    body["context"] = {
        "page": "overview",
        "scope": "broker_total",
        "range": "1W",
        "role": "weekly",
        "snapshotId": original.run_id,
    }
    response = TestClient(app).post("/v1/assistant/chat", json=body)
    assert response.status_code == 200
    assert observations == [original.run_id]


@pytest.mark.parametrize("role_id", ["daily", "weekly"])
def test_calendar_keeps_the_nearest_dated_event_from_each_source(tmp_path, role_id):
    from pydantic_ai import ModelRetry
    from trading_max.research.calendars.refresh import MACRO_KEY
    from trading_max_api.agent import events, tools
    from trading_max_api.agent.overview_roles import overview_calendar

    store = ArtifactStore(tmp_path)
    calendar = {
        "id": "fixture-release",
        "market": "JP",
        "publisher": "Fixture agency",
        "title_en": "Consumer prices",
        "title_zh": "消费者价格",
        "date": "2026-02-05",
        "instant": "2026-02-05T08:30:00+09:00",
        "timezone": "Asia/Tokyo",
        "source_url": "https://example.org/releases/prices",
        "status": "provisional",
    }
    created = datetime(2026, 2, 3, 17, tzinfo=UTC)
    publication(
        store,
        created_at=created,
        extra_artifacts={
            MACRO_KEY: {
                "sources": {
                    "test": {
                        "events": [
                            {
                                **calendar,
                                "id": "cancelled",
                                "date": "2026-02-03",
                                "instant": None,
                                "status": "cancelled",
                            },
                            *[
                                {
                                    **calendar,
                                    "id": status,
                                    "status": status,
                                    "date": "2026-02-03",
                                    "instant": None,
                                }
                                for status in ("postponed", "withdrawn")
                            ],
                            {**calendar, "id": "month", "date": "2026-02", "instant": None},
                            {
                                **calendar,
                                "id": "past",
                                "date": "2026-02-03",
                                "instant": "2026-02-03T10:00:00Z",
                            },
                            calendar,
                        ]
                    }
                }
            },
            tools.EARNINGS: {
                "rows": [
                    {
                        "ticker": "TEST",
                        "calendar": {
                            "Earnings Date": ["2026-02-06", "2026-02-08"],
                            "Ex-Dividend Date": "2026-02-10",
                        },
                    },
                    {"ticker": "UNHELD", "calendar": {"Ex-Dividend Date": "2026-02-04"}},
                ]
            },
        },
    )
    role = role_registry()[role_id]
    deps = AssistantDepsFactory(store).for_run(timezone="Europe/London")
    reader = role.reader(deps, OverviewContext())
    publication(store, created_at=created + timedelta(days=1))
    first = next(item for item in role.facts(reader, OverviewContext()) if item.section == "next")
    reader.attach_evidence([first])
    macro, earnings, ex = (first, *first.related)
    assert role.cache_id.startswith("calendar:")
    assert macro.en == "2026-02-04 · JP · Consumer prices (provisional)"
    assert macro.evidence.arguments["instant"] == calendar["instant"]
    assert macro.evidence.arguments["url"] == calendar["source_url"]
    assert earnings.en == "2026-02-06 – 2026-02-08 · TEST estimated earnings"
    assert ex.en == "2026-02-10 · TEST ex-dividend"
    assert [item.evidence.source for item in (macro, earnings, ex)] == [
        "calendar",
        "financials",
        "disclosure",
    ]
    assert all(
        item.evidence.arguments["snapshotId"] == deps.snapshot_id for item in (macro, earnings, ex)
    )
    assert len({item.evidence.arguments["eventId"] for item in (macro, earnings, ex)}) == 3
    with pytest.raises(ModelRetry):
        reader.read(events.upcoming_events, {"start": "2025-01-01"})

    missing = overview_calendar(
        role.reader(AssistantDepsFactory(store).for_run(), OverviewContext())
    )
    assert (
        missing.related == []
        and "No macro release" in missing.en
        and "instant" not in missing.evidence.arguments
    )


def test_overview_calendar_preserves_a_single_published_earnings_date(tmp_path):
    from trading_max_api.agent import tools
    from trading_max_api.agent.overview_roles import overview_calendar

    store = ArtifactStore(tmp_path)
    publication(
        store,
        created_at=datetime(2026, 2, 3, tzinfo=UTC),
        extra_artifacts={
            tools.EARNINGS: {
                "rows": [{"ticker": "TEST", "calendar": {"Earnings Date": "2026-02-05"}}]
            }
        },
    )
    deps = AssistantDepsFactory(store).for_run()
    entry = overview_calendar(role_registry()["daily"].reader(deps, OverviewContext()))
    assert entry.en == "2026-02-05 · TEST estimated earnings"
    assert "instant" not in entry.evidence.arguments
    assert not entry.related


def test_reading_refuses_a_pruned_previously_cached_publication(tmp_path, monkeypatch):
    service, deps, *_ = sample(tmp_path)
    app = FastAPI()
    app.state.settings = type("Settings", (), {"api_token": None})()
    app.state.assistant_readings = service
    app.include_router(router)
    client = TestClient(app)
    external_store = ArtifactStore(deps.store.data_root)
    publication(external_store, invest_total=1500)
    path = "/v1/assistant/roles/weekly/reading"
    body = {"snapshotId": deps.snapshot_id, "cachedOnly": True}
    assert client.post(path, json=body).status_code == 200
    monkeypatch.setenv("TRADING_MAX_SNAPSHOT_KEEP_MONTHLY", "0")
    assert deps.snapshot_id in external_store.prune_snapshots(keep_recent=1)
    assert client.post(path, json=body).status_code == 404


def test_each_reading_binds_its_tier_and_scheduled_readings_use_the_background_binder(tmp_path):
    service, deps, calls, _ = sample(tmp_path)
    expected = {
        "daily": "complex",
        "weekly": "complex",
        "decision": "complex",
        "habits": "complex",
        "earnings-brief": "complex",
        "exposure": "quick",
        "attribution": "quick",
        "diagnosis": None,
        "market-sector": "quick",
        "market-map": "quick",
        "key-moment": "quick",
        "your-position": "quick",
        "company-summary": "quick",
    }

    async def bind(tier):
        calls.append(tier)
        raise AssistantUnavailable("synthetic-refusal", 409)

    async def bind_background():
        await bind("background")

    service.assistant.bind_model = bind
    service.assistant.bind_background_model = bind_background
    roles = role_registry()
    assert roles.keys() == expected.keys()
    fact = ReadingLine(
        en="Synthetic observation",
        zh="模拟观察",
        evidence=ReadingEvidence(source="broker", tool="synthetic", evidence_id="synthetic"),
    )

    async def exercise():
        for role_id, tier in expected.items():
            role = replace(
                roles[role_id],
                context_schema=RoleContext,
                tool_bindings=None,
                data_version=None,
                record_anchor=None,
                facts=lambda *_: [fact, fact],
            )
            if tier is None:
                assert role.deterministic is True
                events = [e async for e in service.events(role, RoleContext(), deps)]
                assert events[-1].type == "result"
                assert calls == []
                continue
            for scheduled in (False, True) if role.is_digest else (False,):
                events = [
                    e async for e in service.events(role, RoleContext(), deps, scheduled=scheduled)
                ]
                assert (events[-1].type, events[-1].code) == ("error", "synthetic-refusal")
                assert calls.pop() == ("background" if scheduled else tier)

    asyncio.run(exercise())


def test_quick_reading_completes_when_chat_is_unavailable(tmp_path):
    service, deps, calls, _ = sample(tmp_path)

    async def status():
        return {"ready": False, "quick_ready": True, "code": "provider_not_configured"}

    service.assistant.check_ready = status
    role = role_registry()["weekly"]
    context = OverviewContext()

    async def exercise():
        refused = [event async for event in service.events(role, context, deps)]
        assert [(event.type, event.code) for event in refused] == [
            ("error", "provider_not_configured")
        ]
        quick = [
            event async for event in service.events(replace(role, tier="quick"), context, deps)
        ]
        assert quick[-1].type == "result"
        scheduled = [
            event
            async for event in service.events(
                replace(role, tier="quick"), context, deps, scheduled=True
            )
        ]
        assert [(event.type, event.code) for event in scheduled] == [
            ("error", "provider_not_configured")
        ]

    asyncio.run(exercise())
    assert calls == ["quick"]


@pytest.mark.parametrize("scheduled", [False, True])
def test_reading_enforces_first_model_event_timeout_and_allows_partial_args(
    tmp_path, monkeypatch, scheduled
):
    import anyio
    from pydantic_ai.models.function import DeltaToolCall, FunctionModel
    from trading_max_api.agent import service as service_module

    from .test_assistant_runtime import CountingModel

    service, deps, _, _ = sample(tmp_path)
    role = role_registry()["weekly"]
    context = OverviewContext()

    monkeypatch.setattr(service_module, "FIRST_EVENT_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(service_module, "RUN_TIMEOUT_SECONDS", 1.0)

    async def stalled(messages, info):
        await anyio.sleep(0.35)
        yield {0: DeltaToolCall(name="final_result", json_args='{"indices": [0, 1]}')}

    stalled_model = CountingModel(FunctionModel(stream_function=stalled))

    async def bind_stalled(_tier="complex"):
        return BoundModel(stalled_model, {})

    service.assistant.bind_model = bind_stalled
    service.assistant.bind_background_model = bind_stalled

    async def collect():
        return [e async for e in service.events(role, context, deps, scheduled=scheduled)]

    timed_out = asyncio.run(collect())
    assert [(e.type, e.code) for e in timed_out] == [
        ("reading", None),
        ("error", "assistant_first_event_timeout"),
    ]
    assert (stalled_model.entered, stalled_model.exited) == (1, 1)
    assert service.assistant._active == {}
    assert service.cached(role, context, deps.snapshot_id, scheduled=scheduled) is None

    async def fast_start_slow_args(messages, info):
        yield {0: DeltaToolCall(name="final_result", json_args='{"indices": [0', tool_call_id="c1")}
        await anyio.sleep(0.25)
        yield {0: DeltaToolCall(json_args=", 1, 2, 3]}", tool_call_id="c1")}

    async def bind_partial(_tier="complex"):
        return BoundModel(FunctionModel(stream_function=fast_start_slow_args), {})

    service.assistant.bind_model = bind_partial
    service.assistant.bind_background_model = bind_partial
    succeeded = asyncio.run(collect())
    assert succeeded[0].type == "reading"
    assert succeeded[-1].type == "result", succeeded
    assert service.assistant._active == {}
    assert service.cached(role, context, deps.snapshot_id, scheduled=scheduled) is not None


def test_reading_timeout_covers_model_binding_delay(tmp_path, monkeypatch):
    import anyio
    from trading_max_api.agent import service as service_module

    service, deps, _, _ = sample(tmp_path)
    role = role_registry()["weekly"]
    context = OverviewContext()
    monkeypatch.setattr(service_module, "RUN_TIMEOUT_SECONDS", 0.15)

    async def slow_bind(_tier="complex"):
        await anyio.sleep(0.35)
        return BoundModel(TestModel(custom_output_args={"indices": [0, 1]}), {})

    service.assistant.bind_model = slow_bind

    async def collect():
        return [e async for e in service.events(role, context, deps)]

    out = asyncio.run(collect())
    assert [(e.type, e.code) for e in out] == [("reading", None), ("error", "assistant_timeout")]
    assert service.assistant._active == {}
    assert service.cached(role, context, deps.snapshot_id) is None


def test_scheduled_brief_retries_after_rate_limit_without_consuming_slot(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from trading_max.llm import spend
    from trading_max.llm.spend import RATE_WINDOW_SECONDS, acquire_turn, release_turn

    service, deps, calls, _ = sample(tmp_path, metered=True)
    saturday = datetime(2026, 6, 13, 1, 5, tzinfo=UTC)
    now = [saturday]
    clock = Mock()
    clock.now.side_effect = lambda zone: now[0].astimezone(zone)
    monkeypatch.setattr(spend, "datetime", clock)

    friday = job(saturday - timedelta(hours=4), deps.snapshot_id)
    role = role_registry()["weekly"]
    slot = "2026-06-13"
    writer = BriefWriter(service, lambda: True, lambda: [friday], lambda: now[0])

    for _ in range(6):
        release_turn(service.database, acquire_turn(service.database, "openai-codex"))

    asyncio.run(writer.tick())
    assert calls == ["complex"]
    assert service.attempted(role, OverviewContext(), slot) is False
    assert service.cached(role, OverviewContext(), None) is None

    now[0] += timedelta(seconds=RATE_WINDOW_SECONDS + 1)
    asyncio.run(writer.tick())
    assert calls == ["complex", "complex"]
    assert service.attempted(role, OverviewContext(), slot) is True
    assert service.cached(role, OverviewContext(), None) is not None


def _responses_tool_sse(arguments: str, *, model: str = "gpt-6-luna") -> bytes:
    import json

    events = [
        {
            "type": "response.created",
            "response": {
                "id": "resp_1",
                "object": "response",
                "created_at": 1,
                "status": "in_progress",
                "model": model,
                "output": [],
                "incomplete_details": None,
            },
            "sequence_number": 0,
        },
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {
                "id": "fc_1",
                "type": "function_call",
                "call_id": "call_1",
                "name": "final_result",
                "arguments": "",
                "status": "in_progress",
            },
            "sequence_number": 1,
        },
        {
            "type": "response.function_call_arguments.delta",
            "item_id": "fc_1",
            "output_index": 0,
            "delta": arguments,
            "sequence_number": 2,
        },
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "id": "fc_1",
                "type": "function_call",
                "call_id": "call_1",
                "name": "final_result",
                "arguments": arguments,
                "status": "completed",
            },
            "sequence_number": 3,
        },
        {
            "type": "response.completed",
            "response": {
                "id": "resp_1",
                "object": "response",
                "created_at": 1,
                "status": "completed",
                "model": model,
                "output": [
                    {
                        "id": "fc_1",
                        "type": "function_call",
                        "call_id": "call_1",
                        "name": "final_result",
                        "arguments": arguments,
                        "status": "completed",
                    }
                ],
                "incomplete_details": None,
                "usage": {
                    "input_tokens": 12,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 6,
                    "output_tokens_details": {"reasoning_tokens": 0},
                    "total_tokens": 18,
                },
            },
            "sequence_number": 4,
        },
    ]
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


def test_scheduled_brief_releases_slot_after_initial_or_mid_run_limit(tmp_path, monkeypatch):
    from unittest.mock import Mock

    import httpx2
    from trading_max.llm import REMOTE_BASE_URLS, ModelConnection, build_model, spend
    from trading_max.llm import model as llm_model
    from trading_max.llm.spend import (
        CIRCUIT_OPEN_SECONDS,
        RATE_WINDOW_SECONDS,
        Attempt,
        acquire_turn,
        release_turn,
    )
    from trading_max_api.agent.runtime import run_settings

    service, deps, _, _ = sample(tmp_path)
    saturday = datetime(2026, 6, 13, 1, 5, tzinfo=UTC)
    now = [saturday]
    clock = Mock()
    clock.now.side_effect = lambda zone: now[0].astimezone(zone)
    monkeypatch.setattr(spend, "datetime", clock)

    def _responses_text_sse(text: str, *, model: str = "gpt-6-luna") -> bytes:
        import json

        events = [
            {
                "type": "response.created",
                "response": {
                    "id": "resp_2",
                    "object": "response",
                    "created_at": 1,
                    "status": "in_progress",
                    "model": model,
                    "output": [],
                    "incomplete_details": None,
                },
                "sequence_number": 0,
            },
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "status": "in_progress",
                    "content": [],
                },
                "sequence_number": 1,
            },
            {
                "type": "response.content_part.added",
                "item_id": "msg_1",
                "output_index": 0,
                "content_index": 0,
                "part": {"type": "output_text", "text": "", "annotations": []},
                "sequence_number": 2,
            },
            {
                "type": "response.output_text.delta",
                "item_id": "msg_1",
                "output_index": 0,
                "content_index": 0,
                "delta": text,
                "sequence_number": 3,
            },
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": text, "annotations": []}],
                },
                "sequence_number": 4,
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_2",
                    "object": "response",
                    "created_at": 1,
                    "status": "completed",
                    "model": model,
                    "output": [
                        {
                            "id": "msg_1",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": text, "annotations": []}],
                        }
                    ],
                    "incomplete_details": None,
                    "usage": {
                        "input_tokens": 12,
                        "input_tokens_details": {"cached_tokens": 0},
                        "output_tokens": 4,
                        "output_tokens_details": {"reasoning_tokens": 0},
                        "total_tokens": 16,
                    },
                },
                "sequence_number": 5,
            },
        ]
        return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()

    sent: list[httpx2.Request] = []
    replies: list[tuple[bytes, object | None]] = [
        (_responses_tool_sse('{"indices": [1, 0, 2, 3]}'), None)
    ]

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        body, hook = replies.pop(0)
        if hook is not None:
            hook()
        return httpx2.Response(
            200,
            content=body,
            headers={"content-type": "text/event-stream"},
        )

    monkeypatch.setattr(llm_model, "_base_transport", lambda: httpx2.MockTransport(handler))

    async def bind_background():
        model = build_model(
            ModelConnection(
                provider="openai",
                model="gpt-6-luna",
                base_url=REMOTE_BASE_URLS["openai"],
                api_key="synthetic-secret",
                database=service.database,
            ),
            require_finish_reason=True,
        )
        return BoundModel(model, run_settings(None))

    service.assistant.bind_background_model = bind_background

    errors: list[str] = []
    original_events = service.events

    async def tracked_events(*args, **kwargs):
        async for event in original_events(*args, **kwargs):
            if event.type == "error" and event.code:
                errors.append(event.code)
            yield event

    monkeypatch.setattr(service, "events", tracked_events)

    original_reserve = service.reserve
    raced = [False]

    def racing_reserve(*args, **kwargs):
        reserved = original_reserve(*args, **kwargs)
        if reserved and not raced[0]:
            raced[0] = True
            release_turn(service.database, acquire_turn(service.database, "openai"))
        return reserved

    monkeypatch.setattr(service, "reserve", racing_reserve)

    friday = job(saturday - timedelta(hours=4), deps.snapshot_id)
    role = role_registry()["weekly"]
    slot = "2026-06-13"
    writer = BriefWriter(service, lambda: True, lambda: [friday], lambda: now[0])

    for _ in range(5):
        release_turn(service.database, acquire_turn(service.database, "openai"))

    asyncio.run(writer.tick())
    assert errors == ["model_rate_limit"]
    assert len(sent) == 0
    assert service.attempted(role, OverviewContext(), slot) is False
    assert service.cached(role, OverviewContext(), None) is None

    now[0] += timedelta(seconds=RATE_WINDOW_SECONDS + 1)
    asyncio.run(writer.tick())
    assert len(sent) == 1
    assert service.attempted(role, OverviewContext(), slot) is True
    assert service.cached(role, OverviewContext(), None) is not None

    def trip_circuit() -> None:
        for _ in range(3):
            att = Attempt(service.database, "openai", "gpt-6-luna")
            att.reserve(b'{"max_output_tokens":32}')
            att.finish(rejected=True, transient=True)

    errors.clear()
    replies.append((_responses_text_sse("[[f999]]。"), trip_circuit))
    daily_role = role_registry()["daily"]
    daily_job = job(now[0], deps.snapshot_id)
    daily_slot = overview_schedule(False, daily_job)[0].slot
    daily_writer = BriefWriter(service, lambda: True, lambda: [daily_job], lambda: now[0])
    asyncio.run(daily_writer.tick())
    assert errors == ["provider_circuit_open"]
    assert len(sent) == 2
    assert service.attempted(daily_role, OverviewContext(), daily_slot) is False
    assert service.cached(daily_role, OverviewContext(), None) is None

    now[0] += timedelta(seconds=CIRCUIT_OPEN_SECONDS + RATE_WINDOW_SECONDS + 1)
    replies.append((_responses_text_sse("No facts"), None))
    asyncio.run(daily_writer.tick())
    assert len(sent) == 3
