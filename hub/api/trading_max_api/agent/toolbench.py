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
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, timedelta
from functools import partial
from pathlib import Path
from time import perf_counter
from typing import Any, NoReturn

import exchange_calendars as xcals
from pydantic import ValidationError
from pydantic_ai import ModelRetry, RunContext, ToolFailed
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RunUsage
from trading_max.research.listing import resolved_quote_listing
from trading_max.stage_timing import measure_stages

from ..alert_monitor import LiveAlertStore
from ..artifacts import ArtifactStore
from ..research import ResearchLedger
from ..watchlist import WatchlistStore
from .deps import AssistantDeps, AssistantDepsFactory
from .events import EventArgs, UpcomingEventArgs
from .research_tools import SecurityArgs
from .tools import (
    PeriodArgs,
    ResearchArgs,
    RoleToolset,
    ToolArgumentValidationCapability,
    ValuationArgs,
    build_assistant_toolset,
)

TOOLS = (
    "upcoming_events",
    "news_and_events",
    "period_performance",
    "read_research_lens",
    "research_earnings",
    "read_valuation_evidence",
)
NEEDS_TICKER = frozenset({"read_research_lens", "research_earnings", "read_valuation_evidence"})
STAGES = (
    "thread_queue",
    "artifact_read",
    "listing",
    "listing_sources",
    "calendar",
    "calendar_lookup",
    "event_index",
    "event_page",
    "other",
)
_RETRY_OUTCOMES = {"tool_timed_out": "retry:timeout", "tool_invalid_arguments": "retry:arguments"}
type Sample = tuple[float, dict[str, float], str]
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
    if name in {"upcoming_events", "news_and_events"}:
        start, end = (
            (anchor, anchor + window) if name == "upcoming_events" else (anchor - window, anchor)
        )
        args = {"scope": options.scope, "start": start.isoformat(), "end": end.isoformat()}
        if options.market:
            args["market"] = options.market
        if options.event_ticker:
            args["ticker"] = options.ticker
        if name == "upcoming_events" and options.kind:
            args["kinds"] = options.kind
        return UpcomingEventArgs if name == "upcoming_events" else EventArgs, args
    if name == "period_performance":
        return PeriodArgs, {"scope": options.scope, "range": options.range}
    if name == "read_research_lens":
        return ResearchArgs, {
            "ticker": options.ticker,
            "lens": options.lens,
            "field": options.field,
        }
    if name == "research_earnings":
        return SecurityArgs, {"ticker": options.ticker}
    return ValuationArgs, {"ticker": options.ticker, "listing": listing}


def outcome_of(result: Any) -> str:
    if not isinstance(result, dict):
        return "ok"
    status = result.get("status")
    category = (result.get("quality") or {}).get("error_category")
    labels = [value for value in (status, category) if isinstance(value, str)]
    if not labels:
        return "ok"
    return ":".join(value if _LABEL.fullmatch(value) else "other" for value in labels)


async def dispatch_call(toolset: RoleToolset, name: str, ctx: RunContext, args: dict):
    tool = (await toolset.get_tools(ctx))[name]
    ctx = replace(ctx, tool_name=name, max_retries=tool.max_retries)
    try:
        validated = tool.args_validator.validate_python(args)
    except (ValidationError, ModelRetry) as error:
        validated = await ToolArgumentValidationCapability().on_tool_validate_error(
            ctx, call=ToolCallPart(name, args), tool_def=tool.tool_def, args=args, error=error
        )
    return await toolset.call_tool(name, validated, ctx, tool)


def call_once(
    function: Any, deps: AssistantDeps, arguments: Any, *, next_page: dict | None = None
) -> Sample:
    context = RunContext(deps=deps, model=_MODEL, usage=RunUsage(), max_retries=1)
    with measure_stages() as clock:
        started = perf_counter()
        try:
            result = function(context, arguments)
            if asyncio.iscoroutine(result):
                result = asyncio.run(result)
            outcome = outcome_of(result)
            if next_page is not None and isinstance(result, dict):
                cursor = (result.get("data") or {}).get("next_cursor")
                if isinstance(cursor, int):
                    next_page["cursor"] = cursor
        except ModelRetry as error:
            outcome = "retry"
            if error.message.startswith("{"):
                outcome = _RETRY_OUTCOMES.get(json.loads(error.message).get("error_code"), outcome)
        except ToolFailed:
            outcome = "failed"
        except Exception as error:
            outcome = type(error).__name__
        total = perf_counter() - started
        if clock.worker_started:
            clock.worker_finished.wait()
    stages = dict(clock.seconds)
    finished = clock.worker_finished_at - started if clock.worker_started else 0.0
    stages["other"] = max(0.0, max(total, finished) - sum(stages.values()))
    if outcome == "retry:timeout" and clock.worker_started:
        stages["worker_finished"] = finished
    return total, stages, outcome


