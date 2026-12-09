"""Serve the assistant over the Vercel AI SDK protocol.

Pydantic AI's `VercelAIAdapter` parses requests, runs the agent, streams events
and keeps the conversation in the store. This module binds the user's model,
the run's data snapshot and limits, and keeps upstream error text out of the
stream.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, get_args
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import anyio
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PrivateAttr, ValidationError
from pydantic_ai import Agent, AgentRunResultEvent, CancellationToken, DeferredToolResults
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import RunCancelled, RunTimedOut
from pydantic_ai.messages import (
    FinalResultEvent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    ToolAvailabilityDeltaPart,
    UserPromptPart,
)
from pydantic_ai.models import Model
from pydantic_ai.settings import ModelSettings
from pydantic_ai.ui._adapter import get_ui_message_id
from pydantic_ai.ui.vercel_ai import VercelAIAdapter, VercelAIEventStream
from pydantic_ai.ui.vercel_ai.response_types import BaseChunk, ErrorChunk
from pydantic_ai.usage import RunUsage
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send
from trading_max.infrastructure import ArtifactIntegrityError, SnapshotIntegrityError
from trading_max.reference.indices import IndexScope

from ..llm_routing import AssistantTier, ChatRoute
from ..models import AssistantReasoning
from .cache import TurnSnapshotCache
from .deps import AccountScope, ToolBindings, ToolProfile
from .insights import CalendarDay
from .research_tools import SeriesId
from .roles import PageRole, RoleContext
from .runtime import USAGE_LIMITS, FirstModelEventTimedOut, TurnLimits, error_code, run_context
from .store import SqliteConversationStore
from .tools import Lens, Listing, PageRange, Ticker

LOGGER = logging.getLogger("trading_max.assistant")
SDK_VERSION = 7
RUN_TIMEOUT_SECONDS = 90.0
FIRST_EVENT_TIMEOUT_SECONDS = 20.0
_MODEL_STREAM_EVENTS = (
    PartStartEvent,
    PartDeltaEvent,
    PartEndEvent,
    FinalResultEvent,
    AgentRunResultEvent,
)
CONVERSATION_SCOPE = "workspace"
CONVERSATION_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
ChatFormat = Literal["prose", "references"]
type ChartRange = Literal["5D", "3Y", "5Y", "MAX"]
type ResearchWorkspaceLens = Literal["constituents", "tracking", "peers"]
PageHint = Literal[
    "overview", "holdings", "analytics", "sectors", "research", "review", "health", "settings"
]
DEFAULT_TIMEZONE = "Europe/London"
LIST_LIMIT = 100
MAX_ACTIVE_RUNS = 2
_VALID_REASONING = frozenset(get_args(AssistantReasoning))


class AssistantUnavailable(RuntimeError):
    """The assistant cannot run: disabled, consent missing or no usable model."""

    def __init__(self, code: str, status_code: int = 409) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class BoundModel:
    model: Model
    settings: ModelSettings
    cancellation_token: CancellationToken | None = None
    capabilities: tuple[AbstractCapability[Any], ...] = ()


class DepsForRun(Protocol):
    def __call__(self, page_hint: str | None, timezone: str | None) -> Any: ...


class ChatObservation(BaseModel):
    """Identifiers and dates of the observation already visible in the workspace."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "earnings",
        "ex_dividend",
        "dividend_pay",
        "dividend",
        "rating_change",
        "filing",
        "macro",
        "price_key_moments",
        "research_position",
        "research_earnings",
        "research_headline",
        "news_and_events",
        "upcoming_events",
        "decision",
    ]
    evidence_id: str | None = Field(
        default=None, alias="evidenceId", pattern=r"^ev_[a-zA-Z0-9_-]{1,80}$"
    )
    key: str | None = Field(default=None, pattern=r"^[a-f0-9]{20}$")
    field: str | None = Field(
        default=None, pattern=r"^/(?:status|data(?:/[A-Za-z0-9_.~=-]+)+)$", max_length=160
    )
    date: CalendarDay | None = None
    end: CalendarDay | None = None
    instant: AwareDatetime | None = None
    side: Literal["buy", "sell"] | None = None
    ordinal: int | None = Field(default=None, strict=True, ge=0, lt=2000)

    def describe(self) -> str:
        details = [self.kind, self.side, self.evidence_id, self.key, self.field]
        if self.date:
            details.append(
                f"{self.date} to {self.end}" if self.end and self.end != self.date else self.date
            )
        if self.instant:
            details.append(self.instant.isoformat())
        if self.ordinal is not None:
            details.append(f"ordinal {self.ordinal}")
        return ", ".join(filter(None, details))


