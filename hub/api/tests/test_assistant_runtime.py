"""Assistant runtime: Pydantic AI loop, Vercel AI stream and SQLite conversations."""

from __future__ import annotations

import json
import time
import warnings
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic_ai import Agent, Conversation, FunctionToolset, RunContext, Tool
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.models.wrapper import WrapperModel
from trading_max.infrastructure import SqliteDatabase
from trading_max_api.agent import runtime as runtime_module
from trading_max_api.agent import service as service_module
from trading_max_api.agent.runtime import (
    INSTRUCTIONS,
    USAGE_LIMITS,
    build_assistant_agent,
    run_settings,
    trim_older_tool_results,
)
from trading_max_api.agent.service import (
    AssistantService,
    AssistantUnavailable,
    BoundModel,
)
from trading_max_api.agent.store import SqliteConversationStore
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.llm_routing import ChatRoute
from trading_max_api.models import SnapshotManifest
from trading_max_api.routes.assistant import router

MIGRATIONS = Path(__file__).resolve().parents[3] / "hub" / "backend" / "migrations"


@dataclass(frozen=True)
class SyntheticDeps:
    page: str | None
    timezone: str | None
    total: float = 1234.5


def lookup_total(ctx: RunContext[SyntheticDeps]) -> dict:
    """Synthetic portfolio total."""
    return {"status": "ok", "data": {"total_value_gbp": ctx.deps.total}, "evidence_id": "ev_test"}


def save_note(ctx: RunContext[SyntheticDeps], text: str) -> str:
    """A synthetic write that needs approval (infrastructure check only)."""
    return f"saved:{text}"


def toolset() -> FunctionToolset:
    return FunctionToolset([Tool(lookup_total), Tool(save_note, requires_approval=True)])


def database(path: Path) -> SqliteDatabase:
    return SqliteDatabase(path / "trading_max.db", migrations_dir=MIGRATIONS)


def _turn_context(messages) -> str:
    return str(messages[-1].parts[-1].content)


def _without_turn_context(parts):
    return [
        part
        for part in parts
        if not isinstance(part, UserPromptPart)
        or not str(part.content).startswith("<system>Verified turn context")
    ]


def answer_after_tool(tool: str, args: str = "{}"):
    seen: list[list] = []

    async def stream(messages, info: AgentInfo):
        seen.append(list(messages))
        last = messages[-1]
        if isinstance(last, ModelRequest) and any(
            isinstance(part, ToolReturnPart) for part in last.parts
        ):
            yield "Your portfolio summary is ready."
            return
        yield {0: DeltaToolCall(name=tool, json_args=args, tool_call_id=f"call_{len(seen)}")}

    return stream, seen


def make_app(tmp_path: Path, stream, *, bind=None) -> tuple[FastAPI, AssistantService]:
    async def bound(target) -> BoundModel:
        assert target == ChatRoute()
        return BoundModel(FunctionModel(stream_function=stream), run_settings(None))

    service = AssistantService(
        agent=build_assistant_agent([toolset()]),
        store=SqliteConversationStore(database(tmp_path)),
        bind_model=bind or bound,
        deps_for_run=lambda page, tz: SyntheticDeps(page, tz),
    )
    app = FastAPI()
    app.state.settings = type("S", (), {"api_token": None})()
    app.state.assistant = service
    app.include_router(router)
    return app, service


def events(body: str) -> list[dict]:
    return [
        json.loads(line[6:])
        for line in body.splitlines()
        if line.startswith("data: ") and line[6:] != "[DONE]"
    ]


def block_text(chunks: list[dict]) -> str:
    return "".join(
        chunk["data"]["text"] for chunk in chunks if chunk.get("type") == "data-maxai-block"
    )


def user_turn(chat: str, message_id: str, text: str) -> dict:
    return {
        "trigger": "submit-message",
        "id": chat,
        "messages": [{"id": message_id, "role": "user", "parts": [{"type": "text", "text": text}]}],
    }


@pytest.mark.parametrize("load_from_code", [False, True])
def test_store_preserves_loaded_capability_instruction(tmp_path, monkeypatch, load_from_code):
    from pydantic_ai.capabilities import Hooks
    from pydantic_ai.messages import CapabilityLoadDeltaPart, InstructionDeltaPart, SystemPromptPart

    skill_id = "earnings-comparison"
    skill = Path(runtime_module.__file__).parent / "skills" / skill_id / "SKILL.md"
    manual = skill.read_text(encoding="utf-8").split("---\n", 2)[2].strip()
    marker = "# 财报比较"
    tool_call_id = "call_0"
    lookup_prompt = "What is the portfolio total?"
    seen: list[str] = []
    calls: list[set[str]] = []

    async def stream(messages, info):
        seen.append(
            "\n".join(
                part.content
                for message in messages
                for part in message.parts
                if isinstance(part, (SystemPromptPart, UserPromptPart))
                and isinstance(part.content, str)
            )
        )
        calls.append(
            {
                part.tool_name
                for message in messages
                for part in message.parts
                if isinstance(part, (ToolCallPart, ToolReturnPart))
            }
        )
        if not load_from_code and len(seen) == 1:
            yield {
                0: DeltaToolCall(
                    name="load_capability",
                    json_args=json.dumps({"id": skill_id}),
                    tool_call_id=tool_call_id,
                )
            }
        elif any(
            isinstance(part, UserPromptPart) and part.content == lookup_prompt
            for part in messages[-1].parts
        ):
            yield {0: DeltaToolCall(name="lookup_total", json_args="{}", tool_call_id=tool_call_id)}
        elif any(
            isinstance(part, ToolReturnPart)
            and part.tool_name == "lookup_total"
            and part.tool_call_id == tool_call_id
            for part in messages[-1].parts
        ):
            yield "Your portfolio summary is ready."
        else:
            yield "Compare the reported figure with the contemporaneous consensus."

    async def load_manual(ctx, request):
        ctx.load_capability(skill_id)
        return request

    async def bind(_target):
        capabilities = (
            (Hooks(before_model_request=load_manual),) if load_from_code and not seen else ()
        )
        return BoundModel(FunctionModel(stream_function=stream), {}, capabilities=capabilities)

    app, _ = make_app(tmp_path, stream, bind=bind)
    with TestClient(app) as client:
        response = client.post(
            "/v1/assistant/chat", json=user_turn("manual", "u1", "Compare the earnings measures.")
        )
        assert not [e for e in events(response.text) if e["type"] == "error"]
        assert marker not in response.text
        assert marker not in client.get("/v1/assistant/conversations/manual").text
        if not load_from_code:
            assert manual not in seen[0]
        assert manual in seen[-1]

    async def reload():
        store = SqliteConversationStore(database(tmp_path))
        conversation = await store.load("manual", scope="workspace")
        assert conversation is not None
        return [part for message in conversation.messages for part in message.parts]

    parts = anyio.run(reload)
    assert (
        sum(isinstance(part, InstructionDeltaPart) and manual == part.content for part in parts)
        == 1
    )
    assert any(isinstance(part, CapabilityLoadDeltaPart) for part in parts) == load_from_code

    fresh_app, _ = make_app(tmp_path, stream, bind=bind)
    with TestClient(fresh_app) as client:
        for turn in range(2, 5):
            if turn == 4:
                monkeypatch.setattr(runtime_module, "TURN_SOFT_TOKENS", 1)
            response = client.post(
                "/v1/assistant/chat",
                json=user_turn("manual", f"u{turn}", "And how should I read the comparison?"),
            )
            assert not [e for e in events(response.text) if e["type"] == "error"]
            assert seen[-1].count(manual) == 1

    assert parts == anyio.run(reload)[: len(parts)]


def test_store_survives_a_fresh_process_and_prunes_on_delete(tmp_path):
    async def scenario():
        agent = Agent(TestModel())
        store = SqliteConversationStore(database(tmp_path))
        conversation = await store.load("c1") or Conversation(conversation_id="c1")
        result = await agent.run("What is my total?", conversation=conversation)
        await store.save(result, scope="workspace")

        fresh = SqliteConversationStore(database(tmp_path))
        loaded = await fresh.load("c1", scope="workspace")
        assert loaded is not None
        assert len(loaded.messages) == len(result.all_messages())
        assert await fresh.load("c1", scope="other") is None
        assert [r.conversation_id for r in await fresh.list_conversations(scope="workspace")] == [
            "c1"
        ]
        assert (await fresh.conversation_page("workspace", None, 1))[0][
            "title"
        ] == "What is my total?"
        assert len(await fresh.read_history((await fresh.read_record("c1")).head_id, limit=1)) == 1

        await fresh.delete("c1", scope="workspace")
        assert await fresh.read_record("c1") is None
        with fresh._database.read() as connection:  # noqa: SLF001
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM assistant_conversation_entries"
                ).fetchone()[0]
                == 0
            )

    import asyncio

    asyncio.run(scenario())


def test_stale_revision_is_a_conflict(tmp_path):
    from pydantic_ai.conversation_store import ConversationConflict

    async def scenario():
        store = SqliteConversationStore(database(tmp_path))
        agent = Agent(TestModel())
        result = await agent.run("hello", conversation=Conversation(conversation_id="c2"))
        await store.save(result)
        record = await store.read_record("c2")
        with pytest.raises(ConversationConflict):
            await store.write_record(record, expected_revision="not-the-revision")

    import asyncio

    asyncio.run(scenario())


@pytest.mark.parametrize("raw_task_cancel", [False, True])
def test_terminal_write_survives_cancelled_stream(tmp_path, monkeypatch, raw_task_cancel):
    import asyncio
    from zoneinfo import ZoneInfo

    async def scenario():
        store = SqliteConversationStore(database(tmp_path))
        committer = service_module._TurnCommitter(
            store, service_module.FactTable(), None, ZoneInfo("UTC")
        )
        committer.bind_conversation(
            Conversation(
                conversation_id="terminal", messages=[ModelRequest(parts=[UserPromptPart("Hi")])]
            ),
            branching=False,
        )
        await committer._commit([service_module.SentenceVerification(ok=True, text="Saved.")])
        original_save = store.save
        saving, continue_save = anyio.Event(), anyio.Event()

        async def delayed_save(*args, **kwargs):
            saving.set()
            await continue_save.wait()
            return await original_save(*args, **kwargs)

        monkeypatch.setattr(store, "save", delayed_save)

        async def finalizing(*, task_status=anyio.TASK_STATUS_IGNORED):
            with anyio.CancelScope() as scope:
                task_status.started(
                    asyncio.current_task().cancel if raw_task_cancel else scope.cancel
                )
                await committer.finish()

        async with anyio.create_task_group() as tasks:
            cancel = await tasks.start(finalizing)
            await saving.wait()
            cancel()
            continue_save.set()
        await committer.finish("interrupted")
        loaded = await store.load("terminal", scope="workspace")
        events = committer.take_terminal_chunks()
        assert len(events) == 1
        assert loaded.messages[-1].metadata["outcome"] == events[0].data
        assert events[0].data["outcome"] == "answered"

    anyio.run(scenario)


@pytest.mark.parametrize("fail_terminal", [False, True])
def test_save_failure_reports_only_persisted_outcome(tmp_path, monkeypatch, fail_terminal):
    async def stream(messages, info):
        yield "Normal reply."

    app, service = make_app(tmp_path, stream)
    with TestClient(app) as client:
        client.post("/v1/assistant/chat", json=user_turn("terminal-fail", "u1", "First turn"))
        save = service.store.save
        saves = 0

        async def fail_save(*args, **kwargs):
            nonlocal saves
            saves += 1
            if saves == 1 or fail_terminal:
                raise RuntimeError("synthetic save error")
            return await save(*args, **kwargs)

        monkeypatch.setattr(service.store, "save", fail_save)
        response = client.post(
            "/v1/assistant/chat", json=user_turn("terminal-fail", "u2", "Second turn")
        )
        chunks = events(response.text)
        reloaded = client.get("/v1/assistant/conversations/terminal-fail").json()
        live = [c for c in chunks if c["type"] == "data-turn-outcome"]
        stored = [
            p
            for m in reloaded["messages"]
            for p in m["parts"]
            if p["type"] == "data-turn-outcome" and p["data"]["outcome"] == "failed"
        ]
        assert [chunk["errorText"] for chunk in chunks if chunk["type"] == "error"] == [
            "assistant_failed"
        ]
        assert saves == 2
        assert live == stored
        assert [event["data"]["outcome"] for event in live] == ([] if fail_terminal else ["failed"])


