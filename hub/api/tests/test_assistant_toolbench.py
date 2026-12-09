from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from trading_max.research import calendar
from trading_max_api.agent import toolbench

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
            assert summary["outcomes"] == {"ok": 1}
            assert set(summary["stages_ms"]) == set(toolbench.STAGES)
    assert "TEST" not in output
    assert "\u00a3" not in output


def test_security_tools_are_skipped_without_a_ticker(
    state_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report, _ = run(capsys, "--state-root", str(state_root), "--repeat", "1", "--mode", "warm")
    assert set(report["skipped"]) == toolbench.NEEDS_TICKER
    assert set(report["tools"]) == set(toolbench.TOOLS) - toolbench.NEEDS_TICKER


def test_slow_exchange_calendars_are_charged_to_the_calendar_stage(
    state_root: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    original = calendar.xcals.get_calendar

    def slow_calendar(*args, **kwargs):
        time.sleep(0.2)
        return original(*args, **kwargs)

    monkeypatch.setattr(calendar.xcals, "get_calendar", slow_calendar)
    report, _ = run(
        capsys,
        "--state-root",
        str(state_root),
        "--repeat",
        "1",
        "--mode",
        "cold",
        "--tool",
        "upcoming_events",
    )
    stages = report["tools"]["upcoming_events"]["cold"]["stages_ms"]
    assert stages["calendar"]["p50"] >= 200
    assert stages["calendar"]["p50"] > 10 * stages["other"]["p50"]