class ChatContext(BaseModel):
    """What the page shows, sent by the web app beside the Vercel AI SDK fields."""

    model_config = ConfigDict(extra="forbid")

    _reading: tuple[PageRole, RoleContext] | None = PrivateAttr(default=None)
    role: str | None = Field(default=None, max_length=64)
    snapshot_id: str | None = Field(
        default=None, alias="snapshotId", max_length=100, pattern=r"^[A-Za-z0-9_-]+$"
    )
    object: dict[str, Any] | None = Field(default=None, max_length=20)
    page: PageHint | None = None
    scope: AccountScope | None = None
    range: PageRange | ChartRange | None = None
    ticker: Ticker | None = None
    listing: Listing | None = None
    published_series_id: SeriesId | None = Field(default=None, alias="publishedSeriesId")
    lens: Lens | ResearchWorkspaceLens | None = None
    benchmark: Literal["VOO", "QQQ", "VT", "ALL"] | None = None
    start: CalendarDay | None = None
    end: CalendarDay | None = None
    index_id: str | None = Field(default=None, alias="indexId", pattern=r"^[a-z0-9-]{1,64}$")
    market: IndexScope | None = None
    horizon: Literal["20_sessions", "to_date"] | None = None
    habit: Literal["before_earnings", "basket_buy", "untraded_fall"] | None = None
    timezone: str | None = Field(default=None, max_length=64)
    observation: ChatObservation | None = None


class _SanitizedEventStream(VercelAIEventStream):
    async def handle_tool_availability_delta(self, event: Any) -> AsyncIterator[BaseChunk]:
        if False:
            yield

    async def encode_stream(self, stream: AsyncIterator[BaseChunk]) -> AsyncIterator[str]:
        try:
            async for event in stream:
                yield self.encode_event(event)
        finally:
            with anyio.CancelScope(shield=True):
                await _aclose(stream)

    def streaming_response(self, stream: AsyncIterator[BaseChunk]) -> StreamingResponse:
        return _ClosingStreamingResponse(
            self.encode_stream(stream),
            headers=self.response_headers,
            media_type=self.content_type,
        )

    async def on_cancelled(self, cancelled: RunCancelled) -> AsyncIterator[BaseChunk]:
        if isinstance(cancelled, RunTimedOut):
            code = error_code(cancelled)
            LOGGER.warning(
                "assistant run failed",
                extra={"error_code": code, "error_type": type(cancelled).__name__},
            )
            yield ErrorChunk(error_text=code)
            return
        async for chunk in super().on_cancelled(cancelled):
            yield chunk

    async def on_error(self, error: Exception) -> AsyncIterator[BaseChunk]:
        code = error_code(error)
        LOGGER.warning(
            "assistant run failed",
            extra={"error_code": code, "error_type": type(error).__name__},
        )
        async for chunk in super().on_error(error):
            yield ErrorChunk(error_text=code) if isinstance(chunk, ErrorChunk) else chunk


async def _with_first_event_timeout(
    stream: AsyncIterator[Any],
    timeout_seconds: float,
) -> AsyncIterator[Any]:
    ait = aiter(stream)
    deadline = time.monotonic() + timeout_seconds
    saw_model_event = False
    try:
        while True:
            if saw_model_event:
                try:
                    event = await anext(ait)
                except StopAsyncIteration:
                    return
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FirstModelEventTimedOut()
                try:
                    with anyio.move_on_after(remaining) as scope:
                        event = await anext(ait)
                except StopAsyncIteration:
                    return
                if scope.cancelled_caught:
                    raise FirstModelEventTimedOut()
                if isinstance(event, _MODEL_STREAM_EVENTS):
                    saw_model_event = True
            yield event
    finally:
        aclose = getattr(ait, "aclose", None)
        if aclose is not None:
            with anyio.CancelScope(shield=True):
                await aclose()