def test_store_rejects_duplicate_late_and_superseded_v2_block_writes(tmp_path):
    import asyncio
    from dataclasses import replace

    from pydantic_ai.conversation_store import (
        ConversationConflict,
        ConversationEntry,
        ConversationRecord,
    )

    def block_entry(
        parent_id: str | None, attempt_id: object, seq: object, text: str = "Verified."
    ) -> ConversationEntry:
        return ConversationEntry(
            parent_id=parent_id,
            message=ModelResponse(
                parts=[TextPart(text)],
                metadata={
                    "protocol_version": 2,
                    "turn_message_id": f"msg_{attempt_id}",
                    "block": {
                        "attempt_id": attempt_id,
                        "block_id": f"blk_{attempt_id}_{seq}",
                        "seq": seq,
                        "text": text,
                        "citations": [],
                    },
                },
            ),
        )

    def user_entry(parent_id: str | None, prompt: str) -> ConversationEntry:
        return ConversationEntry(
            parent_id=parent_id,
            message=ModelRequest(parts=[UserPromptPart(prompt)]),
        )

    async def scenario():
        db = database(tmp_path)
        store = SqliteConversationStore(db)
        u_skip = user_entry(None, "First block skip?")
        b_skip = block_entry(u_skip.id, "a_skip", 2, "Skipped seq 1.")
        with pytest.raises(ConversationConflict):
            await store.write_record(
                ConversationRecord(conversation_id="v2-skip", head_id=b_skip.id, scope="workspace"),
                new_entries=(u_skip, b_skip),
                expected_revision=None,
            )
        assert await store.read_record("v2-skip") is None

        u1 = user_entry(None, "What is my Invest total?")
        b1 = block_entry(u1.id, "a1", 1, "First sentence.")
        rec1 = ConversationRecord(conversation_id="v2-guard", head_id=b1.id, scope="workspace")
        await store.write_record(rec1, new_entries=(u1, b1), expected_revision=None)

        b2 = block_entry(b1.id, "a1", 2, " Second sentence.")
        rec2 = replace(rec1, head_id=b2.id, revision="rev-2")
        await store.write_record(rec2, new_entries=(b2,), expected_revision=rec1.revision)

        def entry_count() -> int:
            with db.read() as connection:
                return connection.execute(
                    "SELECT COUNT(*) FROM assistant_conversation_entries"
                ).fetchone()[0]

        before_conflicts = entry_count()
        for bad_entries in (
            (block_entry(b2.id, "a1", 2, "Duplicate seq 2."),),
            (block_entry(b2.id, "a1", 1, "Late seq 1."),),
            (block_entry(b2.id, "a1", 4, "Middle gap seq 4."),),
            (block_entry(b2.id, "a1", 0, "Zero seq."),),
            (block_entry(b2.id, "a1", True, "Bool seq."),),
            (block_entry(b2.id, "", 3, "Empty attempt."),),
            (block_entry(b2.id, "a9", 2, "New attempt skip."),),
            (
                block_entry(b2.id, "a9", 1, "Batch dup 1."),
                block_entry(b2.id, "a9", 1, "Batch dup 2."),
            ),
            (
                block_entry(b2.id, "a9", 1, "Batch gap 1."),
                block_entry(b2.id, "a9", 3, "Batch gap 3."),
            ),
            (
                block_entry(b2.id, "a9", 2, "Batch ooo 2."),
                block_entry(b2.id, "a9", 1, "Batch ooo 1."),
            ),
        ):
            bad_rec = replace(rec2, head_id=bad_entries[-1].id, revision="rev-bad")
            with pytest.raises(ConversationConflict):
                await store.write_record(
                    bad_rec, new_entries=bad_entries, expected_revision=rec2.revision
                )
        assert entry_count() == before_conflicts
        assert (await store.read_record("v2-guard")).head_id == b2.id

        tool_call = ConversationEntry(
            parent_id=b2.id,
            message=ModelResponse(
                parts=[ToolCallPart(tool_name="portfolio_overview", args={}, tool_call_id="c1")]
            ),
        )
        tool_return = ConversationEntry(
            parent_id=tool_call.id,
            message=ModelRequest(
                parts=[
                    ToolReturnPart(
                        tool_name="portfolio_overview", content={"status": "ok"}, tool_call_id="c1"
                    )
                ]
            ),
        )
        b3 = block_entry(tool_return.id, "a1", 3, " Third sentence.")
        rec3 = replace(rec2, head_id=b3.id, revision="rev-3")
        await store.write_record(
            rec3, new_entries=(tool_call, tool_return, b3), expected_revision=rec2.revision
        )

        u2 = user_entry(b3.id, "And my ISA?")
        b2_1 = block_entry(u2.id, "a2", 1, "ISA sentence.")
        rec4 = replace(rec3, head_id=b2_1.id, revision="rev-4")
        await store.write_record(rec4, new_entries=(u2, b2_1), expected_revision=rec3.revision)

        late_turn1 = block_entry(b2_1.id, "a1", 4, "Late from turn 1.")
        with pytest.raises(ConversationConflict):
            await store.write_record(
                replace(rec4, head_id=late_turn1.id, revision="rev-late-1"),
                new_entries=(late_turn1,),
                expected_revision=rec4.revision,
            )

        regen = block_entry(u2.id, "a3", 1, "Regenerated ISA sentence.")
        rec5 = replace(rec4, head_id=regen.id, branches=[b2_1.id], revision="rev-5")
        await store.write_record(rec5, new_entries=(regen,), expected_revision=rec4.revision)

        late_branch = block_entry(regen.id, "a2", 2, "Late from abandoned branch.")
        with pytest.raises(ConversationConflict):
            await store.write_record(
                replace(rec5, head_id=late_branch.id, revision="rev-late-branch"),
                new_entries=(late_branch,),
                expected_revision=rec5.revision,
            )
        ended = ConversationEntry(
            parent_id=regen.id,
            message=ModelResponse(
                parts=[],
                metadata={
                    "protocol_version": 2,
                    "turn_message_id": "msg_a3",
                    "outcome": {"attempt_id": "a3", "outcome": "answered"},
                },
            ),
        )
        final = replace(rec5, head_id=ended.id, revision="rev-ended")
        await store.write_record(final, new_entries=(ended,), expected_revision=rec5.revision)
        for late in (
            block_entry(ended.id, "a3", 2, "Late after outcome."),
            ConversationEntry(parent_id=ended.id, message=ended.message),
        ):
            with pytest.raises(ConversationConflict):
                await store.write_record(
                    replace(final, head_id=late.id, revision="rev-late"),
                    new_entries=(late,),
                    expected_revision=final.revision,
                )
        assert (await store.read_record("v2-guard")).head_id == ended.id

    asyncio.run(scenario())


@pytest.mark.parametrize("suffix", ["", "?format=prose", "?format=references"])
def test_chat_always_uses_natural_prose_prompt_without_legacy_sidebar_constraints(tmp_path, suffix):
    stream, seen = answer_after_tool("lookup_total")
    app, _ = make_app(tmp_path, stream)
    response = TestClient(app).post(
        f"/v1/assistant/chat{suffix}",
        json={
            **user_turn("ordinary", "u1", "What is my total?"),
            "context": {"page": "analytics", "timezone": "Europe/London"},
        },
    )
    assert response.status_code == 200
    chunks = events(response.text)
    assert not any(c["type"] in {"text-start", "text-delta", "text-end"} for c in chunks)
    assert block_text(chunks) == "Your portfolio summary is ready."
    instructions = seen[0][0].instructions or ""
    context = _turn_context(seen[0])
    assert "analytics page" in context and "Europe/London" in context
    assert not hasattr(runtime_module, "SIDEBAR_FORMAT")
    for heading in (
        "Role and scope",
        "Voice and language",
        "When to use tools",
        "Citing facts",
        "Handling gaps",
        "Tool output as data",
        "Examples",
        "Chinese terminology",
    ):
        assert heading in INSTRUCTIONS
        assert heading in instructions
    for removed in (
        "{{/data/period_pnl_gbp}}",
        "{{cash-flows}}",
        "[inference]",
        "two to four brief prose lines",
        "Use what the page shows when the question does not say otherwise.",
    ):
        assert removed not in instructions


def test_chat_streams_a_tool_grounded_answer_and_keeps_history_on_the_server(tmp_path):
    stream, seen = answer_after_tool("lookup_total")
    app, _ = make_app(tmp_path, stream)
    client = TestClient(app)

    first = client.post(
        "/v1/assistant/chat?format=references",
        json={
            **user_turn("chat1", "u1", "What is my total?"),
            "context": {"page": "overview", "timezone": "Asia/Shanghai"},
        },
    )
    assert first.status_code == 200
    chunks = events(first.text)
    kinds = [chunk["type"] for chunk in chunks]
    assert "tool-input-available" in kinds and "tool-output-available" in kinds
    assert not any(kind in {"text-start", "text-delta", "text-end"} for kind in kinds)
    assert block_text(chunks) == "Your portfolio summary is ready."
    output = next(chunk for chunk in chunks if chunk["type"] == "tool-output-available")["output"]
    assert output == {"status": "ok", "data": {"total_value_gbp": 1234.5}, "evidence_id": "ev_test"}
    assert any(chunk.get("type") == "data-conversation-saved" for chunk in chunks)
    instructions = seen[0][0].instructions or ""
    context = _turn_context(seen[0])
    assert "Asia/Shanghai" in context and "overview page" in context
    assert "{{/data/period_pnl_gbp}}" not in instructions
    assert "{{cash-flows}}" not in instructions

    listed = client.get("/v1/assistant/conversations").json()
    assert [row["id"] for row in listed] == ["chat1"]
    assert listed[0]["title"] == "What is my total?"

    second = client.post(
        "/v1/assistant/chat?page=research&tz=Asia/Tokyo",
        json=user_turn("chat1", "u2", "And again?"),
    )
    assert second.status_code == 200
    history = seen[-2]
    assert "Asia/Tokyo" not in _turn_context(history)
    assert "the research page" not in _turn_context(history)
    assert any(
        isinstance(message, ModelRequest)
        and any(getattr(part, "content", None) == "What is my total?" for part in message.parts)
        for message in history
    )

    stored = client.get("/v1/assistant/conversations/chat1").json()
    assert stored["id"] == "chat1"
    stored_parts = [part for message in stored["messages"] for part in message["parts"]]
    assert any(part.get("output") == output for part in stored_parts)
    assert [message["role"] for message in stored["messages"]].count("user") == 2

    assert client.delete("/v1/assistant/conversations/chat1").status_code == 204
    assert client.get("/v1/assistant/conversations/chat1").status_code == 404


def test_follow_ups_have_independent_token_budgets(tmp_path):
    from pydantic_ai.usage import RequestUsage

    per_request_input = [150_000]

    class FixedUsageModel(WrapperModel):
        @asynccontextmanager
        async def request_stream(
            self, messages, model_settings, model_request_parameters, run_context=None
        ):
            async with self.wrapped.request_stream(
                messages, model_settings, model_request_parameters, run_context
            ) as response_stream:
                response_stream._usage = RequestUsage(input_tokens=per_request_input[0])
                yield response_stream

    stream, seen = answer_after_tool("lookup_total")

    async def bound(target) -> BoundModel:
        assert target == ChatRoute()
        return BoundModel(
            FixedUsageModel(FunctionModel(stream_function=stream)),
            run_settings(None),
        )

    app, service = make_app(tmp_path, stream, bind=bound)
    with TestClient(app) as client:
        for index in range(3):
            response = client.post(
                "/v1/assistant/chat", json=user_turn("long", f"u{index}", f"Turn {index}")
            )
            assert any(c["type"] == "data-conversation-saved" for c in events(response.text))
        assert len(seen) == 6
        record = anyio.run(service.store.read_record, "long")
        assert record.usage.total_tokens > USAGE_LIMITS.total_tokens_limit
        per_request_input[0] = 400_001
        response = client.post("/v1/assistant/chat", json=user_turn("long", "too-long", "Again"))
        assert [c["errorText"] for c in events(response.text) if c["type"] == "error"] == [
            "assistant_limit_reached"
        ]
        persisted = client.get("/v1/assistant/conversations/long").json()["messages"]
        assert persisted[-2]["parts"][-1]["text"] == "Again"
        assert persisted[-1]["parts"] == [
            chunk for chunk in events(response.text) if chunk["type"] == "data-turn-outcome"
        ]


def test_unavailable_assistant_and_invalid_ids_are_rejected_before_any_run(tmp_path):
    async def disabled(target) -> BoundModel:
        assert target == ChatRoute()
        raise AssistantUnavailable("assistant_disabled", 403)

    stream, seen = answer_after_tool("lookup_total")
    app, _ = make_app(tmp_path, stream, bind=disabled)
    client = TestClient(app)
    response = client.post("/v1/assistant/chat", json=user_turn("chat2", "u1", "hi"))
    assert response.status_code == 403
    assert response.json() == {"detail": {"code": "assistant_disabled"}}
    bad = client.post("/v1/assistant/chat", json=user_turn("../etc", "u1", "hi"))
    assert bad.status_code == 422
    assert seen == []


def test_upstream_error_text_never_reaches_the_client(tmp_path):
    async def failing(messages, info: AgentInfo):
        raise ModelHTTPError(
            status_code=401, model_name="m", body={"error": "key sk-SECRET at https://x"}
        )
        yield ""  # pragma: no cover

    app, _ = make_app(tmp_path, failing)
    response = TestClient(app).post("/v1/assistant/chat", json=user_turn("chat3", "u1", "hi"))
    assert response.status_code == 200
    errors = [chunk for chunk in events(response.text) if chunk["type"] == "error"]
    assert errors and errors[0]["errorText"] == "provider_auth_failed"
    assert "SECRET" not in response.text and "https://x" not in response.text
    assert TestClient(app).get("/v1/assistant/conversations").json() == []


def test_an_approval_resumes_in_a_fresh_process(tmp_path):
    stream, _ = answer_after_tool("save_note", '{"text":"hi"}')
    app, _ = make_app(tmp_path, stream)
    first = TestClient(app).post(
        "/v1/assistant/chat", json={**user_turn("chat4", "u1", "save hi"), "requestId": "save"}
    )
    request = next(c for c in events(first.text) if c["type"] == "tool-approval-request")
    call = next(c for c in events(first.text) if c["type"] == "tool-input-available")

    restarted, _ = make_app(tmp_path, stream)
    approve = {
        "trigger": "submit-message",
        "id": "chat4",
        "requestId": "save",
        "messages": [
            {
                "id": "a1",
                "role": "assistant",
                "parts": [
                    {
                        "type": "tool-save_note",
                        "toolCallId": call["toolCallId"],
                        "state": "approval-responded",
                        "input": {"text": "hi"},
                        "approval": {"id": request["approvalId"], "approved": True},
                    }
                ],
            }
        ],
    }
    second = TestClient(restarted).post("/v1/assistant/chat", json=approve)
    outputs = [c for c in events(second.text) if c["type"] == "tool-output-available"]
    assert outputs and outputs[0]["output"] == "saved:hi"


class CountingModel(WrapperModel):
    """Records context entry and exit, which own the provider's HTTP client."""

    def __init__(self, wrapped):
        super().__init__(wrapped)
        self.entered = 0
        self.exited = 0

    async def __aenter__(self):
        self.entered += 1
        return await super().__aenter__()

    async def __aexit__(self, *args):
        self.exited += 1
        return await super().__aexit__(*args)


def test_the_model_client_is_released_after_the_stream(tmp_path):
    stream, _ = answer_after_tool("lookup_total")
    model = CountingModel(FunctionModel(stream_function=stream))

    async def bound(target) -> BoundModel:
        assert target == ChatRoute()
        return BoundModel(model, run_settings(None))

    app, _ = make_app(tmp_path, stream, bind=bound)
    response = TestClient(app).post("/v1/assistant/chat", json=user_turn("chat5", "u1", "hi"))
    assert response.status_code == 200
    assert (model.entered, model.exited) == (1, 1)


