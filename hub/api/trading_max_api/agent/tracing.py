"""Local OpenTelemetry export for MaxAI runs."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import get_args

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.metrics import NoOpMeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from pydantic_ai.capabilities import Instrumentation
from pydantic_ai.models.instrumented import InstrumentationSettings
from trading_max.llm.model import PROVIDER_ERROR_CODES
from trading_max.stage_timing import measure_stages

from ..llm_routing import PROVIDER_REGISTRY
from ..models import AssistantReasoning
from ..valuation_drafts import DRAFT_BLOCK_REASONS
from .intent import _INTENTS, SELECTED_CARD

_MAX_BYTES = 160 * 1024 * 1024
_SEGMENT_BYTES = 1024 * 1024
_MODELS = {name for spec in PROVIDER_REGISTRY.values() for name in spec.models}
_TOOLS = {
    *_INTENTS,
    SELECTED_CARD,
    "load_capability",
    "connection_check",
    "read_observations",
    "get_valuation_basis",
    "get_operating_evidence",
    "get_expectations_and_changes",
    "get_market_references",
    "evaluate_valuation",
}
_RUNS = {"chat", "reading", "valuation", "probe", "diagnostic", "synthesis"}
_TIMINGS = (
    "thread_queue",
    "artifact_read",
    "calendar",
    "calendar_lookup",
    "event_index",
    "event_page",
    "listing",
    "listing_sources",
)
_PHASES = {
    "request",
    "first_event",
    "validation",
    "save",
    "terminal",
    "evidence",
    "presentation",
    "worker_finished",
    "tool_timeout",
    "partial_failure",
    "recovered",
}
_active: ContextVar[TurnTrace | None] = ContextVar("maxai_turn", default=None)
_REASONS = {*get_args(AssistantReasoning), "none", "default"}
_OUTCOMES = {"answered", "partial", "unable", "failed", "interrupted", "deferred"}
_ERRORS = PROVIDER_ERROR_CODES | {
    *DRAFT_BLOCK_REASONS,
    "assistant_reasoning_invalid",
    "assistant_tools_unsupported",
    "assistant_unavailable",
    "tool_timed_out",
    "valuation-draft-settings-changed",
    "valuation-draft-review-required",
    "valuation-evidence-unavailable",
    "conversation_id_invalid",
    "assistant_context_invalid",
    "assistant_busy",
    "assistant_disabled",
    "assistant_settings_changed",
    "assistant_consent_required",
    "assistant_failed",
    "assistant_timeout",
    "assistant_first_event_timeout",
    "assistant_limit_reached",
    "assistant_context_too_long",
    "assistant_snapshot_missing",
    "tool_data_integrity_error",
    "credential_store_unavailable",
    "provider_route_invalid",
    "provider_content_filtered",
    "model_turn_budget",
    "save_failed",
    "validation_failed",
    "cancelled",
}


def safe_error(code: str) -> str:
    return code if code in _ERRORS else "assistant_failed"


def _row(span: ReadableSpan) -> dict | None:
    attrs = span.attributes or {}
    stage = attrs.get("gen_ai.operation.name")
    if stage not in ("invoke_agent", "chat", "execute_tool"):
        if span.name not in _PHASES:
            return None
        stage = span.name
    row = {
        "trace_id": trace.format_trace_id(span.context.trace_id),
        "stage": stage,
        "time": datetime.fromtimestamp(span.end_time / 1e9, UTC).isoformat(timespec="milliseconds"),
        "duration_ms": round((span.end_time - span.start_time) / 1e6, 3),
    }
    if stage == "execute_tool":
        row["attempt"] = trace.format_span_id(span.context.span_id)
    if stage in {"worker_finished", "tool_timeout"}:
        row["attempt"] = trace.format_span_id(span.parent.span_id)
        if stage == "worker_finished":
            row["stages_ms"] = {k: round(attrs[k] * 1000, 3) for k in _TIMINGS if k in attrs}
    if stage in {"execute_tool", "worker_finished", "tool_timeout", "partial_failure", "recovered"}:
        tool = attrs.get("gen_ai.tool.name")
        row["tool"] = tool if tool in _TOOLS else "unknown"
    if span.status.status_code == trace.StatusCode.ERROR:
        row["error_code"] = (
            "validation_failed"
            if attrs.get("pydantic_ai.tool.failure_stage") == "validation"
            else "error"
        )
    if stage == "terminal":
        run = attrs.get("run")
        row["run"] = run if run in _RUNS else "chat"
        model = attrs.get("model")
        row["model"] = model if model in _MODELS else "other"
        reasoning = attrs.get("reasoning")
        row["reasoning"] = reasoning if reasoning in _REASONS else "default"
        outcome = attrs.get("outcome")
        row["outcome"] = outcome if outcome in _OUTCOMES else "failed"
    if code := attrs.get("error_code"):
        row["error_code"] = safe_error(code)
    return row


def _hour(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).strftime("chat-%Y%m%dT%H")


class ChatExporter(SpanExporter):
    def __init__(self, root: Path):
        self.directory = root / "logs" / "maxai"
        self.lock = threading.Lock()

    def prune(self) -> None:
        with self.lock, suppress(OSError):
            self._prune(time.time())

    def _prune(self, now: float) -> None:
        cutoff = _hour(now - 7 * 86400 + 3600)
        total = 0
        for path in sorted(self.directory.glob("chat-????????T??-????.jsonl"), reverse=True):
            total += path.stat().st_size
            if path.name < cutoff or total > _MAX_BYTES:
                path.unlink()

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        try:
            data = "".join(json.dumps(row) + "\n" for span in spans if (row := _row(span)))
            if data:
                with self.lock:
                    self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                    now = time.time()
                    prefix = _hour(now)
                    path = max(self.directory.glob(f"{prefix}-????.jsonl"), default=None)
                    if path is None:
                        path = self.directory / f"{prefix}-0000.jsonl"
                    elif path.stat().st_size + len(data) > _SEGMENT_BYTES:
                        path = self.directory / f"{prefix}-{int(path.stem[-4:]) + 1:04}.jsonl"
                    with path.open("a", encoding="utf-8") as output:
                        output.write(data)
                    self._prune(now)
        except (OSError, ValueError):
            return SpanExportResult.FAILURE
        return SpanExportResult.SUCCESS


def local_tracing(
    exporter: ChatExporter, service: str = "trading-max-api"
) -> tuple[TracerProvider, Instrumentation]:
    meters = NoOpMeterProvider()
    provider = TracerProvider(
        resource=Resource({"service.name": service}),
        sampler=ALWAYS_ON,
        shutdown_on_exit=False,
        meter_provider=meters,
    )
    provider.add_span_processor(BatchSpanProcessor(exporter, meter_provider=meters))

    instrumentation = Instrumentation(
        settings=InstrumentationSettings(
            tracer_provider=provider,
            meter_provider=meters,
            include_content=False,
            include_binary_content=False,
            include_model_request_parameters=False,
        )
    )
    return provider, instrumentation


@asynccontextmanager
async def chat_tracing(root: Path) -> AsyncIterator[Instrumentation]:
    exporter = ChatExporter(root)
    provider, instrumentation = local_tracing(exporter)

    async def expire() -> None:
        while True:
            await asyncio.to_thread(exporter.prune)
            await asyncio.sleep(3600)

    cleanup = asyncio.create_task(expire())
    try:
        yield instrumentation
    finally:
        cleanup.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup
        await asyncio.to_thread(provider.shutdown)


class TurnTrace:
    def __init__(self, instrumentation: Instrumentation | None = None, run: str = "chat"):
        self.capabilities = (instrumentation,) if instrumentation else ()
        self.tracer = instrumentation.settings.tracer if instrumentation else trace.NoOpTracer()
        self.started = time.time_ns()
        self.root = self.tracer.start_span("terminal", context=Context(), start_time=self.started)
        self.root.set_attribute("run", run)
        self.context = trace.set_span_in_context(self.root)
        self.error: str | None = None
        self.deferred = False

    @contextmanager
    def activate(self):
        token = _active.set(self)
        try:
            with trace.use_span(self.root, record_exception=False, set_status_on_exception=False):
                yield
        finally:
            _active.reset(token)

    def bind(self, bound):
        self.root.set_attribute("model", bound.model.model_name)
        effort = bound.settings.get("thinking")
        self.root.set_attribute("reasoning", "none" if effort is False else effort or "default")

    def tool_event(self, name: str, tool: str):
        self.tracer.start_span(
            name, context=self.context, attributes={"gen_ai.tool.name": tool}
        ).end()

    def phase(self, name: str):
        return self.tracer.start_as_current_span(
            name, context=self.context, record_exception=False, set_status_on_exception=False
        )

    def mark(self, name: str) -> None:
        self.tracer.start_span(name, context=self.context, start_time=self.started).end()

    def finish(self, outcome: str | None) -> None:
        self.root.set_attribute("outcome", "deferred" if self.deferred else outcome or "failed")
        if self.error:
            self.root.set_attribute("error_code", self.error)
        self.root.end()


def current_trace() -> TurnTrace | None:
    return _active.get()


@contextmanager
def tool_timing(tool: str):
    turn = current_trace()
    if turn is None or not turn.root.is_recording():
        yield None
        return
    started = time.time_ns()
    context = trace.set_span_in_context(trace.get_current_span())

    def report(name, attributes):
        turn.tracer.start_span(
            name,
            context=context,
            start_time=started,
            attributes={"gen_ai.tool.name": tool, **attributes},
        ).end()

    def finished(seconds):
        report("worker_finished", {k: seconds[k] for k in _TIMINGS if k in seconds})

    with measure_stages(finished):
        yield lambda: report("tool_timeout", {"error_code": "tool_timed_out"})


@contextmanager
def model_run(instrumentation: Instrumentation | None, run: str, model: str):
    from .runtime import error_code

    turn = TurnTrace(instrumentation, run)
    turn.root.set_attribute("model", model)
    outcome = "interrupted"
    try:
        with turn.activate():
            yield (instrumentation.settings, turn.mark) if instrumentation else None
        outcome = "answered"
    except Exception as exc:
        turn.error = error_code(exc)
        outcome = "failed"
        raise
    finally:
        turn.finish(outcome)