def _strip_internal_deltas(messages: Sequence[ModelMessage]) -> list[ModelMessage]:
    projected: list[ModelMessage] = []
    for message in messages:
        if isinstance(message, ModelRequest):
            kept = [
                part for part in message.parts if not isinstance(part, ToolAvailabilityDeltaPart)
            ]
            if kept:
                projected.append(
                    replace(message, parts=kept) if len(kept) != len(message.parts) else message
                )
        else:
            projected.append(message)
    return projected


def _turn_context_metadata(context: ChatContext, snapshot_id: str | None) -> dict[str, Any] | None:
    """Persist the validated page and selected object with the user message."""
    data = context.model_dump(
        mode="json",
        by_alias=True,
        exclude_none=True,
        exclude={"timezone", "snapshot_id"},
    )
    if not data:
        return None
    if context._reading and (selected_scope := getattr(context._reading[1], "scope", None)):
        data["scope"] = selected_scope
    if snapshot_id:
        data["snapshotId"] = snapshot_id
    return data


@dataclass
class _Adapter(VercelAIAdapter):
    turn_context: dict[str, Any] | None = None
    first_event_timeout: float | None = None
    deadline: float | None = None

    def build_event_stream(self) -> _SanitizedEventStream:
        return _SanitizedEventStream(
            self.run_input,
            accept=self.accept,
            sdk_version=self.sdk_version,
            server_message_id=self.server_message_id,
            manage_system_prompt=self.manage_system_prompt,
        )

    def run_stream_native(self, **kwargs: Any) -> AsyncIterator[Any]:
        if self.deadline is not None:
            kwargs["timeout"] = max(0.0, self.deadline - time.monotonic())
        stream = super().run_stream_native(**kwargs)
        if self.first_event_timeout is None:
            return stream
        return _with_first_event_timeout(stream, self.first_event_timeout)

    def sanitize_messages(
        self,
        messages: Sequence[ModelMessage],
        *,
        deferred_tool_results: DeferredToolResults | None = None,
    ) -> list[ModelMessage]:
        sanitized = super().sanitize_messages(messages, deferred_tool_results=deferred_tool_results)
        for message in sanitized:
            if isinstance(message, ModelRequest):
                kept = (
                    {k: v for k, v in message.metadata.items() if k == "__pydantic_ai__"}
                    if message.metadata
                    else {}
                )
                if self.turn_context and any(
                    isinstance(part, UserPromptPart) for part in message.parts
                ):
                    kept["turnContext"] = dict(self.turn_context)
                message.metadata = kept or None
        return sanitized


def _timezone(value: str | None) -> ZoneInfo:
    if value and len(value) <= 64:
        try:
            return ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            pass
    return ZoneInfo(DEFAULT_TIMEZONE)


def _check_conversation_id(conversation_id: str) -> None:
    if not CONVERSATION_ID.fullmatch(conversation_id):
        raise HTTPException(status_code=404, detail={"code": "conversation_not_found"})