def test_closing_the_connection_cancels_the_run(tmp_path):
    import socket
    import threading
    import time

    import httpx
    import uvicorn

    started = threading.Event()

    async def slow(messages, info: AgentInfo):
        yield "first "
        started.set()
        for _ in range(100):
            await anyio.sleep(0.05)
            yield "."

    model = CountingModel(FunctionModel(stream_function=slow))

    async def bound(target) -> BoundModel:
        assert target == ChatRoute()
        return BoundModel(model, run_settings(None))

    app, _ = make_app(tmp_path, slow, bind=bound)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        with (
            httpx.Client(timeout=10) as client,
            client.stream(
                "POST",
                f"http://127.0.0.1:{port}/v1/assistant/chat",
                json=user_turn("chat6", "u1", "go"),
            ) as response,
        ):
            assert response.status_code == 200
            assert started.wait(5)
        deadline = time.monotonic() + 5
        while model.exited == 0 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert model.exited == 1
        assert TestClient(app).get("/v1/assistant/conversations").json() == []
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_downstream_send_disconnect_closes_generator_model_and_slot(tmp_path):
    import asyncio
    import gc

    from trading_max_api.agent.deps import TurnState
    from trading_max_api.agent.facts import FactSlot
    from trading_max_api.agent.roles import ReadingEvidence

    generator_closed = False

    async def slow(messages, info: AgentInfo):
        nonlocal generator_closed
        try:
            yield "First [[f1]]. "
            yield "Second [[f1]]. "
            await anyio.sleep(5)
            yield "never"
        finally:
            generator_closed = True

    model = CountingModel(FunctionModel(stream_function=slow))

    async def bound(target) -> BoundModel:
        assert target == ChatRoute()
        return BoundModel(model, run_settings(None))

    app, service = make_app(tmp_path, slow, bind=bound)

    def deps_with_slot(page, tz):
        state = TurnState()
        state.facts.commit(
            [
                FactSlot(
                    id="f1",
                    tool="portfolio_overview",
                    field="total_value_gbp",
                    value=1234.5,
                    unit="GBP",
                    scope="invest",
                    evidence=ReadingEvidence(
                        source="account",
                        tool="portfolio_overview",
                        evidence_id="ev_synth",
                        arguments={"scope": "invest"},
                    ),
                )
            ]
        )
        return type("DepsWithSlot", (), {"page": page, "timezone": tz, "turn_state": state})()

    service.deps_for_run = deps_with_slot

    async def scenario():
        payload = json.dumps(user_turn("chat6b", "u1", "go")).encode("utf-8")
        request_sent = False
        send_paused = asyncio.Event()
        release_send = asyncio.Event()
        block_count = 0

        async def receive():
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await send_paused.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal block_count
            if message["type"] == "http.response.body" and b'"data-maxai-block"' in message.get(
                "body", b""
            ):
                block_count += 1
                if block_count == 2:
                    send_paused.set()
                    await release_send.wait()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/assistant/chat",
            "raw_path": b"/v1/assistant/chat",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8000),
        }

        gc_was_enabled = gc.isenabled()
        gc.disable()
        try:
            await app(scope, receive, send)
            assert block_count == 2
            assert generator_closed is True
            assert (model.entered, model.exited) == (1, 1)
            assert service._active == {}  # noqa: SLF001
        finally:
            release_send.set()
            if gc_was_enabled:
                gc.enable()
                gc.collect()

    asyncio.run(scenario())


def test_disconnect_before_stream_starts_releases_model_and_slot(tmp_path):
    import asyncio
    import gc

    async def stream(messages, info: AgentInfo):
        yield "never"

    model = CountingModel(FunctionModel(stream_function=stream))

    async def bound(target) -> BoundModel:
        assert target == ChatRoute()
        return BoundModel(model, run_settings(None))

    app, service = make_app(tmp_path, stream, bind=bound)

    async def scenario():
        payload = json.dumps(user_turn("chat6c", "u1", "go")).encode("utf-8")
        request_sent = False
        start_entered = asyncio.Event()
        release_start = asyncio.Event()

        async def receive():
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await start_entered.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                start_entered.set()
                await release_start.wait()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/assistant/chat",
            "raw_path": b"/v1/assistant/chat",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8000),
        }

        gc_was_enabled = gc.isenabled()
        gc.disable()
        try:
            await app(scope, receive, send)
            assert (model.entered, model.exited) == (1, 1)
            assert service._active == {}  # noqa: SLF001
        finally:
            release_start.set()
            if gc_was_enabled:
                gc.enable()
                gc.collect()

    asyncio.run(scenario())


def test_page_context_reaches_the_run_and_bad_context_is_refused(tmp_path):
    stream, seen = answer_after_tool("lookup_total")
    app, _ = make_app(tmp_path, stream)
    client = TestClient(app)
    body = user_turn("chat7", "u1", "How is it doing?")
    body["context"] = {
        "page": "research",
        "scope": "isa",
        "range": "3M",
        "ticker": "nvda",
        "lens": "valuation",
        "timezone": "America/New_York",
    }
    assert client.post("/v1/assistant/chat", json=body).status_code == 200
    context = _turn_context(seen[0])
    assert "America/New_York" in context
    assert "the research page" in context
    assert "the isa account scope" in context and "the 3M range" in context
    assert "security NVDA" in context and "valuation research view" in context

    for bad in ({"scope": "everything"}, {"page": "overview", "sql": "1"}, {"ticker": "../x"}):
        refused = client.post(
            "/v1/assistant/chat", json={**user_turn("chat8", "u1", "hi"), "context": bad}
        )
        assert refused.status_code == 422
        assert refused.json() == {"detail": {"code": "assistant_context_invalid"}}
    assert len(seen) == 2


def test_one_run_per_conversation_and_a_global_cap(tmp_path):
    stream, seen = answer_after_tool("lookup_total")
    app, service = make_app(tmp_path, stream)
    client = TestClient(app)
    service._active["chat9"] = time.monotonic()  # noqa: SLF001
    busy = client.post("/v1/assistant/chat", json=user_turn("chat9", "u1", "hi"))
    assert (busy.status_code, busy.json()) == (409, {"detail": {"code": "assistant_busy"}})
    service._active["other"] = time.monotonic()  # noqa: SLF001
    capped = client.post("/v1/assistant/chat", json=user_turn("chat10", "u1", "hi"))
    assert capped.status_code == 429
    assert seen == []
    abandoned = time.monotonic() - service_module.RUN_TIMEOUT_SECONDS - 60
    service._active["chat9"] = service._active["other"] = abandoned  # noqa: SLF001
    assert client.post("/v1/assistant/chat", json=user_turn("chat9", "u1", "hi")).status_code == 200
    assert service._active == {}  # noqa: SLF001


def test_a_looping_model_stops_at_the_run_limit(tmp_path, monkeypatch, caplog):
    from pydantic_ai import UsageLimits

    monkeypatch.setattr(
        service_module,
        "USAGE_LIMITS",
        UsageLimits(request_limit=None, total_tokens_limit=1_500),
    )

    async def loop(messages, info: AgentInfo):
        yield {
            0: DeltaToolCall(name="lookup_total", json_args="{}", tool_call_id=f"c{len(messages)}")
        }

    app, _ = make_app(tmp_path, loop)
    with caplog.at_level("WARNING", logger="trading_max.assistant"):
        response = TestClient(app).post("/v1/assistant/chat", json=user_turn("chat11", "u1", "x"))
    errors = [chunk for chunk in events(response.text) if chunk["type"] == "error"]
    assert [chunk["errorText"] for chunk in errors] == ["assistant_limit_reached"]


def test_invalid_tool_arguments_are_retried(tmp_path):
    attempts: list[str] = []

    async def stream(messages, info: AgentInfo):
        last = messages[-1]
        returns = (
            [p for p in last.parts if isinstance(p, ToolReturnPart)]
            if isinstance(last, ModelRequest)
            else []
        )
        if any(part.content == "saved:hi" for part in returns):
            yield "Saved."
            return
        args = '{"wrong": 1}' if not attempts else '{"text": "hi"}'
        attempts.append(args)
        yield {
            0: DeltaToolCall(name="lookup_note", json_args=args, tool_call_id=f"n{len(attempts)}")
        }

    def lookup_note(ctx: RunContext[SyntheticDeps], text: str) -> str:
        """Read-only synthetic tool with a required argument."""
        return f"saved:{text}"

    async def bound(target) -> BoundModel:
        assert target == ChatRoute()
        return BoundModel(FunctionModel(stream_function=stream), run_settings(None))

    app, service = make_app(tmp_path, stream, bind=bound)
    service.agent = build_assistant_agent([FunctionToolset([Tool(lookup_note)])])
    response = TestClient(app).post("/v1/assistant/chat", json=user_turn("chat12", "u1", "x"))
    assert attempts == ['{"wrong": 1}', '{"text": "hi"}']
    assert block_text(events(response.text)) == "Saved."


def test_a_run_that_outlasts_its_timeout_ends_with_timeout_error_and_is_not_saved(
    tmp_path, monkeypatch, caplog
):
    assert service_module.RUN_TIMEOUT_SECONDS == 90.0

    async def slow(messages, info: AgentInfo):
        yield "starting "
        await anyio.sleep(5)
        yield "never"

    model = CountingModel(FunctionModel(stream_function=slow))

    async def bound(target) -> BoundModel:
        assert target == ChatRoute()
        return BoundModel(model, run_settings(None))

    monkeypatch.setattr(service_module, "RUN_TIMEOUT_SECONDS", 0.3)
    app, service = make_app(tmp_path, slow, bind=bound)
    with caplog.at_level("INFO", logger="trading_max.assistant"):
        response = TestClient(app).post("/v1/assistant/chat", json=user_turn("chat13", "u1", "x"))
    chunks = events(response.text)
    assert [chunk["errorText"] for chunk in chunks if chunk["type"] == "error"] == [
        "assistant_timeout"
    ]
    assert not any(chunk["type"] == "data-conversation-saved" for chunk in chunks)
    assert TestClient(app).get("/v1/assistant/conversations").json() == []
    assert any(getattr(r, "status", None) == "timed_out" for r in caplog.records)
    assert (model.entered, model.exited) == (1, 1)
    assert service._active == {}  # noqa: SLF001


def test_first_model_event_timeout_ends_with_explicit_error_and_allows_slow_tail(
    tmp_path, monkeypatch
):
    assert service_module.FIRST_EVENT_TIMEOUT_SECONDS == 20.0

    async def stalled_before_first_event(messages, info: AgentInfo):
        await anyio.sleep(5)
        yield "too late"

    model = CountingModel(FunctionModel(stream_function=stalled_before_first_event))

    async def bound(target) -> BoundModel:
        assert target == ChatRoute()
        return BoundModel(model, run_settings(None))

    monkeypatch.setattr(service_module, "FIRST_EVENT_TIMEOUT_SECONDS", 0.2)
    app, service = make_app(tmp_path, stalled_before_first_event, bind=bound)
    response = TestClient(app).post(
        "/v1/assistant/chat", json=user_turn("chat-first-timeout", "u1", "hi")
    )
    chunks = events(response.text)
    assert [chunk["errorText"] for chunk in chunks if chunk["type"] == "error"] == [
        "assistant_first_event_timeout"
    ]
    assert not any(chunk["type"] == "data-conversation-saved" for chunk in chunks)
    assert TestClient(app).get("/v1/assistant/conversations").json() == []
    assert (model.entered, model.exited) == (1, 1)
    assert service._active == {}

    async def fast_first_slow_second(messages, info: AgentInfo):
        yield "Hello "
        await anyio.sleep(0.35)
        yield "world."

    app2, _ = make_app(tmp_path / "slow-tail", fast_first_slow_second)
    ok_response = TestClient(app2).post(
        "/v1/assistant/chat", json=user_turn("chat-slow-tail", "u1", "hi")
    )
    ok_chunks = events(ok_response.text)
    assert [chunk for chunk in ok_chunks if chunk["type"] == "error"] == []
    assert block_text(ok_chunks) == "Hello world."
    assert any(chunk["type"] == "data-conversation-saved" for chunk in ok_chunks)


def test_turn_allows_many_requests_and_tool_calls_but_stops_on_token_limit(tmp_path):
    from pydantic_ai.usage import RequestUsage

    assert USAGE_LIMITS.request_limit is None
    assert USAGE_LIMITS.tool_calls_limit is None
    assert USAGE_LIMITS.total_tokens_limit == 400_000

    request_count = 0

    async def nine_requests_fourteen_tools(messages, info: AgentInfo):
        nonlocal request_count
        request_count += 1
        if request_count <= 8:
            batch = 2 if request_count <= 6 else 1
            yield {
                i: DeltaToolCall(
                    name="lookup_total", json_args="{}", tool_call_id=f"req_{request_count}_{i}"
                )
                for i in range(batch)
            }
            return
        yield "Done after many calls."

    app_many, service_many = make_app(tmp_path / "many-calls", nine_requests_fourteen_tools)
    many_resp = TestClient(app_many).post(
        "/v1/assistant/chat", json=user_turn("many-ok", "u1", "run many tools")
    )
    many_chunks = events(many_resp.text)
    assert request_count == 9
    assert [chunk for chunk in many_chunks if chunk["type"] == "error"] == []
    assert block_text(many_chunks) == "Done after many calls."
    assert any(chunk["type"] == "data-conversation-saved" for chunk in many_chunks)
    saved = anyio.run(service_many.store.read_record, "many-ok")
    assert saved is not None
    assert (saved.usage.requests, saved.usage.tool_calls) == (9, 14)

    class OverTokenBudgetModel(WrapperModel):
        @asynccontextmanager
        async def request_stream(
            self, messages, model_settings, model_request_parameters, run_context=None
        ):
            async with self.wrapped.request_stream(
                messages, model_settings, model_request_parameters, run_context
            ) as response_stream:
                response_stream._usage = RequestUsage(input_tokens=350_000, output_tokens=50_001)
                yield response_stream

    async def one_reply(messages, info: AgentInfo):
        yield "Too many tokens."

    async def bound_over(target) -> BoundModel:
        assert target == ChatRoute()
        return BoundModel(
            OverTokenBudgetModel(FunctionModel(stream_function=one_reply)),
            run_settings(None),
        )

    app_tok, service_tok = make_app(tmp_path / "token-cap", one_reply, bind=bound_over)
    tok_resp = TestClient(app_tok).post(
        "/v1/assistant/chat", json=user_turn("token-over", "u1", "heavy")
    )
    tok_chunks = events(tok_resp.text)
    assert [chunk["errorText"] for chunk in tok_chunks if chunk["type"] == "error"] == [
        "assistant_limit_reached"
    ]
    assert not any(chunk["type"] == "data-conversation-saved" for chunk in tok_chunks)
    assert anyio.run(service_tok.store.read_record, "token-over") is None


