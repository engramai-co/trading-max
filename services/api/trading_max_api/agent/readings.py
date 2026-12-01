"""Generate bounded, evidence-linked readings and cache only complete results."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field
from pydantic_ai import Agent, ModelRetry, UsageLimits
from trading_max.infrastructure import SqliteDatabase

from .deps import AssistantDeps
from .roles import PageRole, ReadingLine, RoleContext, RoleReading
from .runtime import error_code
from .service import RUN_TIMEOUT_SECONDS, AssistantService, AssistantUnavailable

DAILY_BRIEF_LIMIT = 12


class Selection(BaseModel):
    # The model selects the most relevant observations. Each figure, wording and
    # source travel together and cannot be rewritten into a different claim.
    indices: list[int] = Field(min_length=2, max_length=4)


class SingleSelection(BaseModel):
    indices: list[Literal[0]] = Field(min_length=1, max_length=1)


class Restatement(BaseModel):
    index: int
    zh: str = Field(max_length=200)


class Restatements(BaseModel):
    # Each line restates one numbered source sentence. Its English text stays the source's own.
    items: list[Restatement] = Field(min_length=2, max_length=4)


class SingleRestatement(BaseModel):
    items: list[Restatement] = Field(min_length=1, max_length=1)


def _chosen(role: PageRole, facts: list[ReadingLine], output) -> list[ReadingLine] | None:
    """The tool-backed lines an output names, or None when any of them is invalid."""
    if role.restate is None:
        indices, texts = list(output.indices), []
    else:
        indices, texts = [item.index for item in output.items], [item.zh for item in output.items]
    if len(set(indices)) != len(indices) or any(i < 0 or i >= len(facts) for i in indices):
        return None
    if role.restate is None:
        return [facts[i] for i in indices]
    if not all(role.restate(text, facts[i]) for i, text in zip(indices, texts, strict=True)):
        return None
    return [
        facts[i].model_copy(update={"zh": text.strip()})
        for i, text in zip(indices, texts, strict=True)
    ]


def _settled(role: PageRole, partial):
    """Drop the entry that may still be receiving digits or characters."""
    if role.restate is None:
        return Selection.model_construct(indices=partial.indices[:-1])
    return Restatements.model_construct(items=partial.items[:-1])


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

    def reserve(self, day: str, role: PageRole, context: RoleContext, slot: str) -> bool:
        with self.database.transaction(immediate=True) as db:
            db.execute(
                "DELETE FROM assistant_brief_attempts WHERE day < date(?, '-14 days')", (day,)
            )
            count = db.execute(
                "SELECT COUNT(*) FROM assistant_brief_attempts WHERE day=?", (day,)
            ).fetchone()[0]
            if count >= DAILY_BRIEF_LIMIT:
                return False
            return bool(
                db.execute(
                    "INSERT OR IGNORE INTO assistant_brief_attempts VALUES (?, ?, ?, ?)",
                    (day, role.id, role.object_key(context), slot),
                ).rowcount
            )

    def attempted(self, role: PageRole, context: RoleContext, slot: str) -> bool:
        with self.database.read() as db:
            return (
                db.execute(
                    "SELECT 1 FROM assistant_brief_attempts WHERE role=? AND object_key=? AND slot=?",
                    (role.id, role.object_key(context), slot),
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
        reserve: Callable[[], bool] = lambda: True,
    ) -> AsyncIterator[ReadingEvent]:
        readiness_key = "quick_ready" if role.tier == "quick" and not scheduled else "ready"

        async def unavailable_code() -> str | None:
            status = await self.assistant.status()
            if status.get(readiness_key, status["ready"]):
                return None
            return status.get("code") or (
                "provider_not_configured" if status["ready"] else "assistant_unavailable"
            )

        if code := await unavailable_code():
            yield ReadingEvent(type="error", code=code)
            return
        try:
            tools = role.reader(deps, context)
            version = deps.snapshot_id
            as_of = deps.manifest.created_at if deps.manifest else None
            # A material-data digest belongs to the displayed statements or estimates.
            # A scheduled digest for a previous revision cannot describe a new result.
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
        except HTTPException:
            yield ReadingEvent(type="error", code="assistant_busy")
            return
        try:
            yield ReadingEvent(type="reading")
            facts = await asyncio.to_thread(role.facts, tools, context)
            tools.attach_evidence(facts)
            single = len(facts) == 1 and role.allow_single_observation
            if len(facts) < 2 and not single:
                yield ReadingEvent(type="empty")
                return
            if not permitted():
                yield ReadingEvent(type="error", code="assistant_disabled")
                return
            if scheduled:
                bind = self.assistant.bind_background_model
                if bind is None:
                    yield ReadingEvent(type="error", code="assistant_disabled")
                    return
                bound = await bind()
            else:
                bound = await self.assistant.bind_model(role.tier)
            if not permitted() or not reserve():
                yield ReadingEvent(type="error", code="assistant_disabled")
                return
            if role.restate is None:
                output_type = SingleSelection if single else Selection
                items = [
                    {"index": i, "section": fact.section, "observation": fact.en}
                    for i, fact in enumerate(facts)
                ]
            else:
                output_type = SingleRestatement if single else Restatements
                items = [{"index": i, "sentence": fact.en} for i, fact in enumerate(facts)]
            agent = Agent(
                output_type=output_type,
                instructions=role.prompt,
                retries=1,
            )
            prompt = json.dumps(items, ensure_ascii=False)
            async with (
                bound.model,
                agent.run_stream(
                    prompt,
                    model=bound.model,
                    model_settings=bound.settings,
                    cancellation_token=bound.cancellation_token,
                    usage_limits=UsageLimits(request_limit=2),
                    timeout=RUN_TIMEOUT_SECONDS,
                ) as stream,
            ):
                emitted: list[ReadingLine] = []
                async for partial in stream.stream_output():
                    # Only send complete, valid tool-backed lines to the browser.
                    complete = _chosen(role, facts, _settled(role, partial))
                    if complete is not None and complete != emitted:
                        if not permitted():
                            yield ReadingEvent(type="error", code="assistant_disabled")
                            return
                        emitted = complete
                        yield ReadingEvent(type="lines", lines=complete)
                lines = _chosen(role, facts, await stream.get_output())
            if lines is None:
                yield ReadingEvent(type="error", code="provider_invalid_output")
                return
            sections = {fact.section for fact in facts if fact.section}
            if len(sections) <= 4 and not sections.issubset({line.section for line in lines}):
                yield ReadingEvent(type="error", code="provider_invalid_output")
                return
            reading = RoleReading(
                role=role.id,
                version=version,
                snapshot_id=deps.snapshot_id,
                as_of=as_of,
                lines=lines,
            )
            if not permitted() or await unavailable_code():
                yield ReadingEvent(type="error", code="assistant_unavailable")
                return
            with self.database.transaction(immediate=True) as db:
                db.execute(
                    "INSERT OR REPLACE INTO assistant_readings VALUES (?, ?, ?, ?, ?)",
                    (*key, reading.as_of.isoformat(), reading.model_dump_json(by_alias=True)),
                )
                db.execute(
                    "DELETE FROM assistant_readings WHERE role=? AND object_key=? AND version NOT IN (SELECT version FROM assistant_readings WHERE role=? AND object_key=? ORDER BY as_of DESC LIMIT 16)",
                    (*key[:2], *key[:2]),
                )
            yield ReadingEvent(type="result", reading=reading)
        except AssistantUnavailable as exc:
            yield ReadingEvent(type="error", code=exc.code)
        except Exception as exc:
            yield ReadingEvent(type="error", code=error_code(exc))
        finally:
            self.assistant.release(reservation)
