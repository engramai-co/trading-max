"""Local OpenTelemetry export for MaxAI chat turns."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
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

from ..llm_routing import PROVIDER_REGISTRY
from ..models import AssistantReasoning
from .intent import _INTENTS, SELECTED_CARD

_MAX_BYTES = 160 * 1024 * 1024
_SEGMENT_BYTES = 1024 * 1024
_MODELS = {name for spec in PROVIDER_REGISTRY.values() for name in spec.models}
_TOOLS = {*_INTENTS, SELECTED_CARD, "load_capability"}
_REASONS = {*get_args(AssistantReasoning), "none", "default"}
_OUTCOMES = {"answered", "partial", "unable", "failed", "interrupted", "deferred"}
_ERRORS = frozenset(
    [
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
        "provider_not_configured",
        "provider_auth_failed",
        "provider_model_rejected",
        "provider_route_invalid",
        "provider_rate_limited",
        "provider_unavailable",
        "provider_content_filtered",
        "provider_invalid_output",
        "provider_circuit_open",
        "model_concurrency_limit",
        "model_rate_limit",
        "model_daily_limit",
        "model_monthly_limit",
        "model_price_unknown",
        "model_turn_budget",
        "save_failed",
        "validation_failed",
        "cancelled",
    ]
)


def _row(span: ReadableSpan) -> dict | None:
    attrs = span.attributes or {}
    stage = attrs.get("gen_ai.operation.name")
    if stage not in ("invoke_agent", "chat", "execute_tool"):
        if span.name not in ("request", "first_event", "validation", "save", "terminal"):
            return None
        stage = span.name
    row = {
        "trace_id": trace.format_trace_id(span.context.trace_id),
        "stage": stage,
        "time": datetime.fromtimestamp(span.end_time / 1e9, UTC).isoformat(timespec="milliseconds"),
        "duration_ms": round((span.end_time - span.start_time) / 1e6, 3),
    }
    if stage == "execute_tool":
        tool = attrs.get("gen_ai.tool.name")
        row["tool"] = tool if tool in _TOOLS else "unknown"
    if span.status.status_code == trace.StatusCode.ERROR:
        row["error_code"] = (
            "validation_failed"
            if attrs.get("pydantic_ai.tool.failure_stage") == "validation"
            else "error"
        )
    if stage == "terminal":
        model = attrs.get("model")
        row["model"] = model if model in _MODELS else "other"
        reasoning = attrs.get("reasoning")
        row["reasoning"] = reasoning if reasoning in _REASONS else "default"
        outcome = attrs.get("outcome")
        row["outcome"] = outcome if outcome in _OUTCOMES else "failed"
    if code := attrs.get("error_code"):
        row["error_code"] = code if code in _ERRORS else "assistant_failed"
    return row


def _hour(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).strftime("chat-%Y%m%dT%H")


class ChatExporter(SpanExporter):
    def __init__(self, root: Path):
        self.directory = root / "diagnostics" / "maxai"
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


@asynccontextmanager
async def chat_tracing(root: Path) -> AsyncIterator[Instrumentation]:
    exporter = ChatExporter(root)
    meters = NoOpMeterProvider()
    provider = TracerProvider(
        resource=Resource({"service.name": "trading-max-api"}),
        sampler=ALWAYS_ON,
        shutdown_on_exit=False,
        meter_provider=meters,
    )
    provider.add_span_processor(BatchSpanProcessor(exporter, meter_provider=meters))

    async def expire() -> None:
        while True:
            await asyncio.to_thread(exporter.prune)
            await asyncio.sleep(3600)

    cleanup = asyncio.create_task(expire())
    try:
        yield Instrumentation(
            settings=InstrumentationSettings(
                tracer_provider=provider,
                meter_provider=meters,
                include_content=False,
                include_binary_content=False,
                include_model_request_parameters=False,
            )
        )
    finally:
        cleanup.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup
        await asyncio.to_thread(provider.shutdown)


class TurnTrace:
    def __init__(self, instrumentation: Instrumentation | None = None):
        self.tracer = instrumentation.settings.tracer if instrumentation else trace.NoOpTracer()
        self.started = time.time_ns()
        self.root = self.tracer.start_span("terminal", context=Context(), start_time=self.started)
        self.context = trace.set_span_in_context(self.root)
        self.error: str | None = None
        self.deferred = False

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