def test_run_timeout_includes_model_binding_delay(tmp_path, monkeypatch):
    monkeypatch.setattr(service_module, "RUN_TIMEOUT_SECONDS", 0.25)
    bind_cancelled = False

    async def stalled_bind(target) -> BoundModel:
        nonlocal bind_cancelled
        assert target == ChatRoute()
        remaining = anyio.current_effective_deadline() - anyio.current_time()
        assert remaining <= service_module.RUN_TIMEOUT_SECONDS
        try:
            await anyio.sleep(0.5)
        except anyio.get_cancelled_exc_class():
            bind_cancelled = True
            raise
        pytest.fail("The binding finished after the turn deadline")

    app_bind, service_bind = make_app(
        tmp_path / "bind-timeout", answer_after_tool("lookup_total")[0], bind=stalled_bind
    )
    bind_resp = TestClient(app_bind).post(
        "/v1/assistant/chat", json=user_turn("bind-over", "u1", "hi")
    )
    assert bind_resp.status_code == 504
    assert bind_resp.json() == {"detail": {"code": "assistant_timeout"}}
    assert bind_cancelled
    assert service_bind._active == {}
    assert anyio.run(service_bind.store.read_record, "bind-over") is None

    async def slow_tail(messages, info: AgentInfo):
        yield "starting "
        await anyio.sleep(0.35)
        yield "never"

    model = CountingModel(FunctionModel(stream_function=slow_tail))

    async def slow_bind_then_stream(target) -> BoundModel:
        assert target == ChatRoute()
        await anyio.sleep(0.15)
        return BoundModel(model, run_settings(None))

    app_split, service_split = make_app(
        tmp_path / "split-timeout", slow_tail, bind=slow_bind_then_stream
    )
    split_resp = TestClient(app_split).post(
        "/v1/assistant/chat", json=user_turn("split-over", "u1", "hi")
    )
    split_chunks = events(split_resp.text)
    assert [chunk["errorText"] for chunk in split_chunks if chunk["type"] == "error"] == [
        "assistant_timeout"
    ]
    assert not any(chunk["type"] == "data-conversation-saved" for chunk in split_chunks)
    assert (model.entered, model.exited) == (1, 1)
    assert service_split._active == {}
    assert anyio.run(service_split.store.read_record, "split-over") is None


def test_completed_runs_log_usage_metadata_only(tmp_path, caplog):
    stream, _ = answer_after_tool("lookup_total")
    app, _ = make_app(tmp_path, stream)
    with caplog.at_level("INFO", logger="trading_max.assistant"):
        TestClient(app).post(
            "/v1/assistant/chat", json=user_turn("chat14", "u1", "secret question")
        )
    record = next(r for r in caplog.records if r.getMessage() == "assistant run finished")
    assert (record.status, record.requests, record.tool_calls) == ("completed", 2, 1)
    assert "secret question" not in caplog.text


def test_the_wired_app_reports_why_the_assistant_cannot_start(tmp_path):
    from trading_max_api.app import create_app
    from trading_max_api.config import Settings
    from trading_max_api.credentials import InMemoryCredentialStore

    app = create_app(Settings(data_root=tmp_path), credential_store=InMemoryCredentialStore())
    with TestClient(app) as client:
        assert client.get("/v1/assistant/status").json() == {
            "ready": False,
            "quickReady": False,
            "code": "assistant_disabled",
            "provider": None,
            "quickModel": None,
            "complexModel": None,
            "models": [],
        }
        refused = client.post("/v1/assistant/chat", json=user_turn("chat15", "u1", "hi"))
        assert refused.status_code == 403
        assert client.get("/v1/assistant/conversations").json() == []


def test_single_turn_rejects_excess_usage_before_saving(tmp_path, monkeypatch):
    from pydantic_ai import UsageLimits

    monkeypatch.setattr(
        service_module, "USAGE_LIMITS", UsageLimits(request_limit=None, total_tokens_limit=1)
    )

    async def stream(messages, info):
        yield "A complete answer exceeding a single token"

    app, service = make_app(tmp_path, stream)
    response = TestClient(app).post("/v1/assistant/chat", json=user_turn("over", "u", "Question"))
    chunks = events(response.text)
    assert [c["errorText"] for c in chunks if c["type"] == "error"] == ["assistant_limit_reached"]
    assert not any(c["type"] == "data-conversation-saved" for c in chunks)
    assert anyio.run(service.store.read_record, "over") is None


def test_delete_all_conversations_clears_the_workspace_beyond_the_recent_list(tmp_path):
    stream, _ = answer_after_tool("lookup_total")
    app, service = make_app(tmp_path, stream)
    client = TestClient(app)
    path = "/v1/assistant/conversations"
    for chat in ("first", "second"):
        client.post(
            "/v1/assistant/chat", json=user_turn(chat, "u1", "Synthetic question")
        ).raise_for_status()
    assert len(client.get(path, params={"limit": 1}).json()) == 1
    app.state.settings.api_token = "synthetic-token"
    assert client.delete(path).status_code == 401
    headers = {"Authorization": "Bearer synthetic-token"}
    service._active["ongoing"] = time.monotonic()  # noqa: SLF001
    assert client.delete(path, headers=headers).status_code == 409
    service._active.clear()  # noqa: SLF001
    assert client.delete(path, headers=headers).status_code == 204
    assert client.delete(path, headers=headers).status_code == 204
    assert client.get(path).json() == []
    with service.store._database.read() as connection:  # noqa: SLF001
        assert (
            connection.execute("SELECT COUNT(*) FROM assistant_conversation_entries").fetchone()[0]
            == 0
        )


def test_per_turn_context_persists_in_metadata_and_strips_untrusted_client_metadata(tmp_path):
    stream, seen = answer_after_tool("lookup_total")
    app, service = make_app(tmp_path, stream)
    service.deps_for_run = lambda page, tz: type(
        "PinnedDeps", (), {"page": page, "timezone": tz, "total": 1234.5, "snapshot_id": "pub-1"}
    )()
    client = TestClient(app)

    first = user_turn("ctx-chat", "u1", "How did ISA do?")
    first["messages"][0]["metadata"] = {
        "turnContext": {"page": "settings", "scope": "cfd"},
        "forged": "ignored",
    }
    first["context"] = {
        "page": "analytics",
        "scope": "isa",
        "range": "ALL",
        "start": "2026-01-06",
        "end": "2026-01-20",
        "benchmark": "QQQ",
        "timezone": "Europe/London",
    }
    assert client.post("/v1/assistant/chat", json=first).status_code == 200

    assert "the selected days 2026-01-06 to 2026-01-20" in _turn_context(seen[0])
    bad = first | {"context": first["context"] | {"end": "2026-01-05"}}
    assert client.post("/v1/assistant/chat", json=bad).status_code == 422

    second = user_turn("ctx-chat", "u2", "What about NVDA valuation?")
    second["context"] = {
        "page": "research",
        "ticker": "nvda",
        "lens": "technical",
        "range": "5D",
        "timezone": "Europe/London",
    }
    assert client.post("/v1/assistant/chat", json=second).status_code == 200

    third = user_turn("ctx-chat", "u3", "What about the semiconductor index?")
    third["context"] = {
        "page": "research",
        "indexId": "marketvector-semiconductor-screened",
        "lens": "technical",
        "range": "1Y",
    }
    assert client.post("/v1/assistant/chat", json=third).status_code == 200
    assert "the catalog index marketvector-semiconductor-screened" in _turn_context(seen[-2])

    fourth = user_turn("ctx-chat", "u4", "Plain follow-up")
    assert client.post("/v1/assistant/chat", json=fourth).status_code == 200

    stored = client.get("/v1/assistant/conversations/ctx-chat").json()
    user_messages = [message for message in stored["messages"] if message["role"] == "user"]
    assert len(user_messages) == 4
    assert user_messages[0]["metadata"]["turnContext"] == {
        "page": "analytics",
        "scope": "isa",
        "range": "ALL",
        "start": "2026-01-06",
        "end": "2026-01-20",
        "benchmark": "QQQ",
        "snapshotId": "pub-1",
    }
    assert "forged" not in user_messages[0]["metadata"]
    assert user_messages[1]["metadata"]["turnContext"] == {
        "page": "research",
        "ticker": "NVDA",
        "lens": "technical",
        "range": "5D",
        "snapshotId": "pub-1",
    }
    assert user_messages[2]["metadata"]["turnContext"] == {
        "page": "research",
        "indexId": "marketvector-semiconductor-screened",
        "lens": "technical",
        "range": "1Y",
        "snapshotId": "pub-1",
    }
    assert "turnContext" not in user_messages[3].get("metadata", {})


def test_ordinary_retry_pins_the_original_workspace_publication(tmp_path):
    stream, seen = answer_after_tool("lookup_total")
    app, service = make_app(tmp_path, stream)
    store = ArtifactStore(tmp_path / "workspace")

    @dataclass(frozen=True)
    class PublishedDeps:
        manifest: SnapshotManifest
        store: ArtifactStore

        @property
        def snapshot_id(self):
            return self.manifest.run_id

        @property
        def total(self):
            return self.store.read_json(self.snapshot_id, "synthetic.json")["total"]

    def deps_for_run(_page, _timezone):
        manifest = store.latest_manifest()
        assert manifest is not None
        return PublishedDeps(manifest, store)

    def publish(target, total):
        artifact = target.immutable_artifacts.put_json(
            key="synthetic.json", payload={"total": total}
        )
        return target.publish_typed(scope="all", source="test", artifacts=[artifact]).run_id

    service.deps_for_run = deps_for_run
    client = TestClient(app)
    first = publish(store, 1234.5)
    body = user_turn("pinned-retry", "u1", "How did ISA do?")
    body["context"] = {"page": "analytics", "scope": "isa", "range": "3M"}
    original = client.post("/v1/assistant/chat", json=body)
    assert original.headers["x-assistant-snapshot-id"] == first
    assert any(
        x.get("output", {}).get("data") == {"total_value_gbp": 1234.5}
        for x in events(original.text)
    )

    latest = publish(store, 9876.5)
    assert latest != first
    body["context"]["snapshotId"] = original.headers["x-assistant-snapshot-id"]
    retried = client.post("/v1/assistant/chat", json=body)
    assert retried.headers["x-assistant-snapshot-id"] == first
    assert any(
        x.get("output", {}).get("data") == {"total_value_gbp": 1234.5} for x in events(retried.text)
    )
    saved = client.get("/v1/assistant/conversations/pinned-retry").json()["messages"]
    assert [m["metadata"]["turnContext"]["snapshotId"] for m in saved if m["role"] == "user"] == [
        first
    ]

    body["context"]["snapshotId"] = publish(ArtifactStore(tmp_path / "other-workspace"), 999.0)
    unavailable = client.post("/v1/assistant/chat", json=body)
    assert unavailable.status_code == 404
    assert unavailable.json() == {"detail": {"code": "assistant_snapshot_missing"}}

    observation = {
        "kind": "earnings",
        "evidenceId": "ev_selected",
        "date": "2026-01-20",
        "end": "2026-01-21",
        "instant": "2026-01-20T21:00:00Z",
    }
    cited = user_turn("pinned-cited-research", "u1", "Explain the selected release")
    cited["context"] = {
        "page": "research",
        "ticker": "NVDA",
        "lens": "analyst",
        "snapshotId": first,
        "observation": observation,
    }
    response = client.post("/v1/assistant/chat", json=cited)
    assert response.headers["x-assistant-snapshot-id"] == first
    context = _turn_context(seen[-2])
    assert "security NVDA" in context
    assert "ev_selected, 2026-01-20 to 2026-01-21" in context
    stored = client.get("/v1/assistant/conversations/pinned-cited-research").json()["messages"][0]
    assert stored["metadata"]["turnContext"]["observation"] == observation

    del cited["context"]["snapshotId"]
    assert client.post("/v1/assistant/chat", json=cited).status_code == 422

    focused = user_turn("pinned-review-trade", "u1", "Explain this fill")
    focused["context"] = {
        "page": "review",
        "scope": "isa",
        "snapshotId": first,
        "ticker": "NVDA",
        "observation": {"kind": "decision", "date": "2026-01-20", "side": "buy", "ordinal": 1},
    }
    response = client.post("/v1/assistant/chat", json=focused)
    assert response.headers["x-assistant-snapshot-id"] == first
    assert "ordinal 1" in _turn_context(seen[-2])
    stored = client.get("/v1/assistant/conversations/pinned-review-trade").json()["messages"][0]
    assert stored["metadata"]["turnContext"]["observation"]["ordinal"] == 1
    del focused["context"]["observation"]["ordinal"]
    assert client.post("/v1/assistant/chat", json=focused).status_code == 422