def _context(body: dict[str, Any], request: Request) -> ChatContext:
    raw = body.get("context")
    if raw is None:
        raw = {
            key: value
            for key, value in (
                ("page", request.query_params.get("page")),
                ("timezone", request.query_params.get("tz")),
            )
            if value
        }
    try:
        context = ChatContext.model_validate(raw)
        if context.page not in {"research", "sectors"} and context.range in {
            "5D",
            "3Y",
            "5Y",
            "MAX",
        }:
            raise ValueError("Unsupported chart range")
        if context.page != "research" and context.lens in {"constituents", "tracking", "peers"}:
            raise ValueError("Research-only lens")
        if context.index_id and context.page not in {"research", "sectors"}:
            raise ValueError("Index identity requires an index page")
        if context.market and context.page != "sectors":
            raise ValueError("Market selection requires the Markets page")
        if (context.horizon or context.habit) and context.page != "review":
            raise ValueError("Review-only filters")
        if (context.start or context.end) and (
            context.page not in {"analytics", "research"}
            or not context.start
            or not context.end
            or context.start > context.end
        ):
            raise ValueError("The selected period requires ordered analytics or research dates")
        if context.listing and context.page != "research":
            raise ValueError("Listing selection requires the Research page")
        if context.published_series_id and context.page != "research":
            raise ValueError("Chart series selection requires the Research page")
        if observation := context.observation:
            if not context.snapshot_id or (
                observation.end and (not observation.date or observation.end < observation.date)
            ):
                raise ValueError("An observation requires a publication and ordered dates")
            if observation.kind == "decision":
                if (
                    context.page != "review"
                    or context.scope not in {"invest", "isa"}
                    or not (
                        context.ticker
                        and observation.date
                        and observation.side
                        and observation.ordinal is not None
                    )
                ):
                    raise ValueError(
                        "A selected decision requires its account, ticker, day, side and ordinal"
                    )
            elif (
                context.page != "research"
                or not observation.evidence_id
                or observation.side
                or observation.ordinal is not None
            ):
                raise ValueError("A research observation requires its evidence identifier")
        if context.role:
            from .roles import role_registry

            role = role_registry().get(context.role)
            if not role or role.page != context.page:
                raise ValueError("role does not belong to the supplied page")
            if role.id in {"daily", "weekly"} and (
                context.scope != "broker_total"
                or context.range != ("1W" if role.id == "weekly" else "1D")
                or not context.snapshot_id
                or context.ticker
                or context.lens
            ):
                raise ValueError("brief origin does not match its scope and period")
            selected = role.context_schema.model_validate(context.object or {})
            context._reading = role, selected
            context.object = selected.model_dump(mode="json")
            research_lenses = {
                "your-position": {"overview"},
                "key-moment": {"technical"},
                "earnings-brief": {"analyst", "fundamentals"},
                "company-summary": {"overview"},
            }
            if role.id in research_lenses and (
                context.lens not in research_lenses[role.id]
                or context.ticker != context.object["ticker"]
                or not context.snapshot_id
                or (role.id != "earnings-brief" and context.scope != "broker_total")
            ):
                raise ValueError("Research reading must keep the same listing, lens and snapshot")
            if role.id in {"exposure", "attribution", "market-map", "market-sector", "diagnosis"}:
                job_record = role.id == "diagnosis" and context.object["issue"] == "job"
                if (not context.snapshot_id and not job_record) or context.ticker or context.lens:
                    raise ValueError("A page reading requires its published origin")
                if role.id == "exposure" and context.scope != "broker_total":
                    raise ValueError("Look-through covers the combined broker accounts")
                if role.id != "attribution" and (context.range or context.benchmark):
                    raise ValueError("This page selection has no performance window")
                if role.id in {"market-map", "market-sector", "diagnosis"} and context.scope:
                    raise ValueError("This selection has no account filter")
                if role.id == "attribution" and any(
                    context.object[key] != getattr(context, key)
                    for key in ("scope", "range", "benchmark")
                ):
                    raise ValueError("The selected range must match its page origin")
        elif context.object:
            raise ValueError("object requires a role")
        return context
    except (ValueError, ValidationError):
        raise HTTPException(status_code=422, detail={"code": "assistant_context_invalid"}) from None


async def _aclose(stream: Any) -> None:
    """Close an async iterator or generator when it exposes ``aclose``."""
    aclose = getattr(stream, "aclose", None)
    if aclose is not None:
        await aclose()


class _ClosingStreamingResponse(StreamingResponse):
    """Shield and close ``body_iterator`` even when downstream ASGI send cancels."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await _aclose(self.body_iterator)


class _ClosingStream:
    """Close the run's stream, model client and active slot however the response ends."""

    def __init__(
        self,
        stream: AsyncIterable[Any],
        model: Model,
        release: Callable[[], None],
    ) -> None:
        self._iterator = aiter(stream)
        self._model = model
        self._release = release
        self._closed = False

    def __aiter__(self) -> _ClosingStream:
        return self

    async def __anext__(self) -> Any:
        try:
            return await anext(self._iterator)
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            with anyio.CancelScope(shield=True):
                try:
                    await _aclose(self._iterator)
                finally:
                    await self._model.__aexit__(None, None, None)
        finally:
            self._release()


