"""Serve the assistant over the Vercel AI SDK protocol.

Pydantic AI's `VercelAIAdapter` parses requests, runs the agent, streams events
and keeps the conversation in the store. This module binds the user's model,
the run's data snapshot and limits, and keeps upstream error text out of the
stream.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Sequence
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, get_args
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import anyio
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PrivateAttr, ValidationError
from pydantic_ai import (
    Agent,
    AgentRunResultEvent,
    CancellationToken,
    DeferredToolResults,
    RunContext,
    UsageLimits,
)
from pydantic_ai._conversation_marks import mark_stored, stored_boundary
from pydantic_ai.capabilities import AbstractCapability, Instrumentation
from pydantic_ai.conversation import Conversation
from pydantic_ai.conversation_store import (
    ConversationEntry,
    ConversationStore,
    InMemoryConversationStore,
)
from pydantic_ai.exceptions import (
    ContentFilterError,
    ModelAPIError,
    ModelConnectionError,
    ModelRequestTimeout,
    ModelTimeoutError,
    OutputTokenLimitExceeded,
    RunCancelled,
    RunTimedOut,
)
from pydantic_ai.messages import (
    CapabilityLoadDeltaPart,
    FinalResultEvent,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    InstructionDeltaPart,
    LoadCapabilityReturnPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    RetryPromptPart,
    SystemPromptPart,
    TextPart,
    TextPartDelta,
    ToolAvailabilityDeltaPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestContext
from pydantic_ai.settings import ModelSettings
from pydantic_ai.tools import DeferredToolRequests
from pydantic_ai.ui._utils import get_ui_message_id
from pydantic_ai.ui.vercel_ai import VercelAIAdapter, VercelAIEventStream
from pydantic_ai.ui.vercel_ai.response_types import BaseChunk, DataChunk, ErrorChunk, FinishChunk
from pydantic_ai.usage import RunUsage
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send
from trading_max.infrastructure import ArtifactIntegrityError, SnapshotIntegrityError
from trading_max.llm.spend import SpendError
from trading_max.reference.indices import IndexScope

from ..llm_routing import AssistantTier, ChatRoute
from ..models import AssistantReasoning
from ..sector_models import SectorMarketCode
from .cache import TurnSnapshotCache
from .deps import (
    ALL_ACCOUNT_SCOPES,
    AccountScope,
    AssistantDeps,
    ToolBindings,
    ToolReadKey,
    TurnState,
)
from .facts import FactTable, SentenceVerification, split_sentences, verify_sentence
from .insights import CalendarDay
from .manuals import manual_capabilities
from .research_tools import SeriesId
from .roles import PageRole, ReadingEvidence, RoleContext
from .runtime import (
    INTENT_TOOL_INSTRUCTIONS,
    USAGE_LIMITS,
    ChatRouteCapability,
    FirstModelEventTimedOut,
    TurnLimits,
    error_code,
    project_stored_history,
    run_context,
)
from .store import SqliteConversationStore
from .tools import Lens, Listing, PageRange, Ticker
from .tracing import TurnTrace, current_trace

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
MAXAI_BLOCK_DATA_TYPE = "data-maxai-block"
TURN_OUTCOME_DATA_TYPE = "data-turn-outcome"
type TurnOutcome = Literal["answered", "partial", "unable", "interrupted", "failed"]
_TOOL_GAP_LABELS = {
    "portfolio_overview": ("account overview", "账户总览"),
    "list_holdings": ("holdings", "持仓"),
    "position_detail": ("position details", "持仓明细"),
    "period_performance": ("period performance", "期间收益"),
    "news_and_events": ("news and events", "新闻和事件"),
    "upcoming_events": ("upcoming events", "未来事件"),
    "read_research_lens": ("research data", "研究数据"),
    "read_security_research": ("research data", "研究数据"),
}
_FIELD_GAP_LABELS = {
    "total_value_gbp": ("account value", "账户总值"),
    "cash_gbp": ("cash balance", "现金余额"),
    "current_price": ("current price", "当前价格"),
    "fraction": ("time-weighted return", "时间加权收益率"),
}
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CAPABILITY_DELTAS = (InstructionDeltaPart, CapabilityLoadDeltaPart)


class MaxAIBlockData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempt_id: str
    block_id: str
    seq: int = Field(ge=1)
    text: str
    citations: list[ReadingEvidence]


class MaxAIBlockEvent(BaseModel):
    type: Literal["data-maxai-block"]
    data: MaxAIBlockData


def serialize_maxai_block(block: MaxAIBlockData | dict[str, Any]) -> dict[str, Any]:
    return MaxAIBlockEvent.model_validate(
        {"type": MAXAI_BLOCK_DATA_TYPE, "data": block}
    ).model_dump(mode="json", by_alias=True, exclude_none=True)


class TurnOutcomeData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempt_id: str
    outcome: TurnOutcome


class TurnOutcomeEvent(BaseModel):
    type: Literal["data-turn-outcome"]
    data: TurnOutcomeData


def _serialize_turn_outcome(data: TurnOutcomeData | dict[str, Any]) -> dict[str, Any]:
    return TurnOutcomeEvent.model_validate(
        {"type": TURN_OUTCOME_DATA_TYPE, "data": data}
    ).model_dump(mode="json")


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


@dataclass
class _TurnCommitter:
    store: ConversationStore
    table: FactTable
    turn_scope: str | None
    timezone: ZoneInfo
    trace: TurnTrace = field(default_factory=TurnTrace)
    route_capability: ChatRouteCapability | None = None
    provider_url: str | None = None
    tool_read_keys: dict[str, ToolReadKey] = field(default_factory=dict)
    on_verified_block: Callable[[str, str], None] | None = None
    turn_message_id: str = field(default_factory=lambda: f"msg_{uuid4().hex}")
    attempt_id: str = field(default_factory=lambda: f"att_{uuid4().hex}")
    replay_key: str | None = None
    seq: int = 0
    _rejected: dict[tuple[Any, ...] | None, SentenceVerification] = field(default_factory=dict)
    _tool_gaps: set[tuple[str, ToolReadKey | None]] = field(default_factory=set)
    _has_tool_data: bool = False
    has_previous_read: bool = False
    _retried: bool = False
    _locale: Literal["en", "zh"] = "en"
    saved_entries: list[ConversationEntry] = field(default_factory=list)
    persisted: Conversation | None = None
    _buffer: str = ""
    _pending_preface: list[SentenceVerification] = field(default_factory=list)
    _pending_calls: list[ToolCallPart] = field(default_factory=list)
    _pending_returns: list[Any] = field(default_factory=list)
    _queued_tools: list[ModelMessage] = field(default_factory=list)
    _queued_chunks: list[DataChunk] = field(default_factory=list)
    _resumed_calls: set[str] = field(default_factory=set)
    _closed: bool = False
    outcome: TurnOutcome | None = None

    def bind_conversation(self, conversation: Conversation, *, branching: bool) -> None:
        persisted = replace(
            conversation,
            messages=list(conversation.messages),
            usage=copy(conversation.usage),
            new_message_index=None if branching else conversation.new_message_index,
        )
        if not branching and (boundary := stored_boundary(conversation)) is not None:
            mark_stored(persisted, persisted.messages[:boundary])
        if dtr := persisted.deferred_tool_requests:
            self._resumed_calls = {part.tool_call_id for part in (*dtr.calls, *dtr.approvals)}
        self.persisted = persisted
        for message in persisted.messages:
            for part in message.parts:
                if not isinstance(part, ToolReturnPart) or isinstance(
                    part, LoadCapabilityReturnPart
                ):
                    continue
                self.has_previous_read = True
                if not isinstance(part.content, dict):
                    continue
                for slot in part.content.get("fact_slots") or ():
                    key = slot.get("id") if isinstance(slot, dict) else None
                    if isinstance(key, str) and re.fullmatch(r"f[0-9]{1,12}", key):
                        self.table.next_id = max(self.table.next_id, int(key[1:]) + 1)
        body = next(
            (
                part.content
                for message in reversed(conversation.messages)
                if isinstance(message, ModelRequest)
                for part in message.parts
                if isinstance(part, UserPromptPart) and isinstance(part.content, str)
            ),
            "",
        )
        self._locale = "zh" if _CJK_RE.search(body) else "en"

    def _v2_meta(self, **extra: Any) -> dict[str, Any]:
        route_meta = (
            self.route_capability.response_metadata() if self.route_capability is not None else {}
        )
        return {
            **route_meta,
            "protocol_version": 2,
            "turn_message_id": self.turn_message_id,
            **extra,
        }

    def record_tool_result(self, part: Any) -> None:
        if isinstance(part, ToolReturnPart) and part.tool_name != "load_capability":
            self._track_tool_gap(part)
        self._pending_returns.append(part)
        if self._pending_calls:
            returned = {getattr(item, "tool_call_id", None) for item in self._pending_returns}
            if not all(call.tool_call_id in returned for call in self._pending_calls):
                return
            self._queued_tools.append(
                ModelResponse(
                    parts=list(self._pending_calls),
                    provider_url=self.provider_url,
                    metadata=self._v2_meta(),
                )
            )
            self._pending_calls.clear()
        self._queued_tools.append(ModelRequest(parts=list(self._pending_returns)))
        self._pending_returns.clear()

    def record_capability_deltas(self, request: ModelRequest) -> None:
        parts = [part for part in request.parts if isinstance(part, _CAPABILITY_DELTAS)]
        if parts:
            self._queued_tools.append(ModelRequest(parts=parts))

    def _track_tool_gap(self, part: ToolReturnPart) -> None:
        completed = self.tool_read_keys.pop(part.tool_call_id, None)
        if part.outcome == "skipped":
            return
        payload = part.content if isinstance(part.content, dict) else {}
        key = (part.tool_name, completed)
        status = payload.get("status")
        quality = payload.get("quality")
        partial_failure = (
            status == "partial"
            and isinstance(quality, dict)
            and (quality.get("failed_sources") or quality.get("error_category"))
        )
        has_data = (
            part.outcome == "success"
            and status in (None, "ok", "partial")
            and payload.get("data", part.content) not in (None, {}, [], "")
        )
        if (
            part.outcome != "success"
            or status in ("unavailable", "not_applicable")
            or partial_failure
        ):
            self._tool_gaps.add(key)
            self.trace.tool_event("partial_failure", part.tool_name)
        elif has_data:
            previous = len(self._tool_gaps)
            self._tool_gaps = {
                (name, gap)
                for name, gap in self._tool_gaps
                if name != part.tool_name
                or (gap is not None and (completed is None or not gap.matches(completed)))
            }
            if len(self._tool_gaps) < previous:
                self.trace.tool_event("recovered", part.tool_name)
        self._has_tool_data |= has_data

    def _verify(self, sentence: str) -> SentenceVerification:
        with self.trace.phase("validation") as span:
            result = verify_sentence(
                sentence,
                self.table,
                turn_scope=self.turn_scope,
                locale="zh" if _CJK_RE.search(sentence) else "en",
                timezone=self.timezone,
            )
            if not result.ok:
                span.set_attribute("error_code", "validation_failed")
            return result

    def _metric(self, slot_id: str | None) -> tuple[Any, ...] | None:
        slot = self.table.get(slot_id) if slot_id else None
        return (
            (slot.tool, slot.field, slot.scope, slot.ticker, slot.range, slot.period)
            if slot
            else None
        )

    def _drain_sentences(self, *, final: bool) -> list[SentenceVerification]:
        sentences, self._buffer = split_sentences(self._buffer, final=final)
        ready: list[SentenceVerification] = []
        for sentence in sentences:
            ver = self._verify(sentence)
            if not ver.ok:
                self._rejected[self._metric(ver.affected_slot)] = ver
                continue
            for slot_id in ver.slot_ids:
                self._rejected.pop(self._metric(slot_id), None)
            if self.seq or ready:
                ready.append(ver)
            elif ver.slot_ids:
                ready.extend((*self._pending_preface, ver))
                self._pending_preface.clear()
            else:
                self._pending_preface.append(ver)
        return ready

    def retry_feedback(self) -> str | None:
        if self._closed or self.seq or self._retried:
            return None
        tail = [self._verify(sentence) for sentence in split_sentences(self._buffer, final=True)[0]]
        if any(ver.slot_ids for ver in tail):
            return None
        rejected = [*self._rejected.values(), *(ver for ver in tail if not ver.ok)]
        if not rejected:
            return None
        self._retried = True
        self._buffer = ""
        self._pending_preface.clear()
        self._rejected.pop(None, None)
        return " ".join(dict.fromkeys(ver.retry_feedback() for ver in rejected))

    def _gap_notice(self, *, after_answer: bool) -> SentenceVerification:
        language = int(self._locale == "zh")
        gaps = [
            *(
                _TOOL_GAP_LABELS.get((gap.operation if gap else None) or tool)
                for tool, gap in self._tool_gaps
            ),
            *(_FIELD_GAP_LABELS.get(key[1]) if key else None for key in self._rejected),
        ]
        labels = {label[language] for label in gaps if label is not None}
        unknown = not labels or None in gaps
        targets = sorted(labels)
        if self._locale == "zh":
            if unknown:
                targets.append("其余请求的数据" if after_answer or labels else "请求的数据")
            text = f"未能核实{'、'.join(targets)}。"
        else:
            if unknown:
                targets.append(
                    "the remaining requested data"
                    if after_answer or labels
                    else "the requested data"
                )
            text = f"Could not verify {', '.join(targets)}."
        return SentenceVerification(ok=True, text=("\n\n" if after_answer else "") + text)

    async def _commit(
        self,
        verifications: Sequence[SentenceVerification],
        *,
        terminal: TurnOutcomeData | None = None,
        usage: RunUsage | None = None,
    ) -> list[DataChunk]:
        if self.persisted is None or (not verifications and terminal is None):
            return []
        has_blocks = bool(self.seq or verifications)
        messages = list(self._queued_tools) if has_blocks else []
        chunks: list[DataChunk] = []
        for ver in verifications:
            if ver.text is None:
                continue
            with self.trace.phase("presentation"):
                block = serialize_maxai_block(
                    MaxAIBlockData(
                        attempt_id=self.attempt_id,
                        block_id=f"blk_{uuid4().hex}",
                        seq=self.seq + len(chunks) + 1,
                        text=ver.text,
                        citations=list(ver.citations),
                    )
                )
            if self.on_verified_block is not None:
                self.on_verified_block(block["data"]["block_id"], ver.source_text or ver.text)
            chunks.append(DataChunk(type=block["type"], data=block["data"]))
            messages.append(
                ModelResponse(
                    parts=[TextPart(ver.text)],
                    provider_url=self.provider_url,
                    metadata=self._v2_meta(block=block["data"]),
                )
            )
        if terminal is not None:
            meta = self._v2_meta(outcome=terminal.model_dump())
            if self.replay_key and terminal.outcome in {"answered", "partial", "unable"}:
                meta["replay_key"] = self.replay_key
            messages.append(ModelResponse(parts=[], metadata=meta))
        boundary = len(self.persisted.messages)
        self.persisted.messages.extend(messages)
        if usage is not None:
            self.persisted.usage = usage
        with self.trace.phase("save") as span:
            try:
                entries = await self.store.save(self.persisted, scope=CONVERSATION_SCOPE)
            except Exception:
                span.set_attribute("error_code", "save_failed")
                self.trace.error = "save_failed"
                del self.persisted.messages[boundary:]
                raise
        self.saved_entries.extend(entries)
        self._queued_tools.clear()
        self.seq += len(chunks)
        return chunks

    async def feed_text(self, delta: str) -> list[DataChunk]:
        if not delta or self._closed:
            return []
        self._buffer += delta
        return await self._commit(self._drain_sentences(final=False))

    async def end_response_buffer(self) -> list[DataChunk]:
        if self._closed or not self._buffer:
            return []
        self._buffer += " "
        ready = self._drain_sentences(final=False)
        self._buffer = ""
        return await self._commit(ready)

    async def finish(
        self, outcome: TurnOutcome | None = None, *, usage: RunUsage | None = None
    ) -> bool:
        if self._closed:
            return True
        self._closed = True
        with anyio.CancelScope(shield=True):
            finalization = asyncio.create_task(self._finish(outcome, usage))
            try:
                return await asyncio.shield(finalization)
            except asyncio.CancelledError:
                await finalization
                raise

    async def _finish(self, outcome: TurnOutcome | None, usage: RunUsage | None) -> bool:
        completed = outcome is None
        ready: list[SentenceVerification] = []
        if outcome is None:
            ready = self._drain_sentences(final=True)
            lacks_facts = not (self.seq or ready) and bool(self._rejected or self._retried)
            if not lacks_facts and (not self._tool_gaps or self._has_tool_data):
                ready.extend(self._pending_preface)
            has_answer = bool(self.seq or ready)
            outcome = "answered"
            if self._tool_gaps or self._rejected or not has_answer:
                outcome = "partial" if has_answer else "unable"
                ready.append(self._gap_notice(after_answer=has_answer))
        self._buffer = ""
        self._pending_preface.clear()
        terminal = TurnOutcomeData(attempt_id=self.attempt_id, outcome=outcome)
        existing = self.persisted is not None and self.persisted.revision is not None
        if self.seq or ready or existing:
            try:
                self._queued_chunks.extend(
                    await self._commit(ready, terminal=terminal, usage=usage)
                )
            except Exception as error:
                if completed:
                    self._closed = False
                    raise
                LOGGER.warning(
                    "assistant outcome save failed", extra={"error_type": type(error).__name__}
                )
                return False
        self.outcome = outcome
        event = _serialize_turn_outcome(terminal)
        self._queued_chunks.append(DataChunk(type=event["type"], data=event["data"]))
        return True

    def take_terminal_chunks(self) -> list[DataChunk]:
        chunks, self._queued_chunks = self._queued_chunks, []
        return chunks


@dataclass
class _IntentTurn(AbstractCapability[Any]):
    committer: _TurnCommitter
    summary: str
    _recorded_step: int = field(default=0, init=False)

    async def before_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        tail = request_context.messages[-1]
        if not isinstance(tail, ModelRequest):
            return request_context
        text = self.summary
        if self.committer.has_previous_read:
            if any(isinstance(part, UserPromptPart) for part in tail.parts):
                text += (
                    "\nPage defaults may still refer to an earlier selection. "
                    "When the user changes a filter, repeat the previous read and view with that "
                    "change, keeping unchanged filters (account, period, benchmark, ticker, "
                    "horizon, habit) from the prior turn even if the page shows different defaults "
                    "or the prior read was unavailable. "
                    "When the user switches the metric, keep the prior turn's filters unless "
                    "changed. Ask a clarifying question only if the follow-up introduces an "
                    "ambiguous or unresolved selection. "
                    "Read again this turn with the requested account, instrument, period and "
                    "filters explicitly supplied—even if an earlier tool result is still visible "
                    "in history. Prior results are not evidence for this turn; read only the newly "
                    "requested selection and do not re-read the prior turn's selection unless the "
                    "user asks for a comparison."
                )
            else:
                has_data_return = any(
                    isinstance(part, ToolReturnPart)
                    and not isinstance(part, LoadCapabilityReturnPart)
                    and part.outcome == "success"
                    for part in tail.parts
                )
                has_retry = any(
                    isinstance(part, RetryPromptPart)
                    or (isinstance(part, ToolReturnPart) and part.outcome == "retried")
                    for part in tail.parts
                )
                text += "\nPage defaults may still refer to an earlier selection."
                if has_data_return and not has_retry:
                    text += (
                        " Answer from this turn's tool results without re-reading the prior turn's "
                        "selection or trying other accounts, periods, benchmarks, horizons, or "
                        "habits."
                    )
        summary = SystemPromptPart(text, scope="request")
        return replace(
            request_context,
            messages=[*request_context.messages[:-1], replace(tail, parts=[*tail.parts, summary])],
        )

    async def prepare_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        if ctx.run_step != self._recorded_step and isinstance(
            tail := request_context.messages[-1], ModelRequest
        ):
            self.committer.record_capability_deltas(tail)
            self._recorded_step = ctx.run_step
        return request_context


@dataclass
class _SanitizedEventStream(VercelAIEventStream):
    committer: _TurnCommitter = field(kw_only=True)

    async def handle_tool_availability_delta(self, event: Any) -> AsyncIterator[BaseChunk]:
        if False:
            yield

    async def handle_capability_load_delta(self, event: Any) -> AsyncIterator[BaseChunk]:
        if False:
            yield

    async def handle_text_start(
        self, part: TextPart, follows_text: bool = False
    ) -> AsyncIterator[BaseChunk]:
        for chunk in await self.committer.feed_text(part.content):
            yield chunk

    async def handle_text_delta(self, delta: TextPartDelta) -> AsyncIterator[BaseChunk]:
        for chunk in await self.committer.feed_text(delta.content_delta):
            yield chunk

    async def handle_text_end(
        self, part: TextPart, followed_by_text: bool = False
    ) -> AsyncIterator[BaseChunk]:
        if False:
            yield

    async def handle_event(self, event: Any) -> AsyncIterator[BaseChunk]:
        if isinstance(event, FunctionToolCallEvent):
            for chunk in await self.committer.end_response_buffer():
                yield chunk
            if event.part.tool_call_id not in self.committer._resumed_calls:
                self.committer._pending_calls.append(event.part)
        elif isinstance(event, FunctionToolResultEvent):
            self.committer.record_tool_result(event.part)
        async for chunk in super().handle_event(event):
            yield chunk

    async def encode_stream(self, stream: AsyncIterator[BaseChunk]) -> AsyncIterator[str]:
        try:
            async for event in stream:
                if isinstance(event, FinishChunk):
                    saved = await self.committer.finish("interrupted")
                    if not saved:
                        yield self.encode_event(ErrorChunk(error_text="assistant_failed"))
                    if (
                        not saved or self.committer.outcome == "interrupted"
                    ) and event.finish_reason == "stop":
                        event.finish_reason = "other"
                for chunk in self.committer.take_terminal_chunks():
                    yield self.encode_event(chunk)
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
        self.committer.trace.error = (
            error_code(cancelled) if isinstance(cancelled, RunTimedOut) else "cancelled"
        )
        if not await self.committer.finish("interrupted", usage=cancelled.usage):
            yield ErrorChunk(error_text="assistant_failed")
            return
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
        self.committer.trace.error = self.committer.trace.error or code
        interrupted = (
            isinstance(
                error,
                (
                    FirstModelEventTimedOut,
                    ModelRequestTimeout,
                    ModelTimeoutError,
                    OutputTokenLimitExceeded,
                    ContentFilterError,
                ),
            )
            or (
                type(error) is ModelAPIError
                and error.message == "Streamed response ended without a `finish_reason`"
            )
            or (isinstance(error, ModelConnectionError) and error.phase == "read")
        )
        await self.committer.finish("interrupted" if interrupted else "failed")
        LOGGER.warning(
            "assistant run failed",
            extra={"error_code": code, "error_type": type(error).__name__},
        )
        async for chunk in super().on_error(error):
            yield ErrorChunk(error_text=code) if isinstance(chunk, ErrorChunk) else chunk


async def _with_first_event_timeout(
    stream: AsyncIterator[Any],
    timeout_seconds: float,
    trace: TurnTrace | None = None,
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
                    if trace is not None:
                        trace.mark("first_event")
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
                part
                for part in message.parts
                if not isinstance(part, (ToolAvailabilityDeltaPart, *_CAPABILITY_DELTAS))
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
    committer: _TurnCommitter = field(kw_only=True)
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
            committer=self.committer,
        )

    async def _load_conversation(
        self, conversation_id: str | None, deferred_tool_results: DeferredToolResults | None
    ) -> Conversation | None:
        conversation = await super()._load_conversation(conversation_id, deferred_tool_results)
        if conversation is not None:
            self.committer.bind_conversation(
                conversation, branching=self._resubmitted_turn is not None
            )
            if boundary := stored_boundary(conversation):
                history = project_stored_history(conversation.messages[:boundary])
                if len(history) != boundary:
                    conversation.messages = [*history, *conversation.messages[boundary:]]
                    mark_stored(conversation, history)
        return conversation

    async def _save_conversation(self, result: Any) -> None:
        if isinstance(result.output, DeferredToolRequests) and self.committer.seq == 0:
            with self.committer.trace.phase("save"):
                await super()._save_conversation(result)
            self.committer.trace.deferred = True
            self.committer._closed = True
            return
        truncated = result.response.state != "complete" or result.response.finish_reason in {
            "length",
            "content_filter",
        }
        if not truncated and self.committer.persisted is not None:
            self.committer.persisted.deferred_tool_requests = (
                result.conversation.deferred_tool_requests
            )
        if not await self.committer.finish(
            "interrupted" if truncated else None, usage=result.conversation.usage
        ):
            raise RuntimeError("Unable to save the assistant turn outcome")
        if (
            not truncated
            and self.committer.saved_entries
            and self.committer.persisted is not None
            and self.committer.persisted.revision is not None
        ):
            result._conversation_saved(self.committer.persisted.revision)
            self._saved_run = result, list(self.committer.saved_entries)

    def run_stream_native(self, **kwargs: Any) -> AsyncIterator[Any]:
        if self.deadline is not None:
            kwargs["timeout"] = max(0.0, self.deadline - time.monotonic())
        stream = super().run_stream_native(**kwargs)
        if self.first_event_timeout is None:
            return stream
        return _with_first_event_timeout(stream, self.first_event_timeout, self.committer.trace)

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


def _context(body: dict[str, Any]) -> ChatContext:
    raw = body.get("context")
    try:
        context = ChatContext.model_validate(raw if raw is not None else {})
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
        committer: _TurnCommitter,
    ) -> None:
        self._committer = committer
        self._iterator = aiter(stream)
        self._model = model
        self._release = release
        self._closed = False

    def __aiter__(self) -> _ClosingStream:
        return self

    async def __anext__(self) -> Any:
        try:
            with self._committer.trace.activate():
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
                    try:
                        await self._committer.finish("interrupted")
                    finally:
                        await self._model.__aexit__(None, None, None)
        finally:
            self._release()
            self._committer.trace.finish(self._committer.outcome)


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

    bind("data_freshness", ticker=context.ticker)
    if context.market != "global":
        bind("global_map", market=context.market)
    if context.market in (*get_args(SectorMarketCode), "global"):
        for tool in ("market_sector", "sector_headline"):
            bind(tool, market=context.market)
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
            bind("compare_benchmarks", start=context.start, end=context.end)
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


def _request_key(body: dict[str, Any], context: ChatContext) -> str | None:
    request_id = body.get("requestId")
    if request_id is None:
        return None
    if not isinstance(request_id, str) or not CONVERSATION_ID.fullmatch(request_id):
        raise HTTPException(422, detail={"code": "assistant_request_id_invalid"})
    match body:
        case {
            "trigger": "submit-message",
            "messages": [{"role": "user", "id": str(uid), "parts": parts}],
        }:
            identity = [
                body["id"],
                request_id,
                uid,
                parts,
                body.get("routeId"),
                body.get("reasoning"),
                context.model_dump(mode="json", exclude={"snapshot_id"}),
            ]
            return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return None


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
            if isinstance(message_id, str) and (
                get_ui_message_id(msg) == message_id
                or (msg.metadata or {}).get("turn_message_id") == message_id
            ):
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
    on_verified_block: Callable[[str, str], None] | None = None
    instrumentation: Instrumentation | None = None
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
            raise HTTPException(status_code=429, detail={"code": "model_concurrency_limit"})
        self._active[key] = time.monotonic()

    async def status(self) -> dict[str, Any]:
        """Whether a turn could start now, without calling the model."""

        if self.check_ready is None:
            return {"ready": True, "code": None, "provider": None, "models": []}
        return await self.check_ready()

    async def preset_blocks(
        self,
        question: str,
        *,
        deps: AssistantDeps,
        bound: BoundModel,
        tools: Sequence[Callable],
        limits: UsageLimits,
        remaining_seconds: float,
        scope: str | None = None,
    ) -> AsyncIterator[tuple[str, MaxAIBlockData]]:
        state = TurnState()
        sources = {}
        turn = _TurnCommitter(
            trace=current_trace() or TurnTrace(),
            store=InMemoryConversationStore(),
            table=state.facts,
            turn_scope=scope,
            timezone=deps.timezone,
            tool_read_keys=state.tool_read_keys,
            on_verified_block=sources.__setitem__,
        )
        turn.bind_conversation(Conversation(), branching=False)
        state.retry_feedback = turn.retry_feedback
        with self.agent.override(toolsets=[], tools=tools):
            async with self.agent.run_stream_events(
                question,
                deps=replace(deps, turn_state=state),
                model=bound.model,
                model_settings=bound.settings,
                capabilities=(*turn.trace.capabilities, *bound.capabilities),
                cancellation_token=bound.cancellation_token,
                usage_limits=limits,
                timeout=remaining_seconds,
            ) as events:
                async for event in _with_first_event_timeout(
                    events, FIRST_EVENT_TIMEOUT_SECONDS, turn.trace
                ):
                    if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
                        chunks = await turn.feed_text(event.part.content)
                    elif isinstance(event, PartDeltaEvent) and isinstance(
                        event.delta, TextPartDelta
                    ):
                        chunks = await turn.feed_text(event.delta.content_delta)
                    elif isinstance(event, FunctionToolCallEvent):
                        chunks = await turn.end_response_buffer()
                    elif isinstance(event, FunctionToolResultEvent):
                        turn.record_tool_result(event.part)
                        continue
                    elif isinstance(event, AgentRunResultEvent):
                        response = event.result.response
                        if response.state != "complete" or response.finish_reason in {
                            "length",
                            "content_filter",
                        }:
                            raise AssistantUnavailable("provider_invalid_output")
                        await turn.finish()
                        if turn.outcome != "answered":
                            raise AssistantUnavailable("provider_invalid_output")
                        chunks = turn.take_terminal_chunks()
                    else:
                        continue
                    for chunk in chunks:
                        if chunk.type == MAXAI_BLOCK_DATA_TYPE:
                            block = MaxAIBlockData.model_validate(chunk.data)
                            yield sources.pop(block.block_id).strip(), block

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
        context = _context(body)
        key = _request_key(body, context)
        self.claim(conversation_id)
        try:
            if key and await self.store.request_completed(key):
                raise HTTPException(409, detail={"code": "assistant_request_completed"})
            return await self._run(request, conversation_id, context, body, key)
        except BaseException:
            self.release(conversation_id)
            raise

    async def _run(
        self,
        request: Request,
        conversation_id: str,
        context: ChatContext,
        body: dict[str, Any],
        request_key: str | None,
    ) -> Response:
        started = time.monotonic()
        trace = TurnTrace(self.instrumentation)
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
                trace.bind(bound)
                zone = _timezone(context.timezone)
                deps = self.deps_for_run(context.page, zone.key)
                if hasattr(deps, "store") and not isinstance(deps.store, TurnSnapshotCache):
                    deps = replace(
                        deps,
                        store=TurnSnapshotCache(
                            deps.store,
                            manifest=getattr(deps, "manifest", None),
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
                if hasattr(deps, "page_bindings"):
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
                turn_state = getattr(deps, "turn_state", None)
                route_cap = next(
                    (cap for cap in bound.capabilities if isinstance(cap, ChatRouteCapability)),
                    None,
                )
                raw_base_url = getattr(model, "base_url", None)
                committer = _TurnCommitter(
                    trace=trace,
                    store=self.store,
                    table=turn_state.facts if turn_state is not None else FactTable(),
                    turn_scope=(turn_context or {}).get("scope"),
                    timezone=zone,
                    replay_key=request_key,
                    route_capability=route_cap,
                    provider_url=raw_base_url if isinstance(raw_base_url, str) else None,
                    tool_read_keys=turn_state.tool_read_keys if turn_state is not None else {},
                    on_verified_block=self.on_verified_block,
                )
                if trace.root.is_recording():
                    committer.attempt_id = f"att_{trace.root.get_span_context().trace_id:032x}"
                if turn_state is not None:
                    turn_state.retry_feedback = committer.retry_feedback
                try:
                    await model.__aenter__()
                except SpendError as exc:
                    status = 503 if str(exc) == "provider_circuit_open" else 429
                    raise HTTPException(status, detail={"code": str(exc)}) from None
                entered = True
                context_summary = run_context(
                    now=self.clock(),
                    timezone=zone,
                    page=context.page,
                    scope=context.scope,
                    period=context.range,
                    ticker=context.ticker,
                    listing=context.listing,
                    lens=context.lens,
                    benchmark=context.benchmark,
                    window=(context.start, context.end) if context.start and context.end else None,
                    index_id=context.index_id,
                    market=context.market,
                    horizon=context.horizon,
                    habit=context.habit,
                    observation=context.observation.describe() if context.observation else None,
                )
                allowed_scopes = getattr(deps, "allowed_scopes", ALL_ACCOUNT_SCOPES)
                if allowed_scopes != ALL_ACCOUNT_SCOPES:
                    scopes = ", ".join(sorted(allowed_scopes)) or "none"
                    context_summary += (
                        f"\nAccount scopes authorized for this turn: {scopes}. "
                        "Aggregates require access to every included account."
                    )
                if context.role:
                    context_summary += f"\nThe user opened the {context.role} reading card."
                capabilities = (
                    *trace.capabilities,
                    *bound.capabilities,
                    *manual_capabilities(),
                    _IntentTurn(committer, "Verified turn context\n" + context_summary),
                )
                response = await _Adapter.dispatch_request(
                    request,
                    agent=self.agent,
                    sdk_version=SDK_VERSION,
                    turn_context=turn_context,
                    first_event_timeout=FIRST_EVENT_TIMEOUT_SECONDS,
                    deadline=deadline,
                    committer=committer,
                    model=model,
                    model_settings={**bound.settings, "framing_announcement": "always"},
                    cancellation_token=bound.cancellation_token,
                    capabilities=capabilities,
                    deps=deps,
                    instructions=INTENT_TOOL_INSTRUCTIONS,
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
        except BaseException as error:
            trace.mark("request")
            trace.error = error_code(error)
            if isinstance(error, HTTPException) and isinstance(error.detail, dict):
                trace.error = error.detail.get("code", "assistant_failed")
            trace.finish("failed")
            if entered and model is not None:
                with anyio.CancelScope(shield=True):
                    await model.__aexit__(None, None, None)
            raise
        trace.mark("request")
        if isinstance(response, StreamingResponse):
            if snapshot_id:
                response.headers["X-Assistant-Snapshot-Id"] = snapshot_id
            response.body_iterator = _ClosingStream(
                response.body_iterator,
                model,
                lambda: self.release(conversation_id),
                committer,
            )
        else:
            trace.finish("failed")
            await model.__aexit__(None, None, None)
            self.release(conversation_id)
        return response

    async def conversations(
        self, *, cursor: str | None = None, limit: int = LIST_LIMIT
    ) -> tuple[list[dict[str, Any]], str | None]:
        before = None
        if cursor is not None:
            stamp, _, key = cursor.partition(",")
            try:
                moment = datetime.fromisoformat(stamp)
                if moment.tzinfo is None or not CONVERSATION_ID.fullmatch(key):
                    raise ValueError
                before = (moment.astimezone(UTC), key)
            except (ValueError, OverflowError):
                raise HTTPException(422, detail={"code": "invalid_cursor"}) from None
        rows = await self.store.conversation_page(CONVERSATION_SCOPE, before, limit + 1)
        if len(rows) <= limit:
            return rows, None
        last = rows[limit - 1]
        stamp = last["updatedAt"].isoformat().replace("+00:00", "Z")
        return rows[:limit], f"{stamp},{last['id']}"

    async def messages(self, conversation_id: str) -> list[dict[str, Any]]:
        _check_conversation_id(conversation_id)
        conversation = await self.store.load(conversation_id, scope=CONVERSATION_SCOPE)
        if conversation is None:
            raise HTTPException(status_code=404, detail={"code": "conversation_not_found"})
        return _dump_ui_messages(conversation.messages)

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


def _dump_ui_messages(messages: Sequence[ModelMessage]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    by_turn: dict[str, dict[str, Any]] = {}
    projected = [
        replace(message, parts=[TextPart("")])
        if isinstance(message, ModelResponse)
        and (message.metadata or {}).get("protocol_version") == 2
        and "outcome" in (message.metadata or {})
        else message
        for message in _strip_internal_deltas(messages)
    ]
    for message in _Adapter.dump_messages(projected, sdk_version=SDK_VERSION):
        item = message.model_dump(mode="json", by_alias=True, exclude_none=True)
        meta = item.get("metadata")
        if (
            item.get("role") != "assistant"
            or not isinstance(meta, dict)
            or meta.get("protocol_version") != 2
            or not isinstance(turn_id := meta.get("turn_message_id"), str)
        ):
            merged.append(item)
            continue
        if "block" in meta:
            parts = [serialize_maxai_block(meta["block"])]
        elif "outcome" in meta:
            parts = [_serialize_turn_outcome(meta["outcome"])]
        else:
            parts = item["parts"]
        clean = {
            k: v
            for k, v in meta.items()
            if k not in {"block", "outcome", "turn_message_id", "replay_key"}
        }
        entry = by_turn.get(turn_id)
        if entry is None:
            entry = {"id": turn_id, "role": "assistant", "metadata": clean, "parts": []}
            by_turn[turn_id] = entry
            merged.append(entry)
        else:
            entry["metadata"].update(clean)
        entry["parts"].extend(parts)
    return merged


__all__ = ["AssistantService", "AssistantUnavailable", "BoundModel", "ChatContext", "DepsForRun"]