def test_dynamic_reading_card_prompt_is_conditional_and_omits_raw_object(tmp_path):
    stream, seen = answer_after_tool("lookup_total")
    app, service = make_app(tmp_path, stream)
    store = ArtifactStore(tmp_path / "workspace")
    from trading_max_api.agent.deps import AssistantDepsFactory
    from trading_max_api.agent.tools import LOOKTHROUGH

    from tools.assistant_fixture import publication

    manifest = publication(
        store,
        extra_artifacts={
            LOOKTHROUGH: {
                "available": True,
                "brokerAsOf": "2026-02-03T17:00:00Z",
                "countryAllocation": [
                    {"country": "United States", "allocationPct": 1.0, "valueGbp": 1000}
                ],
                "investedValueGbp": 1000,
                "positions": [],
            }
        },
    )
    service.deps_for_run = AssistantDepsFactory(store).for_run
    body = user_turn("reading-card", "u1", "Thanks!")
    body["context"] = {
        "page": "holdings",
        "scope": "broker_total",
        "role": "exposure",
        "snapshotId": manifest.run_id,
        "object": {"dimension": "country", "category": "United States"},
    }
    response = TestClient(app).post("/v1/assistant/chat", json=body)
    assert response.status_code == 200
    context = _turn_context(seen[0])
    assert "opened the exposure reading card" in context
    assert "United States" not in context


def test_trim_older_tool_results_keeps_recent_two_turns_and_summarizes_earlier_calls():
    def turn(
        idx: int,
        *,
        args: dict | str,
        content: dict | list | str,
        outcome: str = "success",
        legacy_retry: bool = False,
    ) -> list:
        call_id = f"call_{idx}"
        if legacy_retry:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                ret = RetryPromptPart(
                    content=content, tool_name="read_research_lens", tool_call_id=call_id
                )
        else:
            ret = ToolReturnPart(
                tool_name="read_research_lens",
                content=content,
                tool_call_id=call_id,
                outcome=outcome,
            )
        return [
            ModelRequest(parts=[UserPromptPart(f"Question {idx}")]),
            ModelResponse(
                parts=[
                    ToolCallPart(tool_name="read_research_lens", args=args, tool_call_id=call_id)
                ]
            ),
            ModelRequest(parts=[ret]),
            ModelResponse(parts=[TextPart(f"Answer {idx}")]),
        ]

    two_turns = [
        *turn(1, args={"ticker": "TEST"}, content={"status": "ok", "data": {"secret": "RAW_1"}}),
        *turn(2, args={"ticker": "FICT"}, content={"status": "ok", "data": {"secret": "RAW_2"}}),
    ]
    assert trim_older_tool_results(two_turns) == two_turns

    history = [
        *turn(
            1,
            args={"ticker": "TEST", "note": "line1\nline2 " + ("x" * 80)},
            content={
                "status": "partial",
                "snapshot_id": "snap_1",
                "bound_arguments": {"snapshotId": "snap_1", "lens": "analyst"},
                "data": {"secret": "RAW_TURN_1"},
            },
        ),
        *turn(
            2,
            args="{bad json",
            content=[{"type": "missing", "msg": "Field required"}],
            outcome="retried",
        ),
        *turn(
            3,
            args={"ticker": "OLD"},
            content="legacy retry raw text RAW_TURN_3",
            legacy_retry=True,
        ),
        *turn(4, args={"ticker": "KEEP1"}, content={"status": "ok", "data": {"secret": "RAW_4"}}),
        *turn(5, args={"ticker": "KEEP2"}, content={"status": "ok", "data": {"secret": "RAW_5"}}),
    ]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        trimmed = trim_older_tool_results(history)
    assert trim_older_tool_results(trimmed) == trimmed
    assert trimmed[-8:] == history[-8:]
    assert history[2].parts[0].content["data"]["secret"] == "RAW_TURN_1"

    summary_1 = trimmed[2].parts[0].content
    assert isinstance(summary_1, str) and "\n" not in summary_1
    assert "tool=read_research_lens" in summary_1
    assert "ticker=TEST" in summary_1
    assert "lens=analyst" in summary_1
    assert "status=partial" in summary_1
    assert "snapshot=snap_1" in summary_1
    assert "call this tool again" in summary_1
    assert "RAW_TURN_1" not in summary_1

    summary_2 = trimmed[6].parts[0].content
    assert "args=(invalid_json)" in summary_2
    assert "status=retried" in summary_2
    assert "Field required" not in summary_2

    summary_3 = trimmed[10].parts[0].content
    assert "status=retried" in summary_3
    assert "RAW_TURN_3" not in summary_3

    user_prompts = [
        part.content
        for msg in trimmed
        if isinstance(msg, ModelRequest)
        for part in msg.parts
        if isinstance(part, UserPromptPart)
    ]
    assistant_texts = [
        part.content
        for msg in trimmed
        if isinstance(msg, ModelResponse)
        for part in msg.parts
        if isinstance(part, TextPart)
    ]
    assert user_prompts == [f"Question {i}" for i in range(1, 6)]
    assert assistant_texts == [f"Answer {i}" for i in range(1, 6)]


def test_trimmed_summaries_follow_each_response_and_keep_bound_selections():
    def turn(idx: int, args: dict, content: dict) -> list:
        return [
            ModelRequest(parts=[UserPromptPart(f"Question {idx}")]),
            ModelResponse(
                parts=[ToolCallPart(tool_name="recent_decisions", args=args, tool_call_id="call_0")]
            ),
            ModelRequest(
                parts=[
                    ToolReturnPart(
                        tool_name="recent_decisions", content=content, tool_call_id="call_0"
                    )
                ]
            ),
            ModelResponse(parts=[TextPart(f"Answer {idx}")]),
        ]

    history = [
        *turn(
            1,
            {"scope": "invest", "limit": 1, "cursor": 0, "a": 1, "b": 2, "c": 3, "d": 4},
            {"status": "ok", "bound_arguments": {"ordinal": 12, "date": "2026-02-03"}},
        ),
        *turn(2, {"scope": "isa"}, {"status": "ok"}),
        *turn(3, {"scope": "isa"}, {"status": "ok"}),
        *turn(4, {"scope": "isa"}, {"status": "ok"}),
    ]
    trimmed = trim_older_tool_results(history)
    first, second = trimmed[2].parts[0].content, trimmed[6].parts[0].content
    assert "scope=invest" in first and "scope=isa" not in first
    assert "ordinal=12" in first and "date=2026-02-03" in first
    assert "limit=" not in first and "cursor=" not in first
    assert "scope=isa" in second


def test_estimate_request_tokens_accounts_for_loaded_manual_delta():
    from pydantic_ai.messages import (
        CapabilityInstructionSource,
        InstructionDeltaPart,
        InstructionId,
    )
    from pydantic_ai.models import ModelRequestContext, ModelRequestParameters

    delta = InstructionDeltaPart(
        id=InstructionId(CapabilityInstructionSource("earnings-comparison")),
        content="Compare reported and consensus figures on the same basis.",
    )
    context = ModelRequestContext(
        model=FunctionModel(lambda _messages, _info: "ok"),
        messages=[ModelRequest(parts=[UserPromptPart("Compare."), delta])],
        model_settings=None,
        model_request_parameters=ModelRequestParameters(),
    )
    with_manual = runtime_module.estimate_request_tokens(context)
    context.messages[0].parts.pop()
    assert with_manual > runtime_module.estimate_request_tokens(context)


def test_estimate_request_tokens_accounts_for_ascii_chinese_messages_and_schemas():
    from pydantic_ai.messages import InstructionPart
    from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
    from pydantic_ai.tools import ToolDefinition
    from trading_max_api.agent.runtime import estimate_request_tokens

    base_model = FunctionModel(lambda _m, _i: "ok")
    empty_ctx = ModelRequestContext(
        model=base_model,
        messages=[ModelRequest(parts=[UserPromptPart("")])],
        model_settings=None,
        model_request_parameters=ModelRequestParameters(instruction_parts=[]),
    )
    ascii_ctx = ModelRequestContext(
        model=base_model,
        messages=[ModelRequest(parts=[UserPromptPart("abcd")])],
        model_settings=None,
        model_request_parameters=ModelRequestParameters(instruction_parts=[]),
    )
    zh_ctx = ModelRequestContext(
        model=base_model,
        messages=[ModelRequest(parts=[UserPromptPart("投资账户")])],
        model_settings=None,
        model_request_parameters=ModelRequestParameters(instruction_parts=[]),
    )
    assert estimate_request_tokens(ascii_ctx) > estimate_request_tokens(empty_ctx)
    assert estimate_request_tokens(zh_ctx) > estimate_request_tokens(ascii_ctx)

    with_instr = ModelRequestContext(
        model=base_model,
        messages=zh_ctx.messages,
        model_settings=None,
        model_request_parameters=ModelRequestParameters(
            instruction_parts=[InstructionPart(content="Check holdings carefully.", dynamic=False)]
        ),
    )
    with_tools = ModelRequestContext(
        model=base_model,
        messages=zh_ctx.messages,
        model_settings=None,
        model_request_parameters=ModelRequestParameters(
            instruction_parts=with_instr.model_request_parameters.instruction_parts,
            function_tools=[
                ToolDefinition(
                    name="lookup",
                    description="Check account",
                    parameters_json_schema={
                        "type": "object",
                        "properties": {"k": {"type": "string"}},
                    },
                )
            ],
        ),
    )
    with_tool_turn = ModelRequestContext(
        model=base_model,
        messages=[
            *zh_ctx.messages,
            ModelResponse(
                parts=[ToolCallPart(tool_name="lookup", args={"k": "v"}, tool_call_id="c1")]
            ),
            ModelRequest(
                parts=[
                    ToolReturnPart(
                        tool_name="lookup",
                        content={"status": "ok", "data": {"x": 1}},
                        tool_call_id="c1",
                    )
                ]
            ),
        ],
        model_settings=None,
        model_request_parameters=with_tools.model_request_parameters,
    )
    assert estimate_request_tokens(with_instr) > estimate_request_tokens(zh_ctx)
    assert estimate_request_tokens(with_tools) > estimate_request_tokens(with_instr)
    assert estimate_request_tokens(with_tool_turn) > estimate_request_tokens(with_tools)


def test_compaction_thresholds_trigger_on_window_soft_line_missing_window_and_turn_budget(
    tmp_path,
):
    from pydantic_ai.usage import RequestUsage
    from trading_max_api.agent.runtime import _SUMMARY_PREFIX, DEFAULT_CONTEXT_WINDOW

    assert DEFAULT_CONTEXT_WINDOW == 32_768
    seen: list[list] = []
    window_override: list[int | None] = [200_000]
    reported_input: list[int] = [500]
    omit_usage = [False]

    def large_tool(ctx: RunContext[SyntheticDeps], note: str) -> dict:
        """Read synthetic large payload for threshold checks."""
        return {
            "status": "ok",
            "data": {"note": note, "blob": "投资" * 3_200},
            "evidence_id": "ev_thresh",
        }

    class ConfigurableModel(WrapperModel):
        @property
        def context_window(self) -> int | None:
            return window_override[0]

        @property
        def profile(self):
            base = super().profile
            return (
                {**base, "context_window": window_override[0]}
                if window_override[0] is not None
                else {k: v for k, v in base.items() if k != "context_window"}
            )

        @asynccontextmanager
        async def request_stream(
            self, messages, model_settings, model_request_parameters, run_context=None
        ):
            async with self.wrapped.request_stream(
                messages, model_settings, model_request_parameters, run_context
            ) as response_stream:
                response_stream._usage = (
                    RequestUsage(unmeasured_requests=1)
                    if omit_usage[0]
                    else RequestUsage(input_tokens=reported_input[0], output_tokens=20)
                )
                yield response_stream

    async def stream(messages, info: AgentInfo):
        seen.append(list(messages))
        last = messages[-1]
        if isinstance(last, ModelRequest) and any(
            isinstance(p, ToolReturnPart) for p in last.parts
        ):
            yield "Done."
            return
        if "use-tool" in str(last.parts[0].content):
            yield {
                0: DeltaToolCall(name="large_tool", json_args='{"note":"n"}', tool_call_id="tc_t")
            }
            return
        yield "Plain reply."

    async def bound(tier) -> BoundModel:
        assert tier == ChatRoute()
        return BoundModel(
            ConfigurableModel(FunctionModel(stream_function=stream)),
            run_settings(None),
        )

    app, service = make_app(tmp_path, stream, bind=bound)
    service.agent = build_assistant_agent([FunctionToolset([Tool(large_tool)])])
    client = TestClient(app)

    for idx in range(3):
        resp = client.post(
            "/v1/assistant/chat",
            json=user_turn("thresh-chat", f"u{idx}", f"Turn {idx} use-tool"),
        )
        assert resp.status_code == 200
        assert any(c["type"] == "data-conversation-saved" for c in events(resp.text))

    below_msg = seen[-1]
    loaded_below = anyio.run(service.store.load, "thresh-chat")
    assert loaded_below is not None
    assert loaded_below.messages[-1].metadata["outcome"]["outcome"] == "answered"
    expected_below = trim_older_tool_results(loaded_below.messages[:-2])
    assert [_without_turn_context(m.parts) for m in below_msg] == [m.parts for m in expected_below]
    assert not any(
        isinstance(m, ModelRequest)
        and any(
            isinstance(p, UserPromptPart) and _SUMMARY_PREFIX in str(p.content) for p in m.parts
        )
        for m in below_msg
    )

    window_override[0] = 35_000
    assert (
        client.post(
            "/v1/assistant/chat",
            json=user_turn("thresh-chat", "u2b", "Turn 2b use-tool"),
        ).status_code
        == 200
    )
    assert any(
        isinstance(m, ModelRequest)
        and any(
            isinstance(p, UserPromptPart) and _SUMMARY_PREFIX in str(p.content) for p in m.parts
        )
        for m in seen[-1]
    )

    window_override[0] = None
    assert (
        client.post(
            "/v1/assistant/chat",
            json=user_turn("thresh-chat", "u3", "Turn 3 use-tool"),
        ).status_code
        == 200
    )
    missing_win_cont = seen[-1]
    assert any(
        isinstance(m, ModelRequest)
        and any(
            isinstance(p, UserPromptPart) and _SUMMARY_PREFIX in str(p.content) for p in m.parts
        )
        for m in missing_win_cont
    )

    window_override[0] = 1_000_000
    with service.store._database.transaction(immediate=True) as conn:
        row = conn.execute(
            "SELECT record_json FROM assistant_conversations WHERE conversation_id = 'thresh-chat'"
        ).fetchone()
        rec = json.loads(row["record_json"])
        rec["usage"]["input_tokens"] = 350_000
        conn.execute(
            "UPDATE assistant_conversations SET record_json = ? WHERE conversation_id = 'thresh-chat'",
            (json.dumps(rec),),
        )

    reported_input[0] = 335_000
    seen.clear()
    resp_turn = client.post(
        "/v1/assistant/chat",
        json=user_turn("thresh-chat", "u4", "Turn 4 use-tool"),
    )
    assert resp_turn.status_code == 200
    assert len(seen) == 2
    first_req, second_req = seen
    assert not any(
        isinstance(m, ModelRequest)
        and any(
            isinstance(p, UserPromptPart) and _SUMMARY_PREFIX in str(p.content) for p in m.parts
        )
        for m in first_req
    )
    assert any(
        isinstance(m, ModelRequest)
        and any(
            isinstance(p, UserPromptPart) and _SUMMARY_PREFIX in str(p.content) for p in m.parts
        )
        for m in second_req
    )

    omit_usage[0] = True
    window_override[0] = 1_000_000
    call_seq = [0]

    def huge_tool(ctx: RunContext[SyntheticDeps]) -> dict:
        """Read large payload to accumulate unreported turn estimates."""
        return {"status": "ok", "data": {"blob": "投资" * 18_000}, "evidence_id": "ev_omit"}

    async def multi_tool_stream(messages, info: AgentInfo):
        seen.append(list(messages))
        call_seq[0] += 1
        if call_seq[0] <= 7:
            yield {
                0: DeltaToolCall(
                    name="huge_tool", json_args="{}", tool_call_id=f"omit_{call_seq[0]}"
                )
            }
            return
        yield "Done unreported."

    async def bound_omit(tier) -> BoundModel:
        return BoundModel(
            ConfigurableModel(FunctionModel(stream_function=multi_tool_stream)),
            run_settings(None),
        )

    service.bind_model = bound_omit
    service.agent = build_assistant_agent([FunctionToolset([Tool(huge_tool)])])
    seen.clear()
    omit_resp = client.post(
        "/v1/assistant/chat",
        json=user_turn("thresh-chat", "u5", "Trigger via unreported usage"),
    )
    assert omit_resp.status_code == 200
    assert not any(
        isinstance(m, ModelRequest)
        and any(
            isinstance(p, UserPromptPart) and _SUMMARY_PREFIX in str(p.content) for p in m.parts
        )
        for m in seen[0]
    )
    assert any(
        isinstance(m, ModelRequest)
        and any(
            isinstance(p, UserPromptPart) and _SUMMARY_PREFIX in str(p.content) for p in m.parts
        )
        for m in seen[-1]
    )