def _log_run(status: str, started: float, model: Model, usage: RunUsage | None = None):
    LOGGER.info(
        "assistant run finished",
        extra={
            "status": status,
            "duration_ms": round((time.monotonic() - started) * 1000),
            "provider": model.system,
            "model": model.model_name,
            "requests": usage.requests if usage else None,
            "tool_calls": usage.tool_calls if usage else None,
            "input_tokens": usage.input_tokens if usage else None,
            "output_tokens": usage.output_tokens if usage else None,
        },
    )


_VALID_PAGE_RANGES = frozenset({"1D", "1W", "1M", "3M", "6M", "YTD", "1Y", "2Y", "ALL"})
_VALID_RESEARCH_LENSES = frozenset(
    {"overview", "fundamentals", "technical", "analyst", "valuation", "options", "ledger"}
)
_SCOPED_TOOLS = (
    "portfolio_overview",
    "list_holdings",
    "position_detail",
    "period_performance",
    "compare_benchmarks",
    "daily_returns",
    "recent_decisions",
    "holding_fx_split",
    "news_and_events",
    "upcoming_events",
    "data_freshness",
    "decision_timing_and_habits",
    "price_key_moments",
)
_TICKER_TOOLS = (
    "read_research_lens",
    "read_valuation_evidence",
    "research_position",
    "price_key_moments",
    "research_earnings",
    "research_headline",
    "company_profile",
    "position_detail",
)


def _page_context_bindings(context: ChatContext) -> tuple[ToolBindings, dict[str, Any]]:
    bindings: ToolBindings = {}

    def bind(tool: str, **values: str | int | bool | None) -> None:
        cleaned = {k: v for k, v in values.items() if v is not None}
        if cleaned:
            bindings.setdefault(tool, {}).update(cleaned)

    if context.scope:
        for tool in _SCOPED_TOOLS:
            bind(tool, scope=context.scope)
        if context.scope == "broker_total":
            bind("lookthrough_exposure", scope="broker_total")
            bind("dated_exposure", scope="broker_total")
        if context.scope in {"broker_total", "invest", "isa"}:
            bind("review_patterns", scope=context.scope)
    if context.range in _VALID_PAGE_RANGES:
        for tool in (
            "period_performance",
            "compare_benchmarks",
            "daily_returns",
            "recent_decisions",
        ):
            bind(tool, range=context.range)
    if context.start and context.end:
        if context.page == "analytics":
            bind("daily_returns", start=context.start, end=context.end)
        elif context.page == "research":
            bind("price_key_moments", start=context.start, end=context.end)
            if context.published_series_id:
                bind("research_headline", start=context.start, end=context.end)
    if context.benchmark:
        bind("compare_benchmarks", benchmark=context.benchmark)
        bind("daily_returns", benchmark=context.benchmark)
    if context.ticker:
        for tool in _TICKER_TOOLS:
            bind(tool, ticker=context.ticker)
    if context.listing:
        bind("read_valuation_evidence", listing=context.listing)
    if context.published_series_id:
        bind("research_position", published_series_id=context.published_series_id)
        bind("price_key_moments", published_series_id=context.published_series_id)
        if context.start and context.end:
            bind("research_headline", published_series_id=context.published_series_id)
    if context.index_id:
        bind("research_position", index_id=context.index_id)
        bind("price_key_moments", index_id=context.index_id)
        if context.published_series_id and context.start and context.end:
            bind("research_headline", index_id=context.index_id)
        if not context.ticker:
            bind("research_position", ticker="INDEX")
            bind("price_key_moments", ticker="INDEX")
    if context.lens in _VALID_RESEARCH_LENSES:
        bind("read_research_lens", lens=context.lens)
    if context.horizon:
        bind("review_patterns", horizon=context.horizon)
        bind("decision_timing_and_habits", horizon=context.horizon)
    if context.habit:
        bind("review_patterns", habit=context.habit)
    if context.observation and context.observation.kind == "decision":
        bind(
            "decision_timing_and_habits",
            scope=context.scope,
            ticker=context.ticker,
            decision_date=context.observation.date,
            side=context.observation.side,
            ordinal=context.observation.ordinal,
        )
    decision = (
        context.observation
        if context.observation and context.observation.kind == "decision"
        else None
    )
    meta = {
        "scope": context.scope,
        "ticker": context.ticker,
        "index_id": context.index_id,
        "range": context.range,
        "decision_date": decision.date if decision else None,
        "side": decision.side if decision else None,
        "ordinal": decision.ordinal if decision else None,
    }
    return bindings, meta


