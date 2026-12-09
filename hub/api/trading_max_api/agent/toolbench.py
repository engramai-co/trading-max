"""Time MaxAI's slow-path tools on a Hub state root without calling a model.

Run it on an APFS clone of the state root (``cp -cR``): it opens the stores the way the Hub does.
Output names only tools, stages and outcome classes, never tickers, amounts or tool results.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import statistics
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path
from time import perf_counter
from typing import Any, NoReturn

import exchange_calendars as xcals
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RunUsage
from trading_max.research.listing import resolved_quote_listing
from trading_max.stage_timing import measure_stages

from ..alert_monitor import LiveAlertStore
from ..artifacts import ArtifactStore
from ..research import ResearchLedger
from ..watchlist import WatchlistStore
from .deps import AssistantDeps, AssistantDepsFactory
from .events import EventArgs
from .research_tools import SecurityArgs
from .tools import PeriodArgs, ResearchArgs, ValuationArgs, build_assistant_toolset

TOOLS = (
    "upcoming_events",
    "news_and_events",
    "period_performance",
    "read_research_lens",
    "research_earnings",
    "read_valuation_evidence",
)
NEEDS_TICKER = frozenset({"read_research_lens", "research_earnings", "read_valuation_evidence"})
STAGES = ("artifact_read", "calendar", "event_index", "other")
_LABEL = re.compile(r"[a-z_]{1,40}")
_MODEL = FunctionModel(lambda _messages, _info: ModelResponse(parts=[TextPart("")]))


def clear_process_caches() -> None:
    for module in list(sys.modules.values()):
        if not getattr(module, "__name__", "").startswith("trading_max"):
            continue
        for value in list(vars(module).values()):
            clear = getattr(value, "cache_clear", None)
            if callable(clear):
                clear()
    dispatcher = xcals.calendar_utils.global_calendar_dispatcher
    dispatcher._factory_output_cache.clear()


def open_hub(root: Path, profile: str) -> AssistantDepsFactory:
    store = ArtifactStore(root)
    research = ResearchLedger(store, WatchlistStore(root), LiveAlertStore(root))
    return AssistantDepsFactory(
        store=store,
        bind_price_series=research.bind_price_series,
        observed_prices=research.observed_prices,
        listing_markers=research.trade_markers,
        tool_profile=profile,
    )


def quote_listing(deps: AssistantDeps, ticker: str) -> str | None:
    venue = deps.selected_listing(ticker).venue()
    return None if venue.conflict else resolved_quote_listing(ticker, venue)


def tool_arguments(name: str, anchor: date, options: argparse.Namespace, listing: str | None):
    window = timedelta(days=options.days)
    if name == "upcoming_events":
        return EventArgs(
            scope=options.scope, start=anchor.isoformat(), end=(anchor + window).isoformat()
        )
    if name == "news_and_events":
        return EventArgs(
            scope=options.scope, start=(anchor - window).isoformat(), end=anchor.isoformat()
        )
    if name == "period_performance":
        return PeriodArgs(scope=options.scope, range=options.range)
    if name == "read_research_lens":
        return ResearchArgs(ticker=options.ticker, lens=options.lens)
    if name == "research_earnings":
        return SecurityArgs(ticker=options.ticker)
    return ValuationArgs(ticker=options.ticker, listing=listing)


def outcome_of(result: Any) -> str:
    if not isinstance(result, dict):
        return "ok"
    status = result.get("status")
    category = (result.get("quality") or {}).get("error_category")
    labels = [value for value in (status, category) if isinstance(value, str)]
    if not labels:
        return "ok"
    return ":".join(value if _LABEL.fullmatch(value) else "other" for value in labels)


def call_once(
    function: Any, deps: AssistantDeps, arguments: Any
) -> tuple[float, dict[str, float], str]:
    context = RunContext(deps=deps, model=_MODEL, usage=RunUsage())
    with measure_stages() as clock:
        started = perf_counter()
        try:
            result = function(context, arguments)
            if asyncio.iscoroutine(result):
                result = asyncio.run(result)
            outcome = outcome_of(result)
        except ModelRetry:
            outcome = "retry"
        except Exception as error:
            outcome = type(error).__name__
        total = perf_counter() - started
    stages = dict(clock.seconds)
    stages["other"] = max(0.0, total - sum(stages.values()))
    return total, stages, outcome


def distribution(samples: Sequence[float]) -> dict[str, float]:
    ordered = sorted(value * 1000 for value in samples)
    p95 = ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]
    return {
        "p50": round(statistics.median(ordered), 1),
        "p95": round(p95, 1),
        "max": round(ordered[-1], 1),
    }


def summarise(runs: list[tuple[float, dict[str, float], str]]) -> dict[str, Any]:
    return {
        "runs": len(runs),
        "total_ms": distribution([total for total, _, _ in runs]),
        "stages_ms": {
            name: distribution([stages.get(name, 0.0) for _, stages, _ in runs]) for name in STAGES
        },
        "outcomes": dict(Counter(outcome for _, _, outcome in runs)),
    }


def benchmark(options: argparse.Namespace) -> dict[str, Any]:
    root = Path(options.state_root).expanduser()
    probe = open_hub(root, options.profile).for_run()
    if probe.manifest is None:
        raise SystemExit("toolbench: the state root has no published snapshot")
    anchor = probe.manifest.created_at.date()
    functions = {name: tool.function for name, tool in build_assistant_toolset().tools.items()}
    report: dict[str, Any] = {"tools": {}, "skipped": {}}
    for name in options.tool or TOOLS:
        if name in NEEDS_TICKER and not options.ticker:
            report["skipped"][name] = "needs --ticker"
            continue
        listing = None
        if name == "read_valuation_evidence":
            listing = options.listing or quote_listing(probe, options.ticker)
            if listing is None:
                report["skipped"][name] = "no quote listing; pass --listing"
                continue
        arguments = tool_arguments(name, anchor, options, listing)
        modes: dict[str, Any] = {}
        if options.mode in ("cold", "both"):
            cold = []
            for _ in range(options.repeat):
                clear_process_caches()
                cold.append(
                    call_once(functions[name], open_hub(root, options.profile).for_run(), arguments)
                )
            modes["cold"] = summarise(cold)
        if options.mode in ("warm", "both"):
            hub = open_hub(root, options.profile)
            call_once(functions[name], hub.for_run(), arguments)
            modes["warm"] = summarise(
                [
                    call_once(functions[name], hub.for_run(), arguments)
                    for _ in range(options.repeat)
                ]
            )
        report["tools"][name] = modes
    return report


def render(report: dict[str, Any]) -> str:
    lines = []
    for name, modes in report["tools"].items():
        for mode, summary in modes.items():
            parts = [f"{name} {mode} runs={summary['runs']}"]
            for label, dist in (("total", summary["total_ms"]), *summary["stages_ms"].items()):
                parts.append(f"{label}={dist['p50']}/{dist['p95']}/{dist['max']}ms")
            parts.append("outcomes=" + ",".join(f"{k}:{v}" for k, v in summary["outcomes"].items()))
            lines.append(" ".join(parts))
    lines.extend(f"{name} skipped: {reason}" for name, reason in report["skipped"].items())
    return "\n".join(lines)


class _QuietParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, f"{self.prog}: invalid arguments, see --help\n")


def parser() -> argparse.ArgumentParser:
    parser = _QuietParser(prog="python -m trading_max_api.agent.toolbench")
    parser.add_argument("--state-root", required=True)
    parser.add_argument("--tool", action="append", choices=TOOLS)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--mode", choices=("cold", "warm", "both"), default="both")
    parser.add_argument("--scope", default="household")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--range", default="1M")
    parser.add_argument("--ticker")
    parser.add_argument("--listing")
    parser.add_argument("--lens", default="overview")
    parser.add_argument("--profile", choices=("tuned", "legacy"), default="tuned")
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    options = parser().parse_args(argv)
    try:
        report = benchmark(options)
    except Exception as error:
        sys.stderr.write(f"toolbench: {type(error).__name__}\n")
        return 1
    sys.stdout.write((json.dumps(report, indent=1) if options.json else render(report)) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