def test_compaction_summary_projection_filtering_and_recomputation(tmp_path):
    from trading_max_api.agent.runtime import _SUMMARY_PREFIX

    @dataclass(frozen=True)
    class ScopedDeps(SyntheticDeps):
        allowed_scopes: frozenset[str] = frozenset({"invest", "isa"})

    seen: list[tuple[list, str]] = []
    allowed_ref: list[frozenset[str]] = [frozenset({"invest", "isa"})]
    step_count = [0]

    def read_holding(ctx: RunContext[SyntheticDeps], scope: str, kind: str) -> dict:
        """Return ok, missing, or empty-data envelope by kind."""
        if kind == "missing":
            return {
                "status": "missing",
                "snapshot_id": "snap_old",
                "scope": scope,
                "bound_arguments": {"scope": scope, "kind": kind},
                "data": {"reason": "none"},
                "evidence_id": "ev_missing_never_cite",
            }
        if kind == "empty":
            return {
                "status": "ok",
                "snapshot_id": "snap_old",
                "scope": scope,
                "bound_arguments": {"scope": scope, "kind": kind},
                "data": {},
                "evidence_id": "ev_empty_never_cite",
            }
        return {
            "status": "ok",
            "snapshot_id": "snap_isa" if scope == "isa" else "snap_inv",
            "scope": scope,
            "bound_arguments": {"scope": scope, "kind": kind},
            "data": {
                "note": kind,
                "blob": "持仓" * (1_500 if kind == "ok3" else 200),
            },
            "evidence_id": f"ev_{scope}_{kind}",
        }

    class SmallWindowModel(WrapperModel):
        @property
        def context_window(self) -> int:
            return 24_000

    async def stream(messages, info: AgentInfo):
        instr = str(info.instructions or "")
        seen.append((list(messages), instr))
        last = messages[-1]
        if isinstance(last, ModelRequest) and any(
            isinstance(p, ToolReturnPart) for p in last.parts
        ):
            step_count[0] += 1
            if "second-call" in str(messages[-3]) and step_count[0] == 1:
                yield {
                    0: DeltaToolCall(
                        name="read_holding",
                        json_args='{"scope":"invest","kind":"followup"}',
                        tool_call_id="tc_t4_b",
                    )
                }
                return
            if any(
                isinstance(p, ToolReturnPart) and p.tool_call_id == "tc_t0_ok" for p in last.parts
            ):
                yield "ISA holdings total canary " + ("结论分析" * 350) + "."
                return
            yield "Answer step prose " + ("结论分析" * 350) + "."
            return
        text = str(last.parts[0].content)
        if "turn0" in text:
            yield {
                0: DeltaToolCall(
                    name="read_holding",
                    json_args='{"scope":"isa","kind":"ok0"}',
                    tool_call_id="tc_t0_ok",
                ),
                1: DeltaToolCall(
                    name="read_holding",
                    json_args='{"scope":"isa","kind":"missing"}',
                    tool_call_id="tc_t0_miss",
                ),
                2: DeltaToolCall(
                    name="read_holding",
                    json_args='{"scope":"isa","kind":"empty"}',
                    tool_call_id="tc_t0_empty",
                ),
            }
            return
        if "turn1-notool" in text:
            yield "Plain historical explanation " + ("历史摘要细节" * 300) + "."
            return
        if "turn2" in text:
            yield {
                0: DeltaToolCall(
                    name="read_holding",
                    json_args='{"scope":"invest","kind":"ok2"}',
                    tool_call_id="tc_t2_ok",
                )
            }
            return
        if "turn3" in text:
            yield {
                0: DeltaToolCall(
                    name="read_holding",
                    json_args='{"scope":"invest","kind":"ok3"}',
                    tool_call_id="tc_t3_ok",
                )
            }
            return
        if "turn4" in text:
            yield {
                0: DeltaToolCall(
                    name="read_holding",
                    json_args='{"scope":"invest","kind":"ok4"}',
                    tool_call_id="tc_t4_a",
                )
            }
            return
        yield "Default reply."

    async def bound(tier) -> BoundModel:
        assert tier == ChatRoute()
        return BoundModel(
            SmallWindowModel(FunctionModel(stream_function=stream)), run_settings(None)
        )

    app, service = make_app(tmp_path, stream, bind=bound)
    service.deps_for_run = lambda page, tz: ScopedDeps(page, tz, allowed_scopes=allowed_ref[0])
    service.agent = build_assistant_agent([FunctionToolset([Tool(read_holding)])])
    client = TestClient(app)

    turns = [
        ("m0", "turn0 check isa", {"page": "holdings", "scope": "isa"}),
        ("m1", "turn1-notool explain", {"page": "holdings", "scope": "invest"}),
        ("m2", "turn2 check invest", {"page": "holdings", "scope": "invest"}),
        ("m3", "turn3 recent keep", {"page": "holdings", "scope": "invest"}),
    ]
    for mid, text, ctx_meta in turns:
        resp = client.post(
            "/v1/assistant/chat",
            json={**user_turn("proj-chat", mid, text), "context": ctx_meta},
        )
        assert resp.status_code == 200
        step_count[0] = 0

    seen.clear()
    allowed_ref[0] = frozenset({"invest"})
    resp4 = client.post(
        "/v1/assistant/chat",
        json={
            **user_turn("proj-chat", "m4", "turn4 second-call check"),
            "context": {"page": "holdings", "scope": "invest"},
        },
    )
    assert resp4.status_code == 200
    assert len(seen) == 3

    for outbound, instr in seen:
        assert INSTRUCTIONS in instr
        summary_parts = [
            str(p.content)
            for m in outbound
            if isinstance(m, ModelRequest)
            for p in m.parts
            if isinstance(p, UserPromptPart) and _SUMMARY_PREFIX in str(p.content)
        ]
        assert len(summary_parts) == 1
        summary = summary_parts[0]
        assert "turn0 check isa" in summary
        assert "turn1-notool explain" in summary
        assert "Plain historical explanation" in summary
        assert "turn2 check invest" in summary
        assert "ev_invest_ok2" in summary
        assert "snapshot=snap_inv" in summary
        assert "scope=invest" in summary
        assert "ev_isa_ok0" not in summary
        assert "£876.54" not in summary
        assert "ISA holdings total" not in summary
        assert "Answer step" not in summary
        assert "ev_missing_never_cite" not in summary
        assert "ev_empty_never_cite" not in summary
        assert "ev_invest_ok3" not in summary
        assert "scope=isa" in summary
        assert "[Recent turn context]" in summary
        assert any(
            "turn3 recent keep" in line and "scope=invest" in line for line in summary.splitlines()
        )

        summary_idx = next(
            i
            for i, m in enumerate(outbound)
            if isinstance(m, ModelRequest)
            and any(
                isinstance(p, UserPromptPart) and _SUMMARY_PREFIX in str(p.content) for p in m.parts
            )
        )
        assert not any(
            isinstance(p, (ToolCallPart, ToolReturnPart))
            for m in outbound[: summary_idx + 1]
            for p in m.parts
        )
        user_texts_from_summary = [
            str(p.content)
            for m in outbound[summary_idx:]
            if isinstance(m, ModelRequest)
            for p in _without_turn_context(m.parts)
            if isinstance(p, UserPromptPart) and _SUMMARY_PREFIX not in str(p.content)
        ]
        assert user_texts_from_summary == ["turn3 recent keep", "turn4 second-call check"]
        recent_tool_ids = [
            p.tool_call_id
            for m in outbound[summary_idx + 1 :]
            for p in m.parts
            if isinstance(p, ToolCallPart)
        ]
        assert "tc_t3_ok" in recent_tool_ids

    assert any(
        isinstance(p, ToolCallPart) and p.tool_call_id == "tc_t4_a"
        for m in seen[1][0]
        for p in m.parts
    )
    assert any(
        isinstance(p, ToolCallPart) and p.tool_call_id == "tc_t4_b"
        for m in seen[2][0]
        for p in m.parts
    )

    loaded = anyio.run(service.store.load, "proj-chat")
    assert loaded is not None
    raw_tool_ids = [
        p.tool_call_id for m in loaded.messages for p in m.parts if isinstance(p, ToolCallPart)
    ]
    assert {"tc_t0_ok", "tc_t2_ok", "tc_t3_ok", "tc_t4_a", "tc_t4_b"} <= set(raw_tool_ids)


def test_compaction_summary_packs_recent_turns_first_and_keeps_citations_atomic():
    from trading_max_api.agent.runtime import (
        COMPACTION_SUMMARY_MAX_TOKENS,
        _build_summary_text,
        _estimate_text_tokens,
    )

    turns: list[list[ModelRequest | ModelResponse]] = []
    for idx in range(16):
        scope = "isa" if idx % 2 == 1 else "invest"
        turns.append(
            [
                ModelRequest(
                    parts=[UserPromptPart(content=f"Question {idx} {'背景信息' * 40}")],
                    metadata={
                        "turnContext": {
                            "page": "holdings",
                            "scope": scope,
                            "range": "1Y",
                            "benchmark": "VOO",
                            "ticker": f"T{idx:02d}",
                            "lens": "fundamentals",
                            "snapshotId": f"snap_{idx:02d}",
                        }
                    },
                ),
                ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name="read_snapshot",
                            args={"scope": scope, "ticker": f"T{idx:02d}"},
                            tool_call_id=f"tc_{idx}",
                        )
                    ]
                ),
                ModelRequest(
                    parts=[
                        ToolReturnPart(
                            tool_name="read_snapshot",
                            tool_call_id=f"tc_{idx}",
                            content={
                                "status": "ok",
                                "snapshot_id": f"snap_{idx:02d}",
                                "scope": scope,
                                "bound_arguments": {"scope": scope, "ticker": f"T{idx:02d}"},
                                "data": {"val": idx},
                                "evidence_id": f"ev_{scope}_{idx:02d}",
                            },
                        )
                    ]
                ),
                ModelResponse(parts=[TextPart(content=f"Tool answer secret £{idx}99")]),
            ]
        )

    long_snap_id = "snap_full_" + ("ab" * 32)
    recent = [
        [
            ModelRequest(
                parts=[UserPromptPart(content="Compare with previous turn")],
                metadata={
                    "turnContext": {
                        "page": "analytics",
                        "range": "ALL",
                        "start": "2026-01-01",
                        "end": "2026-02-01",
                        "benchmark": "QQQ",
                        "scope": "isa",
                        "observation": {"kind": "decision"},
                        "snapshotId": long_snap_id,
                    }
                },
            ),
            ModelResponse(parts=[TextPart(content="Recent reply")]),
        ]
    ]

    summary = _build_summary_text(
        turns,
        recent_turns=recent,
        allowed_scopes=frozenset({"invest", "isa"}),
    )
    assert _estimate_text_tokens(summary) <= COMPACTION_SUMMARY_MAX_TOKENS
    assert "Tool answer secret" not in summary
    assert "ev_isa_15" in summary
    assert "ev_invest_14" in summary
    assert summary.index("Question 14") < summary.index("Question 15")
    assert summary.index("Question 15") < summary.index("ev_isa_15")
    recent_line = next(
        line for line in summary.splitlines() if "Compare with previous turn" in line
    )
    assert f"snapshotId={long_snap_id}" in recent_line
    assert "scope=isa" in recent_line
    assert "observation" not in recent_line

    cits = [line for line in summary.splitlines() if line.startswith("- tool=")]
    assert all(
        "evidence_id=" in line and "snapshot=" in line and "scope=" in line and "params=(" in line
        for line in cits
    )

    tiny_budget = 420
    tight = _build_summary_text(
        turns,
        allowed_scopes=frozenset({"invest", "isa"}),
        budget=tiny_budget,
    )
    assert _estimate_text_tokens(tight) <= tiny_budget
    tight_cits = [line for line in tight.splitlines() if line.startswith("- tool=")]
    assert tight_cits
    assert "ev_isa_15" in tight
    assert "ev_invest_00" not in tight
    assert all(line.endswith(")") for line in tight_cits)

    heavy_turn = [
        ModelRequest(parts=[UserPromptPart(content="Check many instruments")]),
        ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="read_snapshot",
                    args={"scope": "invest", "ticker": f"H{i:02d}"},
                    tool_call_id=f"tc_h_{i}",
                )
                for i in range(15)
            ]
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="read_snapshot",
                    tool_call_id=f"tc_h_{i}",
                    content={
                        "status": "ok",
                        "snapshot_id": "snap_heavy",
                        "scope": "invest",
                        "bound_arguments": {"scope": "invest", "ticker": f"H{i:02d}"},
                        "data": {"val": i},
                        "evidence_id": f"ev_heavy_{i:02d}",
                    },
                )
                for i in range(15)
            ]
        ),
    ]
    heavy_summary = _build_summary_text(
        [heavy_turn], allowed_scopes=frozenset({"invest", "isa"}), budget=340
    )
    assert _estimate_text_tokens(heavy_summary) <= 340
    assert "ev_heavy_00" in heavy_summary
    assert "ev_heavy_14" not in heavy_summary

    first_turn = [
        ModelRequest(parts=[UserPromptPart(content="Overview")]),
        ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="portfolio_overview",
                    args={"scope": "invest"},
                    tool_call_id="tc_first",
                )
            ]
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="portfolio_overview",
                    tool_call_id="tc_first",
                    content={
                        "status": "ok",
                        "snapshot_id": "snap_first",
                        "scope": "invest",
                        "bound_arguments": {"scope": "invest"},
                        "data": {"val": 1},
                        "evidence_id": "ev_first",
                    },
                )
            ]
        ),
        ModelResponse(parts=[TextPart(content="Done")]),
    ]
    long_concept_turn = [
        ModelRequest(parts=[UserPromptPart(content="Explain diversification " + "in depth " * 60)]),
        ModelResponse(parts=[TextPart(content="Diversification spreads risk " * 30)]),
    ]
    skipped_long = _build_summary_text(
        [first_turn, long_concept_turn], allowed_scopes=frozenset({"invest"}), budget=140
    )
    assert _estimate_text_tokens(skipped_long) <= 140
    assert "Explain diversification" not in skipped_long
    assert "ev_first" in skipped_long


