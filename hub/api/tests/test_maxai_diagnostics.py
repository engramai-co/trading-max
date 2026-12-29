import asyncio
import json
import threading
from contextlib import asynccontextmanager

import pytest
from pydantic_ai import ModelRetry, RunContext, RunUsage
from pydantic_ai.models.test import TestModel as SyntheticModel
from trading_max.stage_timing import stage
from trading_max_api.agent import toolbench, tools, tracing
from trading_max_api.agent.overview_roles import OverviewContext
from trading_max_api.agent.roles import role_registry
from trading_max_api.agent.runtime import build_assistant_agent

from .test_assistant_readings import sample
from .test_assistant_runtime import answer_after_tool, make_app, user_turn
from .test_assistant_tracing import _MARKER, _client, _rows


def test_real_dispatch_has_stage_timings_on_the_same_chat_trace(tmp_path):
    _, deps, _, _ = sample(tmp_path)
    stream, _ = answer_after_tool("read_portfolio", '{"view":"overview","scope":"invest"}')
    app, chat = make_app(tmp_path, stream)
    chat.deps_for_run = lambda page, tz: deps
    chat.agent = build_assistant_agent([tools.build_assistant_toolset()])

    async def scenario():
        async with _client(app, chat, tmp_path) as client:
            response = await client.post("/v1/assistant/chat", json=user_turn("chat", "u", _MARKER))
            assert response.status_code == 200

    asyncio.run(scenario())
    rows = _rows(tmp_path)
    assert len({row["trace_id"] for row in rows}) == 1
    assert {"presentation", "validation", "save", "evidence"} <= {row["stage"] for row in rows}
    (worker,) = [row for row in rows if row["stage"] == "worker_finished"]
    (attempt,) = [row for row in rows if row["stage"] == "execute_tool"]
    assert worker["attempt"] == attempt["attempt"]
    assert worker["tool"] == "read_portfolio"
    assert worker["stages_ms"]["thread_queue"] > 0
    assert worker["stages_ms"]["artifact_read"] > 0


def test_deadline_is_distinct_from_abandoned_worker_finish(tmp_path):
    _, deps, _, _ = sample(tmp_path)
    registry = tools.build_assistant_toolset()
    release = threading.Event()
    finished = threading.Event()

    def slow_read(_ctx: tools.Context, args: tools.Scoped) -> tools.Json:
        with stage("calendar"), stage(_MARKER):
            release.wait(2)
        finished.set()
        return {"status": "ok"}

    del registry.tools["portfolio_overview"]
    registry.add_function(slow_read, name="portfolio_overview", takes_ctx=True, timeout=0.05)

    async def scenario():
        async with tracing.chat_tracing(tmp_path) as instrumentation:
            turn = tracing.TurnTrace(instrumentation)
            with turn.activate(), pytest.raises(ModelRetry):
                await toolbench.dispatch_call(
                    tools.RoleToolset(registry),
                    "read_portfolio",
                    RunContext(deps=deps, model=SyntheticModel(), usage=RunUsage(), max_retries=1),
                    {"view": "overview", "scope": "invest"},
                )
            turn.finish("partial")
            assert not finished.is_set()
            release.set()
            assert await asyncio.to_thread(finished.wait, 2)
            await asyncio.sleep(0.05)

    asyncio.run(scenario())
    rows = _rows(tmp_path)
    assert len({row["trace_id"] for row in rows}) == 1
    (timeout,) = [row for row in rows if row["stage"] == "tool_timeout"]
    (worker,) = [row for row in rows if row["stage"] == "worker_finished"]
    assert timeout["error_code"] == "tool_timed_out"
    assert timeout["attempt"] == worker["attempt"]
    assert timeout["duration_ms"] < worker["duration_ms"]
    assert "calendar" in worker["stages_ms"]
    assert [row["outcome"] for row in rows if row["stage"] == "terminal"] == ["partial"]


@pytest.mark.parametrize("role", ["weekly", "daily"])
def test_reading_has_one_terminal_including_preset_and_no_cache_hit_trace(tmp_path, role):
    reader, deps, calls, _ = sample(tmp_path, daily=role == "daily")

    async def scenario():
        async with tracing.chat_tracing(tmp_path) as instrumentation:
            reader.assistant.instrumentation = instrumentation
            for _ in range(2):
                events = [
                    item
                    async for item in reader.events(role_registry()[role], OverviewContext(), deps)
                ]
                assert events[-1].type == "result"

    asyncio.run(scenario())
    assert len(calls) == 1
    rows = _rows(tmp_path)
    assert len({row["trace_id"] for row in rows}) == 1
    assert {"first_event", "chat", "evidence", "save", "presentation", "validation"} <= {
        row["stage"] for row in rows
    }
    (terminal,) = [row for row in rows if row["stage"] == "terminal"]
    assert terminal["run"] == "reading" and terminal["outcome"] == "answered"


def test_viewer_finds_stream_failures_and_does_not_echo_unknown_fields(tmp_path, capsys):
    from trading_max_api.agent import diagnostics

    async def scenario():
        async with tracing.chat_tracing(tmp_path) as instrumentation:
            turn = tracing.TurnTrace(instrumentation)
            turn.mark("request")
            turn.error = "provider_auth_failed"
            turn.finish("failed")
            tracing.TurnTrace(instrumentation).finish("answered")

    asyncio.run(scenario())
    path = next((tmp_path / "logs/maxai").glob("*.jsonl"))
    with path.open("a") as output:
        output.write(
            json.dumps(
                {"stage": "terminal", "error_code": _MARKER, "trace_id": "bad", "outcome": "failed"}
            )
            + "\n{"
        )
    args = ["--state-root", str(tmp_path)]
    assert diagnostics.main(args) == 0
    report = capsys.readouterr().out
    assert _MARKER not in report and "answered" not in report and "provider_auth_failed" in report
    assert diagnostics.main([*args, "--trace-id", json.loads(report)["trace_id"]]) == 0
    assert "request" in capsys.readouterr().out


