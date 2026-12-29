"""Generate bounded, evidence-linked readings and cache only complete results."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, aclosing
from dataclasses import dataclass, field
from typing import Any, Literal

import anyio
from fastapi import HTTPException
from pydantic import BaseModel, Field
from pydantic_ai import Agent, ModelRetry, RunContext, UsageLimits
from trading_max.infrastructure import SqliteDatabase

from . import service as _service
from .deps import AssistantDeps
from .facts import FactSlot
from .restatement import faithful
from .roles import PageRole, ReadingLine, RoleContext, RoleReading
from .runtime import error_code
from .service import (
    _MODEL_STREAM_EVENTS,
    AssistantService,
    AssistantUnavailable,
    BoundModel,
    _with_first_event_timeout,
)
from .tracing import TurnTrace

DAILY_BRIEF_LIMIT = 12


class Selection(BaseModel):
    indices: list[int] = Field(min_length=2, max_length=4)


class SingleSelection(BaseModel):
    indices: list[Literal[0]] = Field(min_length=1, max_length=1)


def _chosen(facts: list[ReadingLine], indices: list[int]) -> list[ReadingLine] | None:
    if len(set(indices)) != len(indices) or any(i < 0 or i >= len(facts) for i in indices):
        return None
    return [facts[i] for i in indices]


async def _preset_lines(
    assistant: AssistantService,
    role: PageRole,
    facts: list[ReadingLine],
    deps: AssistantDeps,
    bound: BoundModel,
    remaining_seconds: float,
) -> AsyncIterator[list[ReadingLine]]:
    daily = role.id == "daily"
    scope = "broker_total" if daily else "public_research"
    observations: dict[str, ReadingLine] = {}

    async def read_observations(ctx: RunContext[AssistantDeps]) -> dict:
        table = ctx.deps.turn_state.facts
        slots = []

        def register(fact: ReadingLine, field: str, value: str) -> str:
            slot_id = f"f{table.next_id + len(slots)}"
            slots.append(
                FactSlot(slot_id, fact.evidence.tool, field, value, "excerpt", scope, fact.evidence)
            )
            return slot_id

        for fact in facts:
            value = fact.zh if daily else fact.en
            key = register(fact, fact.section or "sentence", value)
            observations[key] = fact
            if not daily:
                for token in re.findall(r"[+−-]?\d+(?:[,.]\d+)*%?|\b[A-Za-z]+\.(?=\s)", value):
                    register(fact, f"{key}.excerpt", token)
        table.commit(slots)
        return {"fact_slots": [slot.wire_summary() for slot in slots]}

    lines = []
    blocks = assistant.preset_blocks(
        role.prompt,
        deps=deps,
        bound=bound,
        tools=[read_observations],
        limits=UsageLimits(request_limit=3, tool_calls_limit=1),
        remaining_seconds=remaining_seconds,
        scope=scope,
    )
    async with aclosing(blocks):
        async for source, block in blocks:
            match = re.match(r"\[\[(f\d+)\]\]", source)
            if not match:
                raise AssistantUnavailable("provider_invalid_output")
            fact = observations.get(match[1])
            if (
                not fact
                or block.citations != [fact.evidence]
                or len(lines) >= 4
                or any(line.evidence == fact.evidence for line in lines)
            ):
                raise AssistantUnavailable("provider_invalid_output")
            if daily:
                if (
                    source[match.end() :].strip() != "。"
                    or fact.section != ("market", "portfolio", "events", "next")[len(lines)]
                ):
                    raise AssistantUnavailable("provider_invalid_output")
                lines.append(fact.model_copy(update={"zh": block.text.strip().removesuffix("。")}))
            else:
                zh = block.text.strip().removeprefix(fact.en).strip()
                if not faithful(zh, fact.en):
                    raise AssistantUnavailable("provider_invalid_output")
                lines.append(fact.model_copy(update={"zh": zh}))
            yield list(lines)
    if len(lines) < (4 if daily else min(2, len(facts))):
        raise AssistantUnavailable("provider_invalid_output")


class ReadingEvent(BaseModel):
    type: Literal["reading", "lines", "result", "error", "empty"]
    reading: RoleReading | None = None
    lines: list[ReadingLine] | None = None
    code: str | None = None

    def encode(self) -> str:
        return self.model_dump_json(by_alias=True, exclude_none=True) + "\n"


@dataclass
class ReadingService:
    assistant: AssistantService
    database: SqliteDatabase
    _pending: dict[tuple[str, str, str], str] = field(default_factory=dict, init=False)

    def cached(
        self, role: PageRole, context: RoleContext, version: str | None, *, scheduled: bool = False
    ) -> RoleReading | None:
        key = (
            ("scheduled:" + role.cache_id) if scheduled or version is None else role.cache_id,
            role.object_key(context),
        )
        with self.database.read() as db:
            if version is None:
                row = db.execute(
                    "SELECT reading_json FROM assistant_readings WHERE role=? AND object_key=? ORDER BY as_of DESC LIMIT 1",
                    key,
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT reading_json FROM assistant_readings WHERE role=? AND object_key=? AND version=?",
                    (*key, version),
                ).fetchone()
        return RoleReading.model_validate_json(row[0]) if row else None

    def publication_version(
        self, role: PageRole, context: RoleContext, snapshot_id: str
    ) -> str | None:
        """The completed writer's version for this exact immutable publication."""
        with self.database.read() as db:
            row = db.execute(
                "SELECT version FROM assistant_readings WHERE role=? AND object_key=? "
                "AND json_extract(reading_json, '$.snapshotId')=? ORDER BY as_of DESC LIMIT 1",
                ("scheduled:" + role.cache_id, role.object_key(context), snapshot_id),
            ).fetchone()
        return row[0] if row else None

    def full(self, day: str) -> bool:
        with self.database.read() as db:
            completed = db.execute(
                "SELECT COUNT(*) FROM assistant_brief_attempts WHERE day=?", (day,)
            ).fetchone()[0]
        return completed + sum(d == day for d in self._pending.values()) >= DAILY_BRIEF_LIMIT

    def reserve(self, day: str, role: PageRole, context: RoleContext, slot: str) -> bool:
        if self.full(day) or self.attempted(role, context, slot):
            return False
        self._pending[role.id, role.object_key(context), slot] = day
        return True

    def attempted(self, role: PageRole, context: RoleContext, slot: str) -> bool:
        key = role.id, role.object_key(context), slot
        if key in self._pending:
            return True
        with self.database.read() as db:
            return (
                db.execute(
                    "SELECT 1 FROM assistant_brief_attempts WHERE role=? AND object_key=? AND slot=?",
                    key,
                ).fetchone()
                is not None
            )

    async def events(
        self,
        role: PageRole,
        context: RoleContext,
        deps: AssistantDeps,
        *,
        scheduled: bool = False,
        cached_only: bool = False,
        latest: bool = False,
        match_data_version: bool = False,
        permitted: Callable[[], bool] = lambda: True,
        slot: str | None = None,
        reserve: Callable[[], bool] = lambda: True,
    ) -> AsyncIterator[ReadingEvent]:
        readiness_key = "quick_ready" if role.tier == "quick" and not scheduled else "ready"

        async def unavailable_code() -> str | None:
            status = await self.assistant.status()
            if status.get(readiness_key, status["ready"]):
                return None
            code = status.get("code") or (
                "provider_not_configured" if status["ready"] else "assistant_unavailable"
            )
            return None if role.deterministic and code == "provider_not_configured" else code

        if code := await unavailable_code():
            yield ReadingEvent(type="error", code=code)
            return
        try:
            tools = role.reader(deps, context)
            version = deps.snapshot_id
            as_of = deps.manifest.created_at if deps.manifest else None
            material = role.data_version is not None and (not latest or match_data_version)
            if not latest and role.record_anchor:
                anchor = await asyncio.to_thread(role.record_anchor, tools, context)
                version, as_of = anchor or (None, None)
            elif material and version:
                version = await asyncio.to_thread(role.data_version, tools, context)
                if (
                    not version
                    and cached_only
                    and latest
                    and match_data_version
                    and role.id == "earnings-brief"
                ):
                    version = self.publication_version(role, context, deps.snapshot_id)
        except (ModelRetry, ValueError):
            yield ReadingEvent(type="error", code="assistant_context_invalid")
            return
        if (not latest or material) and not version:
            yield ReadingEvent(type="empty")
            return
        saved = self.cached(
            role,
            context,
            None if latest and not material else version,
            scheduled=scheduled or latest,
        )
        if cached_only and not latest and role.refresh_cached_facts:
            saved = self.cached(role, context, version, scheduled=True) or saved
        if saved and not latest and role.refresh_cached_facts:
            facts = await asyncio.to_thread(role.facts, tools, context)
            tools.attach_evidence(facts)
            by_section = {fact.section: fact for fact in facts}
            if not all(line.section in by_section for line in saved.lines):
                yield ReadingEvent(type="empty")
                return
            saved = saved.model_copy(
                update={
                    "as_of": deps.manifest.created_at,
                    "snapshot_id": deps.snapshot_id,
                    "lines": [by_section[line.section] for line in saved.lines],
                }
            )
        if saved:
            yield ReadingEvent(type="result", reading=saved)
            return
        if cached_only or not as_of or not version:
            yield ReadingEvent(type="empty")
            return
        key = (
            ("scheduled:" + role.cache_id) if scheduled else role.cache_id,
            role.object_key(context),
            version,
        )
        reservation = "reading:" + json.dumps(key)
        try:
            self.assistant.claim(reservation)
        except HTTPException as exc:
            code = exc.detail["code"] if isinstance(exc.detail, dict) else "assistant_busy"
            yield ReadingEvent(type="error", code=code)
            return
        brief = (role.id, key[1], slot) if slot is not None else None
        reserved = False
        trace = TurnTrace(self.assistant.instrumentation, "reading")
        outcome = "interrupted"

        def failure(code: str) -> ReadingEvent:
            nonlocal outcome
            outcome = "failed"
            trace.error = code
            return ReadingEvent(type="error", code=code)

        try:
            yield ReadingEvent(type="reading")
            deadline = time.monotonic() + _service.RUN_TIMEOUT_SECONDS
            with anyio.move_on_after(max(0.0, deadline - time.monotonic())) as prep_scope:
                with trace.phase("evidence"):
                    facts = await asyncio.to_thread(role.facts, tools, context)
            if prep_scope.cancelled_caught:
                yield failure("assistant_timeout")
                return
            tools.attach_evidence(facts)
            single = len(facts) == 1 and role.allow_single_observation
            if len(facts) < 2 and not single:
                outcome = "unable"
                yield ReadingEvent(type="empty")
                return
            if not permitted():
                yield failure("assistant_disabled")
                return
            if role.deterministic:
                if not (reserved := reserve()):
                    yield failure("assistant_disabled")
                    return
                lines = facts
            else:
                bind = (
                    self.assistant.bind_background_model
                    if scheduled
                    else lambda: self.assistant.bind_model(role.tier)
                )
                if bind is None:
                    yield failure("assistant_disabled")
                    return
                with anyio.move_on_after(max(0.0, deadline - time.monotonic())) as bind_scope:
                    bound = await bind()
                if bind_scope.cancelled_caught:
                    yield failure("assistant_timeout")
                    return
                if not permitted():
                    yield failure("assistant_disabled")
                    return
                trace.bind(bound)
                trace.mark("request")
                async with AsyncExitStack() as stack:
                    stack.enter_context(trace.activate())
                    await stack.enter_async_context(bound.model)
                    if not (reserved := reserve()):
                        yield failure("assistant_disabled")
                        return
                    if role.preset:
                        stream = _preset_lines(
                            self.assistant,
                            role,
                            facts,
                            tools.deps,
                            bound,
                            max(0.0, deadline - time.monotonic()),
                        )
                        async with aclosing(stream):
                            async for lines in stream:
                                if not permitted():
                                    yield failure("assistant_disabled")
                                    return
                                yield ReadingEvent(type="lines", lines=lines)
                    else:
                        output_type = SingleSelection if single else Selection
                        items = [
                            {"index": i, "section": fact.section, "observation": fact.en}
                            for i, fact in enumerate(facts)
                        ]
                        agent = Agent(
                            name="trading-max-reading",
                            capabilities=trace.capabilities,
                            output_type=output_type,
                            instructions=role.prompt,
                            retries=1,
                        )
                        prompt = json.dumps(items, ensure_ascii=False)
                        saw_model_event = False
                        first_event_timeout = _service.FIRST_EVENT_TIMEOUT_SECONDS

                        async def on_model_events(_ctx, stream: AsyncIterator[Any]) -> None:
                            nonlocal saw_model_event
                            if saw_model_event:
                                return
                            async for event in _with_first_event_timeout(
                                stream, first_event_timeout, trace
                            ):
                                if isinstance(event, _MODEL_STREAM_EVENTS):
                                    saw_model_event = True

                        async with agent.run_stream(
                            prompt,
                            model=bound.model,
                            model_settings=bound.settings,
                            cancellation_token=bound.cancellation_token,
                            usage_limits=UsageLimits(request_limit=2),
                            timeout=max(0.0, deadline - time.monotonic()),
                            event_stream_handler=on_model_events,
                        ) as stream:
                            emitted = []
                            async for partial in stream.stream_output():
                                complete = _chosen(facts, partial.indices[:-1])
                                if complete is not None and complete != emitted:
                                    emitted = complete
                                    if not permitted():
                                        yield failure("assistant_disabled")
                                        return
                                    yield ReadingEvent(type="lines", lines=complete)
                            indices = (await stream.get_output()).indices
                            with trace.phase("validation"):
                                lines = _chosen(facts, indices)
                            if lines is None:
                                raise AssistantUnavailable("provider_invalid_output")
                sections = {fact.section for fact in facts if fact.section}
                if len(sections) <= 4 and not sections.issubset({line.section for line in lines}):
                    yield failure("provider_invalid_output")
                    return
            reading = RoleReading(
                role=role.id,
                version=version,
                snapshot_id=deps.snapshot_id,
                as_of=as_of,
                lines=lines,
            )
            if not permitted() or await unavailable_code():
                yield failure("assistant_unavailable")
                return
            with trace.phase("presentation"):
                encoded = reading.model_dump_json(by_alias=True)
            with trace.phase("save"), self.database.transaction(immediate=True) as db:
                db.execute(
                    "INSERT OR REPLACE INTO assistant_readings VALUES (?, ?, ?, ?, ?)",
                    (*key, reading.as_of.isoformat(), encoded),
                )
                db.execute(
                    "DELETE FROM assistant_readings WHERE role=? AND object_key=? AND version NOT IN (SELECT version FROM assistant_readings WHERE role=? AND object_key=? ORDER BY as_of DESC LIMIT 16)",
                    (*key[:2], *key[:2]),
                )
                if brief is not None:
                    day_key = self._pending[brief]
                    db.execute(
                        "DELETE FROM assistant_brief_attempts WHERE day < date(?, '-14 days')",
                        (day_key,),
                    )
                    db.execute(
                        "INSERT INTO assistant_brief_attempts VALUES (?, ?, ?, ?)",
                        (day_key, *brief),
                    )
            outcome = "answered"
            yield ReadingEvent(type="result", reading=reading)
        except AssistantUnavailable as exc:
            yield failure(exc.code)
        except Exception as exc:
            yield failure(error_code(exc))
        finally:
            trace.finish(outcome)
            self.assistant.release(reservation)
            if reserved and brief is not None:
                del self._pending[brief]