def _turn_metadata(messages: Sequence[ModelMessage], body: dict[str, Any]) -> dict[str, Any] | None:
    message_id = body.get("messageId")
    msgs = body.get("messages")
    uid = None
    if isinstance(msgs, list):
        for msg in reversed(msgs):
            if isinstance(msg, dict) and msg.get("role") == "user":
                uid = msg.get("id")
                break
    latest: ModelResponse | None = None
    after_user: ModelResponse | None = None
    for msg in reversed(messages):
        if isinstance(msg, ModelResponse):
            if isinstance(message_id, str) and get_ui_message_id(msg) == message_id:
                return msg.metadata
            latest = latest or msg
            after_user = msg
        elif isinstance(msg, ModelRequest):
            if isinstance(uid, str) and get_ui_message_id(msg) == uid and after_user is not None:
                return after_user.metadata
            if any(isinstance(part, UserPromptPart) for part in msg.parts):
                after_user = None
    return latest.metadata if latest is not None else None


@dataclass
class AssistantService:
    """Run assistant turns and read or delete stored conversations."""

    agent: Agent
    store: SqliteConversationStore
    bind_model: Callable[[AssistantTier | ChatRoute], Awaitable[BoundModel]]
    deps_for_run: DepsForRun
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    check_ready: Callable[[], Awaitable[dict[str, Any]]] | None = None
    bind_background_model: Callable[[], Awaitable[BoundModel]] | None = None
    tool_profile: ToolProfile | None = None
    _active: dict[str, float] = field(default_factory=dict, init=False, repr=False)

    def release(self, conversation_id: str) -> None:
        self._active.pop(conversation_id, None)

    def _expire_abandoned_runs(self) -> None:
        horizon = time.monotonic() - RUN_TIMEOUT_SECONDS - 30
        for stale in [key for key, started in self._active.items() if started < horizon]:
            self.release(stale)

    def claim(self, key: str) -> None:
        """Share the same concurrency limit across chats and role readings."""
        self._expire_abandoned_runs()
        if key in self._active:
            raise HTTPException(status_code=409, detail={"code": "assistant_busy"})
        if len(self._active) >= MAX_ACTIVE_RUNS:
            raise HTTPException(status_code=429, detail={"code": "assistant_busy"})
        self._active[key] = time.monotonic()

    async def status(self) -> dict[str, Any]:
        """Whether a turn could start now, without calling the model."""

        if self.check_ready is None:
            return {"ready": True, "code": None, "provider": None, "model": None, "models": []}
        return await self.check_ready()

    async def _resolve_chat_route(self, conversation_id: str, body: dict[str, Any]) -> ChatRoute:
        reasoning = body.get("reasoning")
        if (requested_route := body.get("routeId")) is not None:
            return ChatRoute(requested_route, reasoning)
        conversation = await self.store.load(conversation_id, scope=CONVERSATION_SCOPE)
        meta = _turn_metadata(conversation.messages, body) if conversation else None
        if meta and isinstance(saved_route := meta.get("routeId"), str):
            return ChatRoute(saved_route, reasoning or meta.get("reasoning"))
        return ChatRoute(None, reasoning)

    async def chat(self, request: Request, response_format: ChatFormat = "prose") -> Response:
        _ = response_format
        try:
            body = await request.json() if await request.body() else None
        except ValueError:
            body = None
        if (
            not isinstance(body, dict)
            or not isinstance(conversation_id := body.get("id"), str)
            or not CONVERSATION_ID.fullmatch(conversation_id)
        ):
            raise HTTPException(status_code=422, detail={"code": "conversation_id_invalid"})
        raw_route, raw_reasoning = body.get("routeId"), body.get("reasoning")
        if raw_route is not None and (not isinstance(raw_route, str) or not raw_route.strip()):
            raise HTTPException(status_code=422, detail={"code": "provider_route_invalid"})
        if raw_reasoning is not None and (
            not isinstance(raw_reasoning, str) or raw_reasoning not in _VALID_REASONING
        ):
            raise HTTPException(status_code=422, detail={"code": "assistant_reasoning_invalid"})
        context = _context(body, request)
        self.claim(conversation_id)
        try:
            return await self._run(request, conversation_id, context, body)
        except BaseException:
            self.release(conversation_id)
            raise

    async def _run(
        self,
        request: Request,
        conversation_id: str,
        context: ChatContext,
        body: dict[str, Any],
    ) -> Response:
        started = time.monotonic()
        deadline = started + RUN_TIMEOUT_SECONDS
        model: Model | None = None
        entered = False
        try:
            with anyio.move_on_after(RUN_TIMEOUT_SECONDS) as prep_scope:
                chat_route = await self._resolve_chat_route(conversation_id, body)
                try:
                    bound = await self.bind_model(chat_route)
                except AssistantUnavailable as exc:
                    raise HTTPException(
                        status_code=exc.status_code, detail={"code": exc.code}
                    ) from None
                zone = _timezone(context.timezone)
                deps = self.deps_for_run(context.page, zone.key)
                effective_profile = self.tool_profile or getattr(deps, "tool_profile", "tuned")
                if hasattr(deps, "tool_profile") and deps.tool_profile != effective_profile:
                    raw_store = (
                        deps.store.unwrap()
                        if isinstance(deps.store, TurnSnapshotCache)
                        else deps.store
                    )
                    deps = replace(
                        deps,
                        tool_profile=effective_profile,
                        store=TurnSnapshotCache(
                            raw_store,
                            manifest=deps.manifest,
                            enabled=effective_profile == "tuned",
                        ),
                    )
                elif hasattr(deps, "store") and not isinstance(deps.store, TurnSnapshotCache):
                    deps = replace(
                        deps,
                        store=TurnSnapshotCache(
                            deps.store,
                            manifest=getattr(deps, "manifest", None),
                            enabled=effective_profile == "tuned",
                        ),
                    )
                if context.snapshot_id:
                    try:
                        deps = replace(
                            deps,
                            manifest=deps.store.load_manifest(
                                context.snapshot_id, require_retained=True
                            ),
                        )
                    except FileNotFoundError:
                        raise HTTPException(
                            404, detail={"code": "assistant_snapshot_missing"}
                        ) from None
                    except (ArtifactIntegrityError, SnapshotIntegrityError):
                        raise HTTPException(
                            500, detail={"code": "tool_data_integrity_error"}
                        ) from None
                if context._reading:
                    role, selected = context._reading
                    if role.id == "diagnosis" and not context.snapshot_id:
                        deps = replace(deps, manifest=None)
                    deps = role.bind(deps, selected)
                elif effective_profile == "tuned" and hasattr(deps, "page_bindings"):
                    page_bindings, page_meta = _page_context_bindings(context)
                    if page_bindings:
                        deps = replace(
                            deps, page_bindings=page_bindings, page_binding_meta=page_meta
                        )
                model = bound.model

                limits = TurnLimits(total_tokens_limit=USAGE_LIMITS.total_tokens_limit)

                def completed(result) -> None:
                    _log_run(
                        "completed", started, model, result.usage - (limits.opening or RunUsage())
                    )

                def cancelled(exc: RunCancelled) -> None:
                    _log_run(
                        "timed_out" if isinstance(exc, RunTimedOut) else "cancelled", started, model
                    )

                snapshot_id = getattr(deps, "snapshot_id", None)
                turn_context = _turn_context_metadata(context, snapshot_id)
                await model.__aenter__()
                entered = True
                response = await _Adapter.dispatch_request(
                    request,
                    agent=self.agent,
                    sdk_version=SDK_VERSION,
                    turn_context=turn_context,
                    first_event_timeout=FIRST_EVENT_TIMEOUT_SECONDS,
                    deadline=deadline,
                    model=model,
                    model_settings=bound.settings,
                    cancellation_token=bound.cancellation_token,
                    capabilities=bound.capabilities or None,
                    deps=deps,
                    instructions=run_context(
                        now=self.clock(),
                        timezone=zone,
                        page=context.page,
                        scope=context.scope,
                        period=context.range,
                        ticker=context.ticker,
                        listing=None if effective_profile == "legacy" else context.listing,
                        lens=context.lens,
                        benchmark=context.benchmark,
                        window=(
                            (context.start, context.end)
                            if context.start
                            and context.end
                            and (effective_profile != "legacy" or context.page == "analytics")
                            else None
                        ),
                        index_id=context.index_id,
                        market=context.market,
                        horizon=context.horizon,
                        habit=context.habit,
                        observation=context.observation.describe() if context.observation else None,
                    )
                    + (
                        "\nWhen the question is about this trade, use the exact account, ticker, "
                        "decision_date, side, and ordinal with decision_timing_and_habits."
                        if context.observation and context.observation.kind == "decision"
                        else ""
                    )
                    + (
                        f"\nThe user opened this from the {context.role} reading card; "
                        "use its scoped tools only when the question is about this card."
                        if context.role
                        else ""
                    ),
                    usage_limits=limits,
                    timeout=max(0.0, deadline - time.monotonic()),
                    conversation_store=self.store,
                    conversation_scope=CONVERSATION_SCOPE,
                    allowed_file_url_schemes=frozenset(),
                    allow_uploaded_files=False,
                    on_complete=completed,
                    on_cancel=cancelled,
                )
            if prep_scope.cancelled_caught:
                if model is not None:
                    _log_run("timed_out", started, model)
                raise HTTPException(status_code=504, detail={"code": "assistant_timeout"})
        except BaseException:
            if entered and model is not None:
                with anyio.CancelScope(shield=True):
                    await model.__aexit__(None, None, None)
            raise
        if isinstance(response, StreamingResponse):
            if snapshot_id:
                response.headers["X-Assistant-Snapshot-Id"] = snapshot_id
            response.body_iterator = _ClosingStream(
                response.body_iterator,
                model,
                lambda: self.release(conversation_id),
            )
        else:
            await model.__aexit__(None, None, None)
            self.release(conversation_id)
        return response

    async def conversations(self) -> list[dict[str, Any]]:
        records = await self.store.list_conversations(scope=CONVERSATION_SCOPE, limit=LIST_LIMIT)
        titles = await self.store.titles([record.conversation_id for record in records])
        return [
            {
                "id": record.conversation_id,
                "title": titles.get(record.conversation_id),
                "updatedAt": record.updated_at.astimezone(UTC).isoformat(),
            }
            for record in records
        ]

    async def messages(self, conversation_id: str) -> list[dict[str, Any]]:
        _check_conversation_id(conversation_id)
        conversation = await self.store.load(conversation_id, scope=CONVERSATION_SCOPE)
        if conversation is None:
            raise HTTPException(status_code=404, detail={"code": "conversation_not_found"})
        messages = _Adapter.dump_messages(
            _strip_internal_deltas(conversation.messages), sdk_version=SDK_VERSION
        )
        return [
            message.model_dump(mode="json", by_alias=True, exclude_none=True)
            for message in messages
        ]

    async def delete_conversations(self) -> None:
        self._expire_abandoned_runs()
        if any(CONVERSATION_ID.fullmatch(key) for key in self._active):
            raise HTTPException(status_code=409, detail={"code": "assistant_busy"})
        await self.store.delete_scope(CONVERSATION_SCOPE)

    async def delete(self, conversation_id: str) -> None:
        _check_conversation_id(conversation_id)
        self.claim(conversation_id)
        try:
            if await self.store.read_record(conversation_id) is None:
                raise HTTPException(status_code=404, detail={"code": "conversation_not_found"})
            await self.store.delete(conversation_id, scope=CONVERSATION_SCOPE)
        finally:
            self.release(conversation_id)


__all__ = ["AssistantService", "AssistantUnavailable", "BoundModel", "ChatContext", "DepsForRun"]