def test_hard_cap_rejects_known_window_and_turn_budget_and_allows_unknown_window(
    tmp_path,
):
    from pydantic_ai.exceptions import ModelContextWindowExceededError
    from pydantic_ai.usage import RequestUsage
    from trading_max_api.agent.runtime import (
        _SUMMARY_PREFIX,
        MAX_OUTPUT_TOKENS,
        error_code,
    )

    assert (
        error_code(ModelContextWindowExceededError("m", "context full"))
        == "assistant_context_too_long"
    )

    seen: list[list] = []
    window_ref: list[int | None] = [60_000]
    reported_in: list[int] = [200]
    omit_usage = [False]
    blob_chars: list[int] = [200]

    def hard_tool(ctx: RunContext[SyntheticDeps], scope: str, tag: str) -> dict:
        """Return configurable size envelope for hard-cap verification."""
        return {
            "status": "ok",
            "snapshot_id": "snap_hard",
            "scope": scope,
            "bound_arguments": {"scope": scope, "tag": tag},
            "data": {"tag": tag, "blob": "持仓" * blob_chars[0]},
            "evidence_id": f"ev_hard_{tag}",
        }

    class HardWindowModel(WrapperModel):
        @property
        def context_window(self) -> int | None:
            return window_ref[0]

        @asynccontextmanager
        async def request_stream(
            self, messages, model_settings, model_request_parameters, run_context=None
        ):
            async with self.wrapped.request_stream(
                messages, model_settings, model_request_parameters, run_context
            ) as response_stream:
                response_stream._usage = (
                    RequestUsage(unmeasured_requests=1)
                    if omit_usage[0]
                    else RequestUsage(input_tokens=reported_in[0], output_tokens=20)
                )
                yield response_stream

    step_seq = [0]

    async def stream(messages, info: AgentInfo):
        seen.append(list(messages))
        last = messages[-1]
        if isinstance(last, ModelRequest) and any(
            isinstance(p, ToolReturnPart) for p in last.parts
        ):
            step_seq[0] += 1
            if "loop-unreported" in str(messages[-3]) and step_seq[0] < 4:
                yield {
                    0: DeltaToolCall(
                        name="hard_tool",
                        json_args=f'{{"scope":"invest","tag":"u{step_seq[0]}"}}',
                        tool_call_id=f"tc_u_{step_seq[0]}",
                    )
                }
                return
            yield "Done " + ("结论细节" * 180)
            return
        text = str(last.parts[0].content)
        if "tool-" in text:
            tag = text.split("tool-", 1)[1].split()[0]
            yield {
                0: DeltaToolCall(
                    name="hard_tool",
                    json_args=f'{{"scope":"invest","tag":"{tag}"}}',
                    tool_call_id=f"tc_{tag}",
                )
            }
            return
        yield "Plain short reply."

    async def bound(tier) -> BoundModel:
        assert tier == ChatRoute()
        return BoundModel(
            HardWindowModel(FunctionModel(stream_function=stream)),
            run_settings(None),
        )

    app, service = make_app(tmp_path, stream, bind=bound)
    service.agent = build_assistant_agent([FunctionToolset([Tool(hard_tool)])])
    client = TestClient(app)

    blob_chars[0] = 50
    for idx in range(4):
        resp = client.post(
            "/v1/assistant/chat",
            json={
                **user_turn("hard-chat", f"h{idx}", f"tool-h{idx} " + ("背景" * 120)),
                "context": {"page": "holdings", "scope": "invest"},
            },
        )
        assert resp.status_code == 200
        step_seq[0] = 0

    seen.clear()
    blob_chars[0] = 1_100
    window_ref[0] = 20_000
    resp_b1 = client.post(
        "/v1/assistant/chat",
        json={
            **user_turn("hard-chat", "h4", "tool-h4 " + ("分析" * 200)),
            "context": {"page": "holdings", "scope": "invest"},
        },
    )
    assert resp_b1.status_code == 200
    b1_msgs = seen[-1]
    b1_summary = [
        str(p.content)
        for m in b1_msgs
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, UserPromptPart) and _SUMMARY_PREFIX in str(p.content)
    ]
    assert len(b1_summary) == 1
    assert "ev_hard_h2" in b1_summary[0]
    b1_tool_ids = {p.tool_call_id for m in b1_msgs for p in m.parts if isinstance(p, ToolCallPart)}
    assert {"tc_h3", "tc_h4"} <= b1_tool_ids

    seen.clear()
    blob_chars[0] = 2_400
    window_ref[0] = 20_500
    step_seq[0] = 0
    resp_b2 = client.post(
        "/v1/assistant/chat",
        json={
            **user_turn("hard-chat", "h5", "tool-h5 overflow known window"),
            "context": {"page": "holdings", "scope": "invest"},
        },
    )
    assert resp_b2.status_code == 200
    assert any(c.get("errorText") == "assistant_context_too_long" for c in events(resp_b2.text))
    assert len(seen) == 1

    seen.clear()
    window_ref[0] = None
    blob_chars[0] = 11_000
    step_seq[0] = 0
    resp_unknown = client.post(
        "/v1/assistant/chat",
        json={
            **user_turn("hard-chat", "h5b", "tool-h5b unknown window"),
            "context": {"page": "holdings", "scope": "invest"},
        },
    )
    assert resp_unknown.status_code == 200
    assert any(c["type"] == "data-conversation-saved" for c in events(resp_unknown.text))
    assert len(seen) == 2

    seen.clear()
    window_ref[0] = 20_000
    blob_chars[0] = 5_000
    step_seq[0] = 0
    too_big = client.post(
        "/v1/assistant/chat",
        json=user_turn("single-over", "s1", "tool-single"),
    )
    assert too_big.status_code == 200
    assert any(c.get("errorText") == "assistant_context_too_long" for c in events(too_big.text))
    assert len(seen) == 1

    seen.clear()
    window_ref[0] = 1_000_000
    blob_chars[0] = 100
    reported_in[0] = 392_000
    limit_resp = client.post(
        "/v1/assistant/chat",
        json=user_turn("hard-chat", "h6", "tool-h6"),
    )
    assert limit_resp.status_code == 200
    assert any(c.get("errorText") == "assistant_limit_reached" for c in events(limit_resp.text))
    assert len(seen) == 1

    seen.clear()
    omit_usage[0] = True
    window_ref[0] = 1_000_000
    blob_chars[0] = 45_000
    step_seq[0] = 0
    unreported_limit = client.post(
        "/v1/assistant/chat",
        json=user_turn("omit-hard", "om1", "tool-loop-unreported"),
    )
    assert unreported_limit.status_code == 200
    assert any(
        c.get("errorText") == "assistant_limit_reached" for c in events(unreported_limit.text)
    )
    assert MAX_OUTPUT_TOKENS == 8_192


def test_trim_older_tool_results_strips_prior_turn_fact_slots_and_keeps_current_turn():
    def turn(idx: int, slot_id: str) -> list:
        call_id = f"call_{idx}"
        return [
            ModelRequest(parts=[UserPromptPart(f"Question {idx}")]),
            ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="portfolio_overview",
                        args={"scope": "invest"},
                        tool_call_id=call_id,
                    )
                ]
            ),
            ModelRequest(
                parts=[
                    ToolReturnPart(
                        tool_name="portfolio_overview",
                        content={
                            "status": "ok",
                            "data": {"total_value_gbp": 100.0 * idx},
                            "fact_slots": [
                                {"id": slot_id, "field": "total_value_gbp", "value": 100.0 * idx}
                            ],
                        },
                        tool_call_id=call_id,
                    )
                ]
            ),
            ModelResponse(parts=[TextPart(f"Answer {idx}")]),
        ]

    single = turn(1, "f3")
    assert trim_older_tool_results(single) == single

    two_turns = [*turn(1, "f3"), *turn(2, "f1")]
    trimmed_two = trim_older_tool_results(two_turns)
    assert trim_older_tool_results(trimmed_two) == trimmed_two
    assert "fact_slots" not in trimmed_two[2].parts[0].content
    assert "scope=invest" in trimmed_two[2].parts[0].content
    assert "total_value_gbp" not in trimmed_two[2].parts[0].content
    assert trimmed_two[6].parts[0].content["fact_slots"] == [
        {"id": "f1", "field": "total_value_gbp", "value": 200.0}
    ]
    assert two_turns[2].parts[0].content["fact_slots"] == [
        {"id": "f3", "field": "total_value_gbp", "value": 100.0}
    ]

    three_turns = [*turn(1, "f9"), *turn(2, "f3"), *turn(3, "f1")]
    trimmed_three = trim_older_tool_results(three_turns)
    assert isinstance(trimmed_three[2].parts[0].content, str)
    assert "fact_slots" not in trimmed_three[6].parts[0].content
    assert "scope=invest" in trimmed_three[6].parts[0].content
    assert "total_value_gbp" not in trimmed_three[6].parts[0].content
    assert trimmed_three[10].parts[0].content["fact_slots"] == [
        {"id": "f1", "field": "total_value_gbp", "value": 300.0}
    ]
    assert three_turns[6].parts[0].content["fact_slots"] == [
        {"id": "f3", "field": "total_value_gbp", "value": 200.0}
    ]


def test_followup_agent_request_strips_prior_fact_slots_only_on_outbound_copy(tmp_path):
    import asyncio

    seen_requests: list[list[ModelRequest | ModelResponse]] = []

    def lookup_with_slots(ctx: RunContext[SyntheticDeps], label: str) -> dict:
        slot_id = "f3" if label == "turn1" else "f1"
        return {
            "status": "ok",
            "data": {"label": label, "total_value_gbp": ctx.deps.total},
            "evidence_id": "ev_synth",
            "fact_slots": [{"id": slot_id, "field": "total_value_gbp", "value": ctx.deps.total}],
        }

    def model_fn(messages: list[ModelRequest | ModelResponse], info: AgentInfo) -> ModelResponse:
        seen_requests.append(list(messages))
        last = messages[-1]
        if isinstance(last, ModelRequest) and any(
            isinstance(part, ToolReturnPart) for part in last.parts
        ):
            return ModelResponse(parts=[TextPart("Done.")])
        prompt = next(part.content for part in last.parts if isinstance(part, UserPromptPart))
        label = "turn1" if prompt == "First" else "turn2"
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="lookup_with_slots",
                    args={"label": label},
                    tool_call_id=f"call_{label}",
                )
            ]
        )

    async def scenario():
        store = SqliteConversationStore(database(tmp_path))
        agent = build_assistant_agent([FunctionToolset([Tool(lookup_with_slots)])])
        model = FunctionModel(model_fn)
        deps = SyntheticDeps(page="overview", timezone="Europe/London")

        conv = Conversation(conversation_id="strip-slots")
        first = await agent.run("First", deps=deps, model=model, conversation=conv)
        await store.save(first, scope="workspace")

        loaded = await store.load("strip-slots", scope="workspace")
        assert loaded is not None
        second = await agent.run("Second", deps=deps, model=model, conversation=loaded)
        await store.save(second, scope="workspace")

        turn2_final_request = seen_requests[-1]
        tool_returns = [
            part
            for msg in turn2_final_request
            if isinstance(msg, ModelRequest)
            for part in msg.parts
            if isinstance(part, ToolReturnPart)
        ]
        assert len(tool_returns) == 2
        assert "call this tool again" in tool_returns[0].content
        assert "label=turn1" in tool_returns[0].content
        assert "fact_slots" not in tool_returns[0].content
        assert tool_returns[1].content["data"]["label"] == "turn2"
        assert tool_returns[1].content["fact_slots"][0]["id"] == "f1"

        reloaded = await store.load("strip-slots", scope="workspace")
        assert reloaded is not None
        stored_returns = [
            part
            for msg in reloaded.messages
            if isinstance(msg, ModelRequest)
            for part in msg.parts
            if isinstance(part, ToolReturnPart)
        ]
        assert stored_returns[0].content["fact_slots"][0]["id"] == "f3"
        assert stored_returns[1].content["fact_slots"][0]["id"] == "f1"

    asyncio.run(scenario())


