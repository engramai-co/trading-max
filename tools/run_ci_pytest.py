"""Run pytest with optional deterministic sharding and GitHub step summary durations."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from zlib import crc32

import pytest

UPGRADE_SHARD_SEED = 19999


@dataclass
class TestTiming:
    nodeid: str
    setup_seconds: float = 0.0
    call_seconds: float = 0.0
    teardown_seconds: float = 0.0
    outcome: str = "passed"

    @property
    def total_seconds(self) -> float:
        return self.setup_seconds + self.call_seconds + self.teardown_seconds


def select_shard_indices(total_items: int, shard_index: int, shard_count: int) -> list[int]:
    if total_items < 0:
        raise ValueError("total_items must be non-negative")
    if shard_count < 1:
        raise ValueError("shard_count must be at least 1")
    if not 1 <= shard_index <= shard_count:
        raise ValueError(f"shard_index must be between 1 and {shard_count}")
    target = shard_index - 1
    return [index for index in range(total_items) if index % shard_count == target]


def select_shard_positions(
    nodeids: Sequence[str],
    shard_index: int,
    shard_count: int,
) -> list[int]:
    ranks = select_shard_indices(len(nodeids), shard_index, shard_count)
    if all(nodeid.startswith("hub/api/tests/test_local_upgrade.py::") for nodeid in nodeids):
        return [
            index
            for index, nodeid in enumerate(nodeids)
            if crc32(nodeid.encode(), UPGRADE_SHARD_SEED) % shard_count == shard_index - 1
        ]
    ordered_positions = sorted(range(len(nodeids)), key=lambda index: nodeids[index])
    selected = {ordered_positions[rank] for rank in ranks}
    return [index for index in range(len(nodeids)) if index in selected]


def escape_markdown_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("`", "'").replace("\n", " ")


def render_summary(
    *,
    label: str,
    timings: Sequence[TestTiming],
    total_collected: int,
    selected_count: int,
    exitstatus: int,
    durations_limit: int,
    shard_index: int | None = None,
    shard_count: int | None = None,
) -> str:
    passed = sum(1 for item in timings if item.outcome in {"passed", "xpass"})
    failed = sum(1 for item in timings if item.outcome == "failed")
    errors = sum(1 for item in timings if item.outcome == "error")
    skipped = sum(1 for item in timings if item.outcome in {"skipped", "xfail"})
    total_seconds = sum(item.total_seconds for item in timings)

    if shard_index is not None and shard_count is not None:
        scope = f"Shard {shard_index}/{shard_count} ({selected_count}/{total_collected} tests)"
    else:
        scope = f"{selected_count} tests"

    lines = [
        f"### {label}",
        "",
        (
            f"{scope} | {passed} passed, {failed} failed, {errors} errors, "
            f"{skipped} skipped | {total_seconds:.2f}s cumulative | exit {exitstatus}"
        ),
        "",
    ]

    ranked = sorted(timings, key=lambda item: (-item.total_seconds, item.nodeid))
    slowest = ranked if durations_limit == 0 else ranked[:durations_limit]
    if slowest:
        heading = (
            f"Slowest {len(slowest)} tests:"
            if durations_limit > 0
            else f"All {len(slowest)} test durations:"
        )
        lines.extend(
            [
                heading,
                "",
                "| Rank | Total (s) | Setup (s) | Call (s) | Teardown (s) | Outcome | Test |",
                "| ---: | ---: | ---: | ---: | ---: | --- | --- |",
            ]
        )
        for rank, timing in enumerate(slowest, start=1):
            node = escape_markdown_cell(timing.nodeid)
            lines.append(
                f"| {rank} | {timing.total_seconds:.2f} | {timing.setup_seconds:.2f} | "
                f"{timing.call_seconds:.2f} | {timing.teardown_seconds:.2f} | "
                f"{timing.outcome} | `{node}` |"
            )
        lines.append("")
    else:
        lines.extend(["No test durations recorded.", ""])

    return "\n".join(lines) + "\n"


class CIPytestPlugin:
    def __init__(
        self,
        *,
        label: str,
        durations_limit: int,
        summary_file: Path | None,
        shard_index: int | None,
        shard_count: int | None,
    ) -> None:
        self.label = label
        self.durations_limit = durations_limit
        self.summary_file = summary_file
        self.shard_index = shard_index
        self.shard_count = shard_count
        self.total_collected = 0
        self.selected_count = 0
        self.timings: dict[str, TestTiming] = {}

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(
        self,
        config: pytest.Config,
        items: list[pytest.Item],
    ) -> None:
        self.total_collected = len(items)
        if self.shard_index is None or self.shard_count is None:
            self.selected_count = len(items)
            return
        selected_indices = set(
            select_shard_positions(
                [item.nodeid for item in items],
                self.shard_index,
                self.shard_count,
            )
        )
        selected: list[pytest.Item] = []
        deselected: list[pytest.Item] = []
        for index, item in enumerate(items):
            if index in selected_indices:
                selected.append(item)
            else:
                deselected.append(item)
        if deselected:
            config.hook.pytest_deselected(items=deselected)
        items[:] = selected
        self.selected_count = len(selected)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        timing = self.timings.setdefault(report.nodeid, TestTiming(nodeid=report.nodeid))
        duration = float(getattr(report, "duration", 0.0) or 0.0)
        wasxfail = getattr(report, "wasxfail", None) is not None

        if report.when == "setup":
            timing.setup_seconds += duration
            if report.outcome == "failed":
                timing.outcome = "error"
            elif report.outcome == "skipped":
                timing.outcome = "xfail" if wasxfail else "skipped"
        elif report.when == "call":
            timing.call_seconds += duration
            if report.outcome == "failed":
                timing.outcome = "failed"
            elif report.outcome == "skipped":
                timing.outcome = "xfail" if wasxfail else "skipped"
            elif report.outcome == "passed":
                timing.outcome = "xpass" if wasxfail else "passed"
        elif report.when == "teardown":
            timing.teardown_seconds += duration
            if report.outcome == "failed" and timing.outcome not in {"failed", "error"}:
                timing.outcome = "error"

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        if self.summary_file is None or getattr(session.config.option, "collectonly", False):
            return
        markdown = render_summary(
            label=self.label,
            timings=list(self.timings.values()),
            total_collected=self.total_collected,
            selected_count=self.selected_count,
            exitstatus=int(exitstatus),
            durations_limit=self.durations_limit,
            shard_index=self.shard_index,
            shard_count=self.shard_count,
        )
        self.summary_file.parent.mkdir(parents=True, exist_ok=True)
        with self.summary_file.open("a", encoding="utf-8") as handle:
            handle.write(markdown)


def _has_flag(args: Sequence[str], flag: str) -> bool:
    prefix = f"{flag}="
    return any(arg == flag or arg.startswith(prefix) for arg in args)


def _is_collect_only(args: Sequence[str]) -> bool:
    return any(arg in {"--collect-only", "--co"} for arg in args)


def build_pytest_args(pytest_args: Sequence[str], durations_limit: int) -> list[str]:
    result = list(pytest_args)
    if not _is_collect_only(result) and not _has_flag(result, "--durations"):
        result.insert(0, f"--durations={durations_limit}")
    return result


def parse_cli_args(argv: Sequence[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(
        description="Run pytest with optional deterministic sharding and step summary durations.",
    )
    parser.add_argument("--label", default="Pytest")
    parser.add_argument("--durations", type=int, default=25)
    parser.add_argument("--shard-index", type=int, default=None)
    parser.add_argument("--shard-count", type=int, default=None)
    parser.add_argument("--workers", type=int, choices=(1, 2, 3), default=1)
    parser.add_argument("--summary-file", type=Path, default=None)

    if "--" in argv:
        split_at = argv.index("--")
        parsed = parser.parse_args(list(argv[:split_at]))
        pytest_args = list(argv[split_at + 1 :])
    else:
        parsed, pytest_args = parser.parse_known_args(list(argv))

    if parsed.durations < 0:
        parser.error("--durations must be non-negative")
    if (parsed.shard_index is None) != (parsed.shard_count is None):
        parser.error("--shard-index and --shard-count must be provided together")
    if parsed.workers > 1 and parsed.shard_index is None:
        parser.error("--workers requires a shard")
    if parsed.shard_index is not None and parsed.shard_count is not None:
        try:
            select_shard_indices(0, parsed.shard_index, parsed.shard_count)
        except ValueError as exc:
            parser.error(str(exc))

    return parsed, pytest_args


def run_workers(parsed: argparse.Namespace, args: list[str], summary: Path | None) -> int:
    with TemporaryDirectory(prefix="ci-") as tmp:
        lanes = [
            Path(tmp) / str(parsed.shard_index + i * parsed.shard_count)
            for i in range(parsed.workers)
        ]

        def run(lane: Path) -> int:
            lane.mkdir()
            command = [
                sys.executable,
                str(Path(__file__).resolve()),
                "--label",
                parsed.label,
                "--shard-index",
                lane.name,
                "--shard-count",
                str(parsed.workers * parsed.shard_count),
                "--durations",
                str(parsed.durations),
                "--summary-file",
                str(lane / "summary"),
                "--",
                "--basetemp",
                str(lane / "files"),
                "-o",
                f"cache_dir={lane / 'cache'}",
                *args,
            ]
            with (lane / "log").open("wb") as log:
                return subprocess.run(  # noqa: S603
                    command,
                    env={**os.environ, "TRADING_MAX_CI_PORT_CLAIMS": tmp},
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=False,
                ).returncode

        with ThreadPoolExecutor(max_workers=parsed.workers) as pool:
            codes = list(pool.map(run, lanes))
        for lane in lanes:
            print((lane / "log").read_text(errors="replace"), end="")
            if summary is not None and (lane / "summary").exists():
                summary.parent.mkdir(parents=True, exist_ok=True)
                with summary.open("a", encoding="utf-8") as output:
                    output.write((lane / "summary").read_text(encoding="utf-8"))
        return next((code for code in codes if code), 0)


def _normalize_sys_path() -> None:
    tools_dir = Path(__file__).resolve().parent
    repo_root = tools_dir.parent
    if sys.path and Path(sys.path[0]).resolve() == tools_dir:
        sys.path[0] = str(repo_root)


def main(argv: Sequence[str] | None = None) -> int:
    _normalize_sys_path()
    parsed, raw_pytest_args = parse_cli_args(sys.argv[1:] if argv is None else argv)
    summary_file = parsed.summary_file
    if summary_file is None:
        env_summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if env_summary:
            summary_file = Path(env_summary)
    if parsed.workers > 1:
        return run_workers(parsed, raw_pytest_args, summary_file)

    plugin = CIPytestPlugin(
        label=parsed.label,
        durations_limit=parsed.durations,
        summary_file=summary_file,
        shard_index=parsed.shard_index,
        shard_count=parsed.shard_count,
    )
    pytest_args = build_pytest_args(raw_pytest_args, parsed.durations)
    return int(pytest.main(pytest_args, plugins=[plugin]))


if __name__ == "__main__":
    raise SystemExit(main())