def distribution(samples: Sequence[float]) -> dict[str, float]:
    ordered = sorted(value * 1000 for value in samples)
    p95 = ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]
    return {
        "p50": round(statistics.median(ordered), 1),
        "p95": round(p95, 1),
        "max": round(ordered[-1], 1),
    }


def summarise(runs: list[Sample]) -> dict[str, Any]:
    stages = {name: distribution([times.get(name, 0.0) for _, times, _ in runs]) for name in STAGES}
    late_finishes = [times["worker_finished"] for _, times, _ in runs if "worker_finished" in times]
    if late_finishes:
        stages["worker_finished"] = distribution(late_finishes)
    return {
        "runs": len(runs),
        "total_ms": distribution([total for total, _, _ in runs]),
        "stages_ms": stages,
        "outcomes": dict(Counter(outcome for _, _, outcome in runs)),
    }


def _cold_dispatch(root: Path, profile: str, name: str, args: dict) -> Sample:
    process = subprocess.run(
        [sys.executable, "-m", "trading_max_api.agent.toolbench", "--cold-worker"],
        input=json.dumps([str(root), profile, name, args]),
        capture_output=True,
        text=True,
    )
    if process.returncode:
        raise RuntimeError("cold benchmark worker failed")
    total, stages, outcome = json.loads(process.stdout)
    return total, stages, outcome


def _dispatcher(registry, name: str):
    return partial(dispatch_call, registry, name)


def benchmark(options: argparse.Namespace) -> dict[str, Any]:
    root = Path(options.state_root).expanduser()
    hub = open_hub(root, options.profile)
    probe = hub.for_run()
    if probe.manifest is None:
        raise SystemExit("toolbench: the state root has no published snapshot")
    anchor = probe.manifest.created_at.date()
    base = build_assistant_toolset()
    registry = RoleToolset(base, mint_facts=True)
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
        model, arguments = tool_arguments(name, anchor, options, listing)
        if options.dispatch:
            function = _dispatcher(registry, name)
            args = arguments
        else:
            function = base.tools[name].function
            args = model.model_validate(arguments)
        modes: dict[str, Any] = {}
        if options.mode in ("cold", "both", "all"):
            cold = []
            for _ in range(options.repeat):
                if options.dispatch:
                    cold.append(_cold_dispatch(root, options.profile, name, args))
                else:
                    clear_process_caches()
                    cold.append(
                        call_once(function, open_hub(root, options.profile).for_run(), args)
                    )
            modes["cold"] = summarise(cold)
        if options.mode in ("warm", "both", "all"):
            call_once(function, hub.for_run(), args)
            modes["warm"] = summarise(
                [call_once(function, hub.for_run(), args) for _ in range(options.repeat)]
            )
        if options.mode in ("page", "all") and "cursor" in model.model_fields:
            turn = hub.for_run()
            first = {**arguments, "limit": 1}
            second = first.copy()
            first_args = first if options.dispatch else model.model_validate(first)
            call_once(function, turn, first_args, next_page=second)
            if "cursor" in second:
                page = second if options.dispatch else model.model_validate(second)
                modes["page"] = summarise(
                    [call_once(function, turn, page) for _ in range(options.repeat)]
                )
        if not modes:
            report["skipped"][name] = "no next page"
            continue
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
    parser.add_argument("--mode", choices=("cold", "warm", "both", "page", "all"), default="both")
    parser.add_argument("--scope", default="household")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--range", default="1M")
    parser.add_argument("--ticker")
    parser.add_argument("--listing")
    parser.add_argument("--dispatch", action="store_true")
    parser.add_argument("--event-ticker", action="store_true")
    parser.add_argument("--market", choices=("US", "GB", "EA", "JP", "HK", "KR"))
    parser.add_argument(
        "--kind", action="append", choices=("macro", "earnings", "dividend", "exchange")
    )
    parser.add_argument("--field", choices=("earningsEvents",))
    parser.add_argument("--lens", default="overview")
    parser.add_argument("--profile", choices=("tuned", "legacy"), default="tuned")
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        if arguments == ["--cold-worker"]:
            root, profile, name, args = json.load(sys.stdin)
            registry = RoleToolset(build_assistant_toolset(), mint_facts=True)
            sample = call_once(
                _dispatcher(registry, name), open_hub(Path(root), profile).for_run(), args
            )
            sys.stdout.write(json.dumps(sample))
            return 0
        options = parser().parse_args(arguments)
        report = benchmark(options)
    except Exception as error:
        sys.stderr.write(f"toolbench: {type(error).__name__}\n")
        return 1
    sys.stdout.write((json.dumps(report, indent=1) if options.json else render(report)) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