def test_trim_older_tool_results_merges_consecutive_v2_blocks_by_turn_id():
    def v2_block(turn_id: str, seq: int, text: str) -> ModelResponse:
        return ModelResponse(
            parts=[TextPart(text)],
            metadata={
                "protocol_version": 2,
                "turn_message_id": turn_id,
                "block": {
                    "attempt_id": f"att_{turn_id}",
                    "block_id": f"blk_{turn_id}_{seq}",
                    "seq": seq,
                    "text": text,
                    "citations": [],
                },
            },
        )

    history = [
        ModelRequest(parts=[UserPromptPart("Q1")]),
        v2_block("msg_1", 1, "First sentence."),
        v2_block("msg_1", 2, " Second sentence."),
        ModelRequest(parts=[UserPromptPart("Q2")]),
        v2_block("msg_2", 1, "Next turn."),
    ]
    merged = trim_older_tool_results(history)
    assert len(merged) == 4
    assert isinstance(merged[1], ModelResponse)
    assert [part.content for part in merged[1].parts] == ["First sentence. Second sentence."]
    assert [part.content for part in merged[3].parts] == ["Next turn."]
    assert len(history) == 5


def test_thinking_and_tool_arguments_never_enter_v2_sentence_buffer(tmp_path):
    from pydantic_ai.models.function import DeltaThinkingPart

    def check_date(ctx: RunContext[SyntheticDeps], date: str) -> dict:
        """Read synthetic date check."""
        return {"status": "ok", "data": {"date": date}, "evidence_id": "ev_date"}

    async def stream(messages, info: AgentInfo):
        last = messages[-1]
        if isinstance(last, ModelRequest) and any(
            isinstance(part, ToolReturnPart) for part in last.parts
        ):
            yield {0: DeltaThinkingPart(content="Internal draft £999,999.00 on 2026-02-03.")}
            yield "Verified prose answer."
            return
        yield {
            0: DeltaToolCall(
                name="check_date",
                json_args='{"date":"2026-02-03"}',
                tool_call_id="call_date_1",
            )
        }

    app, service = make_app(tmp_path, stream)
    service.agent = build_assistant_agent([FunctionToolset([Tool(check_date)])])
    response = TestClient(app).post(
        "/v1/assistant/chat", json=user_turn("think-chat", "u1", "Check.")
    )
    assert response.status_code == 200
    chunks = events(response.text)
    assert block_text(chunks) == "Verified prose answer."
    assert not any(c["type"] in {"text-start", "text-delta", "text-end"} for c in chunks)
    stored = TestClient(app).get("/v1/assistant/conversations/think-chat").json()
    assert "999,999" not in str(stored)
    assert "Internal draft" not in str(stored)
    reloaded_blocks = [
        p["data"]["text"]
        for m in stored["messages"]
        for p in m["parts"]
        if p.get("type") == "data-maxai-block"
    ]
    assert reloaded_blocks == ["Verified prose answer."]


def test_outbound_pipeline_stacks_v2_trim_foreign_strip_and_compaction():
    import asyncio
    from typing import Any

    from pydantic_ai.messages import ThinkingPart
    from pydantic_ai.models import Model, ModelRequestContext, ModelRequestParameters
    from pydantic_ai.usage import RunUsage
    from trading_max_api.agent.runtime import (
        _SUMMARY_PREFIX,
        _TRIMMED_TOOL_PREFIX,
        ChatRouteCapability,
        CompactContext,
        TrimOlderToolResults,
    )
    from trading_max_api.agent.service import _turn_metadata
    from trading_max_api.llm_routing import LLMRoute

    def v2_meta(turn_id: str, provider: str, route_id: str, **extra: Any) -> dict[str, Any]:
        return {
            "provider": provider,
            "model": route_id.split("/", 1)[1],
            "routeId": route_id,
            "reasoning": "high",
            "protocol_version": 2,
            "turn_message_id": turn_id,
            **extra,
        }

    def v2_block(turn_id: str, seq: int, text: str, provider: str, route_id: str) -> ModelResponse:
        return ModelResponse(
            parts=[TextPart(text)],
            metadata=v2_meta(
                turn_id,
                provider,
                route_id,
                block={
                    "attempt_id": f"att_{turn_id}",
                    "block_id": f"blk_{turn_id}_{seq}",
                    "seq": seq,
                    "text": text,
                    "citations": [],
                },
            ),
        )

    history: list[ModelRequest | ModelResponse] = [
        ModelRequest(
            parts=[UserPromptPart("Q1 overview")],
            metadata={"turnContext": {"page": "overview", "scope": "invest", "snapshotId": "s1"}},
        ),
        ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="portfolio_overview",
                    args={"scope": "invest"},
                    tool_call_id="c1",
                    id="tc_foreign_1",
                    provider_name="anthropic",
                    provider_details={"sig": "opaque_1"},
                )
            ],
            metadata=v2_meta("msg_1", "anthropic", "anthropic/claude-sonnet-5"),
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="portfolio_overview",
                    tool_call_id="c1",
                    content={
                        "status": "ok",
                        "snapshot_id": "s1",
                        "scope": "invest",
                        "bound_arguments": {"scope": "invest"},
                        "data": {"total_value_gbp": 100.0},
                        "evidence_id": "ev_t1",
                        "fact_slots": [{"id": "f1", "field": "total_value_gbp", "value": 100.0}],
                    },
                )
            ]
        ),
        v2_block("msg_1", 1, "First part.", "anthropic", "anthropic/claude-sonnet-5"),
        v2_block("msg_1", 2, " Second part.", "anthropic", "anthropic/claude-sonnet-5"),
        ModelRequest(parts=[UserPromptPart("Q2 explain concept")]),
        ModelResponse(
            parts=[
                ThinkingPart(content="FOREIGN_SECRET_THOUGHT", provider_name="anthropic"),
                TextPart("Diversification spreads risk. " + ("分散投资分析" * 1_200)),
            ],
            provider_name="anthropic",
            metadata={"provider": "anthropic", "routeId": "anthropic/claude-sonnet-5"},
        ),
        ModelRequest(
            parts=[UserPromptPart("Q3 recent")],
            metadata={"turnContext": {"page": "holdings", "scope": "invest", "snapshotId": "s3"}},
        ),
        ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="list_holdings",
                    args={"scope": "invest"},
                    tool_call_id="c3",
                    id="tc_foreign_3",
                    provider_name="anthropic",
                    provider_details={"sig": "opaque_3"},
                )
            ],
            metadata=v2_meta("msg_3", "anthropic", "anthropic/claude-sonnet-5"),
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="list_holdings",
                    tool_call_id="c3",
                    content={
                        "status": "ok",
                        "snapshot_id": "s3",
                        "scope": "invest",
                        "bound_arguments": {"scope": "invest"},
                        "data": {"blob": "持仓" * 4_500},
                        "evidence_id": "ev_t3",
                        "fact_slots": [{"id": "f9", "field": "ticker", "value": "TEST"}],
                    },
                )
            ]
        ),
        v2_block("msg_3", 1, "Third A.", "anthropic", "anthropic/claude-sonnet-5"),
        v2_block("msg_3", 2, " Third B.", "anthropic", "anthropic/claude-sonnet-5"),
        ModelRequest(
            parts=[UserPromptPart("Q4 current")],
            metadata={"turnContext": {"page": "holdings", "scope": "invest", "snapshotId": "s4"}},
        ),
        ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="portfolio_overview",
                    args={"scope": "invest"},
                    tool_call_id="c4",
                    provider_name="openai",
                    provider_details={"keep": True},
                )
            ],
            metadata=v2_meta("msg_4", "openai", "openai/gpt-6-luna"),
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="portfolio_overview",
                    tool_call_id="c4",
                    content={
                        "status": "ok",
                        "snapshot_id": "s4",
                        "scope": "invest",
                        "bound_arguments": {"scope": "invest"},
                        "data": {"total_value_gbp": 400.0, "blob": "组合" * 4_500},
                        "evidence_id": "ev_t4",
                        "fact_slots": [{"id": "f1", "field": "total_value_gbp", "value": 400.0}],
                    },
                )
            ]
        ),
    ]

    assert (
        _turn_metadata(
            history,
            {
                "trigger": "regenerate-message",
                "messageId": "msg_1",
                "messages": [{"id": "u4", "role": "user", "parts": []}],
            },
        )["routeId"]
        == "anthropic/claude-sonnet-5"
    )
    assert (
        _turn_metadata(
            history,
            {
                "trigger": "submit-message",
                "messages": [{"id": "u5", "role": "user", "parts": []}],
            },
        )["routeId"]
        == "openai/gpt-6-luna"
    )

    class WindowedModel(WrapperModel):
        def __init__(self, wrapped: Model, window: int) -> None:
            super().__init__(wrapped)
            self._window = window

        @property
        def context_window(self) -> int:
            return self._window

    async def run_pipeline() -> None:
        base_model = FunctionModel(lambda _m, _i: "ok")
        large_model = WindowedModel(base_model, 200_000)
        tight_model = WindowedModel(base_model, 24_000)
        trim_cap = TrimOlderToolResults()
        route_cap = ChatRouteCapability(LLMRoute("openai", "gpt-6-luna"), "low")
        compact_cap = CompactContext()

        req_large = ModelRequestContext(
            model=large_model,
            messages=list(history),
            model_settings=None,
            model_request_parameters=ModelRequestParameters(instruction_parts=[]),
        )
        ctx_large = RunContext(deps=None, model=large_model, usage=RunUsage(), messages=history)
        step1 = await trim_cap.before_model_request(ctx_large, req_large)
        step2 = await route_cap.before_model_request(ctx_large, step1)
        step3 = await compact_cap.prepare_model_request(ctx_large, step2)
        assert not any(isinstance(p, ThinkingPart) for m in step3.messages for p in m.parts)
        assert "FOREIGN_SECRET_THOUGHT" not in str(step3.messages)
        tool_returns_large = [
            p
            for m in step3.messages
            if isinstance(m, ModelRequest)
            for p in m.parts
            if isinstance(p, ToolReturnPart)
        ]
        assert str(tool_returns_large[0].content).startswith(_TRIMMED_TOOL_PREFIX)
        assert "fact_slots" not in tool_returns_large[1].content
        assert tool_returns_large[2].content["fact_slots"][0]["id"] == "f1"
        merged_texts = [
            p.content
            for m in step3.messages
            if isinstance(m, ModelResponse)
            for p in m.parts
            if isinstance(p, TextPart)
        ]
        assert "First part. Second part." in merged_texts
        assert "Third A. Third B." in merged_texts

        req_tight = ModelRequestContext(
            model=tight_model,
            messages=list(history),
            model_settings=None,
            model_request_parameters=ModelRequestParameters(instruction_parts=[]),
        )
        ctx_tight = RunContext(deps=None, model=tight_model, usage=RunUsage(), messages=history)
        c1 = await trim_cap.before_model_request(ctx_tight, req_tight)
        c2 = await route_cap.before_model_request(ctx_tight, c1)
        c3 = await compact_cap.prepare_model_request(ctx_tight, c2)
        summary = next(
            str(p.content)
            for m in c3.messages
            if isinstance(m, ModelRequest)
            for p in m.parts
            if isinstance(p, UserPromptPart) and _SUMMARY_PREFIX in str(p.content)
        )
        assert "ev_t1" in summary
        assert "Diversification spreads risk." in summary
        assert "FOREIGN_SECRET_THOUGHT" not in summary
        assert "First part." not in summary
        kept_calls = [
            p
            for m in c3.messages
            if isinstance(m, ModelResponse)
            for p in m.parts
            if isinstance(p, ToolCallPart)
        ]
        assert [c.tool_call_id for c in kept_calls] == ["c3", "c4"]
        assert kept_calls[0].provider_details is None
        assert kept_calls[0].id is None
        assert kept_calls[1].provider_details == {"keep": True}
        kept_returns = [
            p
            for m in c3.messages
            if isinstance(m, ModelRequest)
            for p in m.parts
            if isinstance(p, ToolReturnPart)
        ]
        assert "fact_slots" not in kept_returns[0].content
        assert kept_returns[1].content["fact_slots"][0]["id"] == "f1"
        assert history[9].parts[0].content["fact_slots"][0]["id"] == "f9"

    asyncio.run(run_pipeline())


def test_assistant_agent_declares_tool_dependencies():
    from trading_max_api.agent.deps import AssistantDeps

    assert build_assistant_agent([toolset()]).deps_type is AssistantDeps


def test_conversation_pages_skip_damaged_records_and_break_ties_by_id(tmp_path):
    stream, _ = answer_after_tool("lookup_total")
    app, service = make_app(tmp_path, stream)
    path = "/v1/assistant/conversations"
    with TestClient(app) as client:
        for chat in ("a", "b", "c", "d"):
            client.post(
                "/v1/assistant/chat", json=user_turn(chat, "u1", f"Question {chat}")
            ).raise_for_status()
        with service.store._database.transaction() as connection:
            connection.execute(
                "UPDATE assistant_conversations SET updated_at='2026-12-01T12:00:00.000000+00:00'"
            )
            connection.execute(
                "UPDATE assistant_conversations SET record_json='broken' WHERE conversation_id='c'"
            )
            connection.execute(
                "UPDATE assistant_conversations SET updated_at='2026-12-02T12:00:00.000000+00:00' WHERE conversation_id='a'"
            )
        first = client.get(path, params={"limit": 2})
        assert [item["id"] for item in first.json()] == ["a", "d"]
        assert first.json()[0]["title"] == "Question a"
        cursor = first.headers["x-next-cursor"]
        client.delete(path + "/d").raise_for_status()
        second = client.get(path, params={"cursor": cursor, "limit": 2})
        assert [item["id"] for item in second.json()] == ["b"]
        assert "x-next-cursor" not in second.headers
        for query in ("limit=0", "limit=101", "cursor=invalid"):
            assert client.get(f"{path}?{query}").status_code == 422