@pytest.mark.parametrize("skip_tool", [False, True])
def test_manual_probe_requires_streamed_tool_and_continuation(tmp_path, skip_tool):
    from pydantic_ai.models.function import FunctionModel
    from trading_max_api.agent import diagnostics
    from trading_max_api.agent.service import BoundModel

    stream, seen = answer_after_tool("read_portfolio", '{"view":"overview","scope":"invest"}')

    async def text(messages, info):
        yield "ok"

    async def scenario():
        async with tracing.chat_tracing(tmp_path) as instrumentation:
            model = FunctionModel(stream_function=text if skip_tool else stream)

            async def bind():
                return BoundModel(model, {})

            return await diagnostics.probe(bind, instrumentation)

    result = asyncio.run(scenario())
    assert result == (1 if skip_tool else 0)
    assert len(seen) == (0 if skip_tool else 2)
    rows = _rows(tmp_path)
    assert len({row["trace_id"] for row in rows}) == 1
    (terminal,) = [row for row in rows if row["stage"] == "terminal"]
    assert terminal["run"] == "diagnostic"
    assert terminal["outcome"] == ("failed" if skip_tool else "answered")


def test_synthesis_and_connection_probe_use_local_provider(tmp_path, monkeypatch):
    from trading_max.llm import completion
    from trading_max_api.agent import probe
    from trading_max_api.config import Settings
    from trading_max_api.credentials import InMemoryCredentialStore
    from trading_max_api.provider_runtime import make_provider_factory
    from trading_max_api.settings import SettingsRepository

    from .test_assistant_probe import CONNECTION

    class CompleteModel(SyntheticModel):
        @asynccontextmanager
        async def request_stream(self, *args, **kwargs):
            async with super().request_stream(*args, **kwargs) as stream:
                stream.finish_reason = "stop"
                yield stream

    monkeypatch.setattr(
        completion, "build_model", lambda *_a, **_kw: CompleteModel(custom_output_text="ok")
    )
    monkeypatch.setattr(
        probe, "build_model", lambda *_a, **_kw: SyntheticModel(call_tools=["connection_check"])
    )
    preferences = SettingsRepository(tmp_path)

    async def scenario():
        async with tracing.chat_tracing(tmp_path) as instrumentation:
            provider = make_provider_factory(
                Settings(tmp_path),
                preferences,
                InMemoryCredentialStore({"openai:default": _MARKER}),
                trace_request=lambda model: tracing.model_run(instrumentation, "synthesis", model),
            )("taxonomy")
            await asyncio.to_thread(
                provider.complete, messages=[{"role": "user", "content": _MARKER}]
            )
            with tracing.model_run(instrumentation, "probe", CONNECTION.model):
                await probe.check_assistant_connection(CONNECTION)

    try:
        asyncio.run(scenario())
    finally:
        preferences.close()
    rows = _rows(tmp_path)
    terminals = [row for row in rows if row["stage"] == "terminal"]
    assert [row["run"] for row in terminals] == ["synthesis", "probe"]
    assert len({row["trace_id"] for row in rows}) == 2
    assert {"request", "first_event", "chat"} <= {
        r["stage"] for r in rows if r["trace_id"] == terminals[0]["trace_id"]
    }
    assert all(row["outcome"] == "answered" for row in terminals)
    assert {row["trace_id"] for row in rows if row["stage"] == "chat"} == {
        row["trace_id"] for row in terminals
    }


def test_manual_probe_keeps_provider_refusal_private(tmp_path, capsys):
    from trading_max_api.agent import diagnostics
    from trading_max_api.provider_runtime import ProviderRuntimeError

    async def refused():
        raise ProviderRuntimeError(_MARKER, _MARKER)

    async def scenario():
        async with tracing.chat_tracing(tmp_path) as instrumentation:
            return await diagnostics.probe(refused, instrumentation)

    assert asyncio.run(scenario()) == 1
    assert _MARKER not in capsys.readouterr().out
    (terminal,) = _rows(tmp_path)
    assert terminal["outcome"] == "failed"
    assert terminal["error_code"] == "assistant_failed"


def test_diagnostic_requires_consent_before_model_binding(tmp_path, monkeypatch, capsys):
    from trading_max_api.agent import diagnostics
    from trading_max_api.credentials import InMemoryCredentialStore
    from trading_max_api.settings import SettingsRepository

    SettingsRepository(tmp_path).close()
    monkeypatch.setattr(diagnostics, "default_credential_store", InMemoryCredentialStore)
    monkeypatch.setattr(
        diagnostics, "build_model", lambda *a, **kw: pytest.fail("model constructed")
    )
    assert diagnostics.main(["--state-root", str(tmp_path), "--probe"]) == 1
    assert json.loads(capsys.readouterr().out)["error_code"] == "assistant_disabled"
    (terminal,) = _rows(tmp_path)
    assert terminal["run"] == "diagnostic" and terminal["error_code"] == "assistant_disabled"
