from __future__ import annotations

import json
import time
from functools import partial
from pathlib import Path

import pytest
from pydantic import ValidationError
from trading_max.research import calendar
from trading_max_api.agent import toolbench, tools

from tools.assistant_eval_fixture import build_workspace_for_profile


@pytest.fixture(scope="module")
def state_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("toolbench") / "root"
    build_workspace_for_profile(root)
    return root


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[dict, str]:
    assert toolbench.main([*argv, "--json"]) == 0
    output = capsys.readouterr().out
    return json.loads(output), output


def test_every_tool_reports_cold_and_warm_stages_without_naming_the_security(
    state_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report, output = run(
        capsys, "--state-root", str(state_root), "--repeat", "1", "--ticker", "TEST"
    )
    assert set(report["tools"]) == set(toolbench.TOOLS)
    assert report["skipped"] == {}
    for modes in report["tools"].values():
        assert set(modes) == {"cold", "warm"}
        for summary in modes.values():
            assert set(summary["outcomes"]) <= {"ok", "partial"}
            assert set(summary["stages_ms"]) == set(toolbench.STAGES)
    assert "TEST" not in output
    assert "\u00a3" not in output


def test_security_tools_are_skipped_without_a_ticker(
    state_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report, _ = run(capsys, "--state-root", str(state_root), "--repeat", "1", "--mode", "warm")
    assert set(report["skipped"]) == toolbench.NEEDS_TICKER
    assert set(report["tools"]) == set(toolbench.TOOLS) - toolbench.NEEDS_TICKER


def test_missing_research_is_reported_as_unavailable(
    state_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report, output = run(
        capsys,
        "--state-root",
        str(state_root),
        "--repeat",
        "1",
        "--mode",
        "warm",
        "--ticker",
        "NOPE",
        "--listing",
        "US:NOPE",
        "--tool",
        "read_research_lens",
        "--tool",
        "research_earnings",
    )
    for modes in report["tools"].values():
        assert all(outcome.startswith("unavailable") for outcome in modes["warm"]["outcomes"])
    assert "NOPE" not in output


def test_setup_errors_name_only_the_error_class(
    state_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report, output = run(
        capsys,
        "--state-root",
        str(state_root),
        "--ticker",
        "bad ticker!",
        "--tool",
        "research_earnings",
        "--mode",
        "warm",
        "--repeat",
        "1",
    )
    assert report["tools"]["research_earnings"]["warm"]["outcomes"] == {"retry:arguments": 1}
    assert "bad ticker" not in output


def test_argument_errors_do_not_echo_the_arguments(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        toolbench.main(["--state-root", "/nowhere", "--tickre", "SECRETCO"])
    assert exit_info.value.code == 2
    assert "SECRETCO" not in capsys.readouterr().err


def test_slow_exchange_calendars_are_charged_to_the_calendar_stage(
    state_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = calendar.xcals.get_calendar

    def slow_calendar(*args, **kwargs):
        time.sleep(0.2)
        return original(*args, **kwargs)

    monkeypatch.setattr(calendar.xcals, "get_calendar", slow_calendar)
    registry = toolbench.RoleToolset(toolbench.build_assistant_toolset())
    deps = toolbench.open_hub(state_root).for_run()
    dispatch = partial(toolbench.dispatch_call, registry, "read_events")
    _, stages, outcome = toolbench.call_once(
        dispatch,
        deps,
        {"mode": "calendar", "scope": "invest", "start": "2026-01-01", "end": "2026-01-31"},
    )
    assert outcome in {"ok", "partial"}
    assert stages["calendar"] >= 0.2
    assert stages["calendar"] > stages["other"]


def test_dispatch_validates_dates_before_reading(state_root, monkeypatch):
    def unexpected_read(*_args, **_kwargs):
        pytest.fail("invalid date reached the reader")

    monkeypatch.setattr(tools, "_history_input", unexpected_read)
    with pytest.raises(ValidationError):
        tools.DecisionsArgs(scope="invest", range="1M", since="2026-02-30")
    assert tools.DecisionsArgs(scope="invest", range="1M", since="2024-02-29").since == "2024-02-29"
    registry = toolbench.RoleToolset(toolbench.build_assistant_toolset())
    deps = toolbench.open_hub(state_root).for_run()
    dispatch = partial(toolbench.dispatch_call, registry, "read_decisions")
    _, stages, outcome = toolbench.call_once(
        dispatch, deps, {"view": "recent", "scope": "invest", "range": "1M", "since": "2026-02-30"}
    )
    assert outcome == "retry:arguments"
    assert "thread_queue" not in stages


def test_dispatched_modes_separate_cold_and_same_turn_page(state_root, capsys):
    report, output = run(
        capsys,
        "--state-root",
        str(state_root),
        "--tool",
        "upcoming_events",
        "--mode",
        "all",
        "--repeat",
        "1",
        "--ticker",
        "TEST",
    )
    modes = report["tools"]["upcoming_events"]
    assert set(modes) == {"cold", "warm", "page"}
    for summary in modes.values():
        assert set(summary["outcomes"]) <= {"ok", "partial"}
        assert summary["stages_ms"]["thread_queue"]["p95"] > 0
    assert modes["cold"]["stages_ms"]["calendar"]["p95"] > 0
    assert modes["page"]["stages_ms"]["event_index"]["p95"] == 0
    assert "TEST" not in output


def test_dispatch_times_abandoned_worker_after_real_timeout(state_root):
    registry = toolbench.build_assistant_toolset()

    def slow_read(_ctx: tools.Context, args: tools.Scoped) -> tools.Json:
        time.sleep(0.12)
        return {"status": "ok"}

    del registry.tools["portfolio_overview"]
    registry.add_function(
        tools._async_tool(slow_read), name="portfolio_overview", takes_ctx=True, timeout=0.03
    )
    dispatch = partial(toolbench.dispatch_call, toolbench.RoleToolset(registry), "read_portfolio")
    deps = toolbench.open_hub(state_root).for_run()
    total, stages, outcome = toolbench.call_once(
        dispatch, deps, {"view": "overview", "scope": "invest"}
    )
    assert outcome == "retry:timeout"
    assert total < stages["worker_finished"]
    assert stages["worker_finished"] >= 0.12
