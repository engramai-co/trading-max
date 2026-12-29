"""Inspect local MaxAI timings or explicitly run a synthetic, metered chat diagnostic."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import closing, suppress
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import Literal

from pydantic_ai import Agent, AgentRunResultEvent, UsageLimits
from pydantic_ai.capabilities import Instrumentation
from trading_max.llm import build_model

from ..config import Settings
from ..credentials import default_credential_store
from ..provider_runtime import resolve_assistant_connection
from ..settings import SettingsRepository
from . import tracing
from .probe import PROBE_TIMEOUT_SECONDS
from .runtime import error_code, run_settings
from .service import FIRST_EVENT_TIMEOUT_SECONDS, BoundModel, _with_first_event_timeout

_LABELS = {
    "run": tracing._RUNS,
    "outcome": tracing._OUTCOMES,
    "model": tracing._MODELS | {"other"},
    "tool": tracing._TOOLS | {"unknown"},
    "reasoning": tracing._REASONS,
    "error_code": tracing._ERRORS | {"error"},
}


def _safe_row(row: dict) -> dict:
    safe = {key: row[key] for key, labels in _LABELS.items() if row.get(key) in labels}
    safe.update(
        trace_id=row["trace_id"],
        stage=row["stage"],
        duration_ms=float(row["duration_ms"]),
        time=datetime.fromisoformat(row["time"]).isoformat(),
    )
    if re.fullmatch("[0-9a-f]{16}", row.get("attempt", "")):
        safe["attempt"] = row["attempt"]
    if isinstance(stages := row.get("stages_ms"), dict):
        safe["stages_ms"] = {k: float(stages[k]) for k in tracing._TIMINGS if k in stages}
    return safe


def _rows(root: Path, trace_id: str | None) -> Iterator[dict]:
    directory = root / "logs" / "maxai"
    stages = tracing._PHASES | {"invoke_agent", "chat", "execute_tool"}
    failures = {"failed", "interrupted", "partial", "unable"}
    for path in sorted(directory.glob("chat-????????T??-????.jsonl"), reverse=True):
        try:
            lines = path.read_bytes().splitlines()
        except FileNotFoundError:
            continue
        for line in reversed(lines):
            with suppress(ValueError, KeyError, TypeError):
                row = json.loads(line)
                if not isinstance(row, dict) or row["stage"] not in stages:
                    continue
                if not re.fullmatch("[0-9a-f]{32}", row["trace_id"]):
                    continue
                if trace_id is None:
                    if row["stage"] != "terminal" or row["outcome"] not in failures:
                        continue
                elif row["trace_id"] != trace_id:
                    continue
                yield _safe_row(row)


async def probe(bind: Callable[[], Awaitable[BoundModel]], instrumentation: Instrumentation) -> int:
    trace = tracing.TurnTrace(instrumentation, "diagnostic")
    called = False
    complete = False

    def read_portfolio(view: Literal["overview"], scope: Literal["invest"]) -> dict:
        nonlocal called
        called = True
        return {"status": "ok", "data": {"example": "synthetic"}}

    try:
        bound = await bind()
        trace.bind(bound)
        agent = Agent(
            name="trading-max-diagnostic",
            tools=[read_portfolio],
            retries=0,
            capabilities=trace.capabilities,
        )
        trace.mark("request")
        with trace.activate():
            async with (
                bound.model,
                agent.run_stream_events(
                    "Call read_portfolio once with view overview and scope invest, then reply OK.",
                    model=bound.model,
                    model_settings={**bound.settings, "max_tokens": 1024},
                    cancellation_token=bound.cancellation_token,
                    usage_limits=UsageLimits(request_limit=2, tool_calls_limit=1),
                    timeout=PROBE_TIMEOUT_SECONDS,
                ) as events,
            ):
                async for event in _with_first_event_timeout(
                    events, FIRST_EVENT_TIMEOUT_SECONDS, trace
                ):
                    if isinstance(event, AgentRunResultEvent):
                        complete = (
                            called
                            and event.result.usage.requests == 2
                            and event.result.response.state == "complete"
                            and event.result.response.finish_reason
                            not in {"length", "content_filter", "error"}
                            and bool(event.result.output.strip())
                        )
        if not complete:
            trace.error = "assistant_tools_unsupported"
    except Exception as exc:
        trace.error = tracing.safe_error(error_code(exc))
    finally:
        trace.finish("failed" if trace.error else "answered" if complete else "interrupted")
    trace_id = f"{trace.root.get_span_context().trace_id:032x}"
    sys.stdout.write(json.dumps({"trace_id": trace_id, "error_code": trace.error}) + "\n")
    return int(bool(trace.error))


async def _diagnose(root: Path) -> int:
    async with tracing.chat_tracing(root) as instrumentation:
        with closing(SettingsRepository(root)) as preferences:

            async def bind():
                connection = await asyncio.to_thread(
                    resolve_assistant_connection,
                    Settings(root),
                    preferences,
                    default_credential_store(),
                    tier="complex",
                )
                model = build_model(
                    connection.to_model_connection(),
                    timeout_s=PROBE_TIMEOUT_SECONDS,
                    max_retries=0,
                    require_finish_reason=True,
                )
                return BoundModel(
                    model, run_settings(connection.reasoning), connection.cancellation_token
                )

            return await probe(bind, instrumentation)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Show the ten latest failed or incomplete MaxAI runs."
    )
    parser.add_argument("--state-root", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--trace-id", help="Show all stages of a single run")
    mode.add_argument(
        "--probe",
        action="store_true",
        help="Run the configured chat model on synthetic data (may incur charges)",
    )
    args = parser.parse_args(argv)
    args.state_root = args.state_root.expanduser().resolve()
    if args.probe:
        if not (args.state_root / "trading_max.db").is_file():
            parser.error("Choose an existing Hub state root")
        return asyncio.run(_diagnose(args.state_root))
    rows = _rows(args.state_root, args.trace_id)
    for row in sorted(rows, key=lambda r: r["time"]) if args.trace_id else islice(rows, 10):
        sys.stdout.write(json.dumps(row) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
