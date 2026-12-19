"""Baseline compatibility tests frozen on Pydantic AI 2.68.0 for SDK upgrade verification."""

from __future__ import annotations

import asyncio
import json
import socket
import warnings
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any, Literal

import anyio
import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import TypeAdapter
from pydantic_ai import Agent, CancellationToken, FunctionToolset, RunContext, Tool, ToolOutput
from pydantic_ai.capabilities import RetryOnModelErrors
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelRequest, ToolReturnPart, UserPromptPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.providers.openai_codex import OpenAICodexCredentials, OpenAICodexProvider
from trading_max.infrastructure import SqliteDatabase
from trading_max.llm import REMOTE_BASE_URLS, ModelConnection, ProviderError, build_model
from trading_max.llm import model as llm_model_module
from trading_max.llm.completion import request_completion
from trading_max_api.agent import service as service_module
from trading_max_api.agent.runtime import INSTRUCTIONS, build_assistant_agent, run_settings
from trading_max_api.agent.service import AssistantService, BoundModel
from trading_max_api.agent.store import SqliteConversationStore
from trading_max_api.llm_routing import DEFAULT_ROUTE, PROVIDER_REGISTRY
from trading_max_api.routes.assistant import router

from tools import assistant_eval_suite_a as suite_a

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "pydantic_ai_2_68_0"
MIGRATIONS = Path(__file__).resolve().parents[3] / "hub" / "backend" / "migrations"
FIXED_NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)
_SESSION_HEADERS = ("session-id", "thread-id", "x-client-request-id")
_PRIVACY_FIELDS = {
    "cache_control",
    "cachedContent",
    "conversation",
    "previous_response_id",
    "prompt_cache_breakpoint",
    "prompt_cache_key",
    "prompt_cache_retention",
}

_HISTORY_FIXTURE = json.loads((FIXTURES_DIR / "persisted_history.json").read_text(encoding="utf-8"))
_REQUESTS_FIXTURE = json.loads(
    (FIXTURES_DIR / "provider_requests.json").read_text(encoding="utf-8")
)
_SSE_FIXTURE = json.loads((FIXTURES_DIR / "sse_streams.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _block_network(monkeypatch):
    def blocked(*_args, **_kwargs):
        raise AssertionError("Upgrade baseline tests must never access the network")

    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)


@dataclass(frozen=True)
class SyntheticDeps:
    page: str | None
    timezone: str | None
    total: float = 1234.5
    snapshot_id: str = "pub-1"


def lookup_total(ctx: RunContext[SyntheticDeps], scope: str = "broker_total") -> dict:
    """Read synthetic portfolio total for a scope."""
    return {
        "status": "ok",
        "scope": scope,
        "data": {"total_value_gbp": ctx.deps.total},
        "evidence_id": "ev_test",
    }


def lookup_note(ctx: RunContext[SyntheticDeps], text: str) -> dict:
    """Read synthetic note with a required string parameter."""
    return {"status": "ok", "data": {"note": text}, "evidence_id": "ev_note"}


def save_note(ctx: RunContext[SyntheticDeps], text: str) -> str:
    """Synthetic write requiring human approval."""
    return f"saved:{text}"


def _toolset() -> FunctionToolset:
    return FunctionToolset(
        [
            Tool(lookup_total),
            Tool(lookup_note),
            Tool(save_note, requires_approval=True),
        ]
    )


def _make_app(db_path: Path, bind) -> tuple[FastAPI, AssistantService]:
    service = AssistantService(
        agent=build_assistant_agent([_toolset()]),
        store=SqliteConversationStore(SqliteDatabase(db_path, migrations_dir=MIGRATIONS)),
        bind_model=bind,
        deps_for_run=lambda page, tz: SyntheticDeps(page, tz),
        clock=lambda: FIXED_NOW,
    )
    app = FastAPI()
    app.state.settings = type("S", (), {"api_token": None})()
    app.state.assistant = service
    app.include_router(router)
    return app, service


def _seed_sqlite(db_path: Path, snapshot: dict[str, list[dict[str, Any]]]) -> SqliteDatabase:
    db = SqliteDatabase(db_path, migrations_dir=MIGRATIONS)
    with db.transaction(immediate=True) as conn:
        for row in snapshot["entries"]:
            conn.execute(
                "INSERT INTO assistant_conversation_entries "
                "(entry_id, parent_id, entry_json, created_at) VALUES (?, ?, ?, ?)",
                (row["entry_id"], row["parent_id"], row["entry_json"], row["created_at"]),
            )
        for row in snapshot["conversations"]:
            conn.execute(
                "INSERT INTO assistant_conversations "
                "(conversation_id, scope, head_id, branches_json, revision, title, "
                "updated_at, record_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["conversation_id"],
                    row["scope"],
                    row["head_id"],
                    row["branches_json"],
                    row["revision"],
                    row["title"],
                    row["updated_at"],
                    row["record_json"],
                ),
            )
    return db


def _dump_sqlite(db_path: Path) -> dict[str, list[dict[str, Any]]]:
    db = SqliteDatabase(db_path, migrations_dir=MIGRATIONS)
    with db.read() as conn:
        conversations = [
            dict(row)
            for row in conn.execute(
                "SELECT conversation_id, scope, head_id, branches_json, revision, title, "
                "updated_at, record_json FROM assistant_conversations ORDER BY conversation_id"
            ).fetchall()
        ]
        entries = [
            dict(row)
            for row in conn.execute(
                "SELECT entry_id, parent_id, entry_json, created_at "
                "FROM assistant_conversation_entries ORDER BY rowid"
            ).fetchall()
        ]
    return {"conversations": conversations, "entries": entries}


def _normalize_persisted_sqlite(snapshot: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Normalize runtime instruction records and dynamic IDs for comparison to 2.68."""
    id_map: dict[str, str] = {}

    def norm_id(prefix: str, value: str | None) -> str | None:
        if value is None:
            return None
        if value not in id_map:
            id_map[value] = f"<{prefix}_{len(id_map) + 1}>"
        return id_map[value]

    norm_entries: list[dict[str, Any]] = []
    for row in snapshot["entries"]:
        entry = json.loads(row["entry_json"])
        entry["id"] = norm_id("entry", entry["id"])
        entry["parent_id"] = norm_id("entry", entry["parent_id"])
        message = entry["message"]
        if message.get("instructions") is not None:
            message["instructions"] = "<instructions>"
        if message.get("run_id") is not None:
            message["run_id"] = norm_id("run", message["run_id"])
        if message.get("timestamp") is not None:
            message["timestamp"] = "<timestamp>"
        message["parts"] = [
            part
            for part in message.get("parts", [])
            if part.get("part_kind") != "instruction-baseline"
        ]
        for part in message["parts"]:
            if isinstance(part, dict) and isinstance(part.get("timestamp"), str):
                part["timestamp"] = "<timestamp>"
        norm_entries.append(
            {
                "entry_id": norm_id("entry", row["entry_id"]),
                "parent_id": norm_id("entry", row["parent_id"]),
                "created_at": "<timestamp>",
                "entry": entry,
            }
        )

    norm_conversations: list[dict[str, Any]] = []
    for row in snapshot["conversations"]:
        record = json.loads(row["record_json"])
        record["head_id"] = norm_id("entry", record["head_id"])
        record["revision"] = norm_id("rev", record["revision"])
        record["branches"] = [norm_id("entry", b) for b in record["branches"]]
        if record.get("updated_at") is not None:
            record["updated_at"] = "<timestamp>"
        norm_conversations.append(
            {
                "conversation_id": row["conversation_id"],
                "scope": row["scope"],
                "head_id": norm_id("entry", row["head_id"]),
                "branches": [norm_id("entry", b) for b in json.loads(row["branches_json"])],
                "revision": norm_id("rev", row["revision"]),
                "title": row["title"],
                "updated_at": "<timestamp>",
                "record": record,
            }
        )

    return {"conversations": norm_conversations, "entries": norm_entries}


def _assert_1_97_2_json_contract(snapshot: dict[str, list[dict[str, Any]]]) -> None:
    """Assert persisted record_json and entry_json stay inside the 1.97.2 key contract."""
    expected_record_keys = {
        "conversation_id",
        "head_id",
        "usage",
        "deferred_tool_requests",
        "scope",
        "forked_from",
        "forked_at",
        "branches",
        "revision",
        "updated_at",
        "format_version",
    }
    for row in snapshot["conversations"]:
        record = json.loads(row["record_json"])
        assert set(record) == expected_record_keys
        dtr = record["deferred_tool_requests"]
        if dtr is not None:
            assert set(dtr) <= {"calls", "approvals", "metadata", "_kinds"}
            assert "validated_args" not in dtr
            for part in (*dtr["calls"], *dtr["approvals"]):
                assert "ui_visibility" not in part
    for row in snapshot["entries"]:
        entry = json.loads(row["entry_json"])
        message = entry["message"]
        for part in message.get("parts", []):
            if isinstance(part, dict):
                assert "ui_visibility" not in part
        for attempt in message.get("failed_attempts") or ():
            assert "kind" not in attempt
            assert "retry_after" not in attempt


def _parse_sse(body: str) -> list[dict[str, Any]]:
    return [
        json.loads(line[6:])
        for line in body.splitlines()
        if line.startswith("data: ") and line[6:] != "[DONE]"
    ]


def _normalize_sse(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    id_map: dict[str, str] = {}

    def norm_id(prefix: str, value: str) -> str:
        if value not in id_map:
            id_map[value] = f"<{prefix}_{len(id_map) + 1}>"
        return id_map[value]

    normalized = []
    for chunk in chunks:
        item = json.loads(json.dumps(chunk))
        if item.get("type") == "start" and "messageId" in item:
            item["messageId"] = norm_id("msg", item["messageId"])
        if item.get("type") == "tool-approval-request" and "approvalId" in item:
            item["approvalId"] = norm_id("approval", item["approvalId"])
        if item.get("type") == "data-conversation-saved" and isinstance(item.get("data"), dict):
            data = item["data"]
            if "revision" in data:
                data["revision"] = "<revision>"
            if "headId" in data:
                data["headId"] = "<head_id>"
            if "entry_ids" in data and isinstance(data["entry_ids"], list):
                data["entry_ids"] = [f"<entry_{i + 1}>" for i in range(len(data["entry_ids"]))]
            if "messageIds" in data and isinstance(data["messageIds"], list):
                data["messageIds"] = [
                    f"<saved_msg_{i + 1}>" for i in range(len(data["messageIds"]))
                ]
        if item.get("type") == "message-metadata" and isinstance(item.get("messageMetadata"), dict):
            meta = item["messageMetadata"].get("pydantic_ai")
            if isinstance(meta, dict) and "timestamp" in meta:
                meta["timestamp"] = "<timestamp>"
        if item.get("type") in {"text-start", "text-delta", "text-end"} and isinstance(
            item.get("id"), str
        ):
            item["id"] = norm_id("text", item["id"])
        if item.get("type") == "data-maxai-block" and isinstance(item.get("data"), dict):
            data = item["data"]
            if isinstance(data.get("attempt_id"), str):
                data["attempt_id"] = norm_id("attempt", data["attempt_id"])
            if isinstance(data.get("block_id"), str):
                data["block_id"] = norm_id("block", data["block_id"])
        normalized.append(item)
    return normalized


def _user_turn(chat: str, message_id: str, text: str) -> dict[str, Any]:
    return {
        "trigger": "submit-message",
        "id": chat,
        "messages": [{"id": message_id, "role": "user", "parts": [{"type": "text", "text": text}]}],
    }


def _keys(value: Any) -> set[str]:
    if isinstance(value, list):
        return {k for item in value for k in _keys(item)}
    if isinstance(value, dict):
        return {*value, *(k for item in value.values() for k in _keys(item))}
    return set()


def _wire_snapshot(request: httpx2.Request) -> dict[str, Any]:
    headers = request.headers
    return {
        "method": request.method,
        "endpoint": request.url.path,
        "query": f"?{request.url.query.decode()}" if request.url.query else "",
        "auth": (
            "codex-bearer"
            if "chatgpt-account-id" in headers
            else "bearer"
            if "authorization" in headers
            else "x-api-key"
            if "x-api-key" in headers
            else "x-goog-api-key"
            if "x-goog-api-key" in headers
            else "none"
        ),
        "state_headers": [h for h in _SESSION_HEADERS if h in headers],
        "body": json.loads(request.content),
    }


class _SyntheticCodexCredentials:
    async def load(self) -> OpenAICodexCredentials:
        return OpenAICodexCredentials(
            access_token="synthetic-access",
            refresh_token="synthetic-refresh",
            account_id="fixture-account",
        )

    async def save(self, _credentials) -> None:
        pytest.fail("fresh fixture credentials must not refresh")


def test_2_77_0_pin_and_mx6_prerequisites():
    assert version("pydantic-ai-slim") == "2.80.0"
    assert version("pydantic-evals") == "2.80.0"
    assert RetryOnModelErrors is not None
    for slug in ("gpt-6.2-sol", "gpt-6.2-astra"):
        for provider_cls in (OpenAIProvider, OpenAICodexProvider):
            profile = provider_cls.model_profile(slug)
            assert profile is not None
            assert profile.get("supports_thinking") is True
            assert profile.get("openai_supports_encrypted_reasoning_content") is True


def test_default_models_and_storage_schema_are_unchanged(tmp_path):
    assert DEFAULT_ROUTE == "openai/gpt-6-luna"
    assert PROVIDER_REGISTRY["openai"].default_model == "gpt-6-luna"
    assert PROVIDER_REGISTRY["openai"].complex_model == "gpt-6.2-sol"
    assert PROVIDER_REGISTRY["openai-codex"].default_model == "gpt-6-luna"
    assert PROVIDER_REGISTRY["openai-codex"].complex_model == "gpt-6.2-sol"

    db = SqliteDatabase(tmp_path / "schema.db", migrations_dir=MIGRATIONS)
    with db.read() as conn:
        conv_cols = [
            row["name"]
            for row in conn.execute("PRAGMA table_info(assistant_conversations)").fetchall()
        ]
        entry_cols = [
            row["name"]
            for row in conn.execute("PRAGMA table_info(assistant_conversation_entries)").fetchall()
        ]
    assert conv_cols == [
        "conversation_id",
        "scope",
        "head_id",
        "branches_json",
        "revision",
        "title",
        "updated_at",
        "record_json",
    ]
    assert entry_cols == ["entry_id", "parent_id", "entry_json", "created_at"]


def test_2_68_persisted_multi_turn_history_stays_readable_and_continuable(tmp_path):
    fixture = _HISTORY_FIXTURE["cases"]["multi_turn_tool_and_retry"]
    db_path = tmp_path / "multi.db"
    _seed_sqlite(db_path, fixture["sqlite"])
    seen_history: list[list[Any]] = []

    async def follow_up_stream(messages, info: AgentInfo):
        seen_history.append(list(messages))
        last = messages[-1]
        if isinstance(last, ModelRequest) and any(
            isinstance(p, ToolReturnPart) for p in last.parts
        ):
            yield "Follow-up confirmed from the pinned snapshot [ev_test]."
            return
        yield {
            0: DeltaToolCall(
                name="lookup_total", json_args='{"scope":"broker_total"}', tool_call_id="call_u3"
            )
        }

    async def bind(tier):
        return BoundModel(FunctionModel(stream_function=follow_up_stream), run_settings(None))

    app, service = _make_app(db_path, bind)
    client = TestClient(app)

    assert client.get("/v1/assistant/conversations").json() == fixture["conversations_list"]
    assert client.get("/v1/assistant/conversations/hist-multi").json() == fixture["ui_messages"]

    res = client.post("/v1/assistant/chat", json=_user_turn("hist-multi", "u3", "Check again"))
    assert res.status_code == 200
    chunks = _parse_sse(res.text)
    assert any(c["type"] == "data-conversation-saved" for c in chunks)
    assert not any(c["type"] in {"text-start", "text-delta", "text-end"} for c in chunks)
    assert "".join(c["data"]["text"] for c in chunks if c["type"] == "data-maxai-block") == (
        "Follow-up confirmed from the pinned snapshot [ev_test]."
    )

    first_request_prompts = [
        part.content
        for msg in seen_history[0]
        if isinstance(msg, ModelRequest)
        for part in msg.parts
        if isinstance(part, UserPromptPart)
        and not str(part.content).startswith("<system>Verified turn context")
    ]
    assert first_request_prompts == ["How did ISA do?", "And total?", "Check again"]

    record = asyncio.run(service.store.read_record("hist-multi"))
    assert record is not None
    assert len(record.branches) == 1
    _assert_1_97_2_json_contract(_dump_sqlite(db_path))
    reloaded = client.get("/v1/assistant/conversations/hist-multi").json()
    assert [m["role"] for m in reloaded["messages"]].count("user") == 3


def test_2_68_persisted_pending_approval_stays_readable_and_resumable(tmp_path):
    fixture = _HISTORY_FIXTURE["cases"]["pending_approval"]
    db_path = tmp_path / "approval.db"
    _seed_sqlite(db_path, fixture["sqlite"])

    async def resume_stream(messages, info: AgentInfo):
        last = messages[-1]
        assert isinstance(last, ModelRequest)
        returns = [p for p in last.parts if isinstance(p, ToolReturnPart)]
        assert returns and returns[0].content == "saved:hi"
        yield "Approved and saved."

    async def bind(tier):
        return BoundModel(FunctionModel(stream_function=resume_stream), run_settings(None))

    app, _ = _make_app(db_path, bind)
    client = TestClient(app)

    assert client.get("/v1/assistant/conversations").json() == fixture["conversations_list"]
    assert client.get("/v1/assistant/conversations/hist-approval").json() == fixture["ui_messages"]

    approve = {
        "trigger": "submit-message",
        "id": "hist-approval",
        "messages": [
            {
                "id": "a1",
                "role": "assistant",
                "parts": [
                    {
                        "type": "tool-save_note",
                        "toolCallId": fixture["tool_call_id"],
                        "state": "approval-responded",
                        "input": {"text": "hi"},
                        "approval": {"id": fixture["approval_id"], "approved": True},
                    }
                ],
            }
        ],
    }
    resumed = client.post("/v1/assistant/chat", json=approve)
    assert resumed.status_code == 200
    chunks = _parse_sse(resumed.text)
    outputs = [c for c in chunks if c["type"] == "tool-output-available"]
    assert outputs and outputs[0]["output"] == "saved:hi"
    assert any(c["type"] == "data-conversation-saved" for c in chunks)
    assert not any(c["type"] in {"text-start", "text-delta", "text-end"} for c in chunks)
    assert "".join(c["data"]["text"] for c in chunks if c["type"] == "data-maxai-block") == (
        "Approved and saved."
    )
    _assert_1_97_2_json_contract(_dump_sqlite(db_path))


@dataclass(kw_only=True)
class _ToolReturnPartV277(ToolReturnPart):
    outcome: Literal["success", "failed", "denied", "interrupted", "retried"] = "success"


def test_skipped_tool_is_saved_without_marking_a_data_gap(tmp_path):
    async def stream(_messages, info: AgentInfo):
        (output_tool,) = info.output_tools
        yield "The note is ready."
        yield {
            0: DeltaToolCall(
                name=output_tool.name,
                json_args='{"response":"The note is ready."}',
                tool_call_id="final",
            ),
            1: DeltaToolCall(name="lookup_total", json_args="{}", tool_call_id="skipped"),
        }

    db = tmp_path / "skipped.db"
    app, service = _make_app(
        db,
        lambda _: asyncio.sleep(
            0, BoundModel(FunctionModel(stream_function=stream), run_settings(None))
        ),
    )
    service.agent = Agent(
        output_type=[str, ToolOutput(str)], toolsets=[_toolset()], end_strategy="early"
    )
    response = TestClient(app).post(
        "/v1/assistant/chat", json=_user_turn("skip", "u1", "Summarize the note.")
    )
    assert response.status_code == 200
    events = tuple(_parse_sse(response.text))
    assert [e["data"]["outcome"] for e in events if e["type"] == "data-turn-outcome"] == [
        "answered"
    ]
    tool_event = next(e for e in events if e["type"] == "tool-input-error")
    assert tool_event["providerMetadata"]["pydantic_ai"]["outcome"] == "skipped"
    live_calls = suite_a._scan_sse(events)[0]
    skipped = next(call for call in live_calls if call.tool_call_id == "skipped")
    assert skipped.skipped and skipped.error_text is None and skipped.output is None

    legacy_return = TypeAdapter(_ToolReturnPartV277)
    ((entry_id, skipped_return),) = [
        (row["entry_id"], legacy_return.validate_json(json.dumps(part)))
        for row in _dump_sqlite(db)["entries"]
        for part in json.loads(row["entry_json"])["message"]["parts"]
        if part["part_kind"] == "tool-return" and part["tool_call_id"] == "skipped"
    ]
    assert skipped_return.outcome == "interrupted"
    assert skipped_return.content == tool_event["errorText"]
    entry = asyncio.run(service.store.read_entry(entry_id))
    assert entry.message.parts[0].outcome == "skipped"

    async def follow_up(messages, _info):
        (previous_return,) = [
            part
            for message in messages
            for part in message.parts
            if isinstance(part, ToolReturnPart) and part.tool_call_id == "skipped"
        ]
        assert previous_return.outcome == "skipped"
        yield "The note is still ready."

    reloaded_app, _ = _make_app(
        db,
        lambda _: asyncio.sleep(
            0, BoundModel(FunctionModel(stream_function=follow_up), run_settings(None))
        ),
    )
    client = TestClient(reloaded_app)
    stored = client.get("/v1/assistant/conversations/skip").json()["messages"]
    part = next(p for p in stored[-1]["parts"] if p.get("toolCallId") == "skipped")
    assert part["callProviderMetadata"]["pydantic_ai"]["outcome"] == "skipped"
    resumed = client.post("/v1/assistant/chat", json=_user_turn("skip", "u2", "Still ready?"))
    assert resumed.status_code == 200
    assert [
        e["data"]["text"] for e in _parse_sse(resumed.text) if e["type"] == "data-maxai-block"
    ] == ["The note is still ready."]


def test_newly_written_sqlite_json_matches_2_68_contract_for_approval_and_tool_continuation(
    tmp_path,
):
    async def approval_stream(messages, info: AgentInfo):
        last = messages[-1]
        if isinstance(last, ModelRequest) and any(
            isinstance(p, ToolReturnPart) for p in last.parts
        ):
            yield "Approved in fresh process."
            return
        yield {
            0: DeltaToolCall(
                name="save_note", json_args=json.dumps({"text": "hi"}), tool_call_id="call_save_1"
            )
        }

    approval_db = tmp_path / "fresh_approval.db"
    app_pause, _ = _make_app(
        approval_db,
        lambda tier: asyncio.sleep(
            0, BoundModel(FunctionModel(stream_function=approval_stream), run_settings(None))
        ),
    )
    pause_res = TestClient(app_pause).post(
        "/v1/assistant/chat", json=_user_turn("hist-approval", "u1", "Save hi")
    )
    assert pause_res.status_code == 200
    pause_chunks = _parse_sse(pause_res.text)
    assert any(c["type"] == "tool-approval-request" for c in pause_chunks)

    actual_approval_sqlite = _dump_sqlite(approval_db)
    _assert_1_97_2_json_contract(actual_approval_sqlite)
    expected_approval_sqlite = _HISTORY_FIXTURE["cases"]["pending_approval"]["sqlite"]
    assert _normalize_persisted_sqlite(actual_approval_sqlite) == _normalize_persisted_sqlite(
        expected_approval_sqlite
    )

    req_chunk = next(c for c in pause_chunks if c["type"] == "tool-approval-request")
    app_resume, _ = _make_app(
        approval_db,
        lambda tier: asyncio.sleep(
            0, BoundModel(FunctionModel(stream_function=approval_stream), run_settings(None))
        ),
    )
    resumed = TestClient(app_resume).post(
        "/v1/assistant/chat",
        json={
            "trigger": "submit-message",
            "id": "hist-approval",
            "messages": [
                {
                    "id": "a1",
                    "role": "assistant",
                    "parts": [
                        {
                            "type": "tool-save_note",
                            "toolCallId": "call_save_1",
                            "state": "approval-responded",
                            "input": {"text": "hi"},
                            "approval": {"id": req_chunk["approvalId"], "approved": True},
                        }
                    ],
                }
            ],
        },
    )
    assert resumed.status_code == 200
    resume_chunks = _parse_sse(resumed.text)
    outputs = [c for c in resume_chunks if c["type"] == "tool-output-available"]
    assert outputs and outputs[0]["output"] == "saved:hi"
    assert any(c["type"] == "data-conversation-saved" for c in resume_chunks)
    _assert_1_97_2_json_contract(_dump_sqlite(approval_db))

    turn_state = {"retry_sent": False, "turn2_rev": 2}

    async def multi_stream(messages, info: AgentInfo):
        last = messages[-1]
        returns = (
            [p for p in last.parts if isinstance(p, ToolReturnPart)]
            if isinstance(last, ModelRequest)
            else []
        )
        prompts = [
            part.content
            for msg in messages
            if isinstance(msg, ModelRequest)
            for part in msg.parts
            if isinstance(part, UserPromptPart)
            and not str(part.content).startswith("<system>Verified turn context")
        ]
        if len(prompts) == 1:
            if any(p.outcome == "success" for p in returns):
                yield "{{/data/total_value_gbp}} [ev_test]\n{{cash-flows}} [inference]"
                return
            if not turn_state["retry_sent"]:
                turn_state["retry_sent"] = True
                yield {
                    0: DeltaToolCall(
                        name="lookup_note",
                        json_args=json.dumps({"wrong": 1}),
                        tool_call_id="call_bad_1",
                    )
                }
                return
            yield {
                0: DeltaToolCall(
                    name="lookup_note",
                    json_args=json.dumps({"text": "ok"}),
                    tool_call_id="call_good_1",
                )
            }
            return

        if any(p.outcome == "success" for p in returns):
            label = "first" if turn_state["turn2_rev"] == 3 else "second"
            yield f"The portfolio summary is confirmed [ev_test] ({label} try)."
            return
        turn_state["turn2_rev"] += 1
        call_id = f"call_total_{turn_state['turn2_rev']}"
        yield {
            0: DeltaToolCall(
                name="lookup_total", json_args=json.dumps({"scope": "isa"}), tool_call_id=call_id
            )
        }

    multi_db = tmp_path / "fresh_multi.db"
    app_multi, _ = _make_app(
        multi_db,
        lambda tier: asyncio.sleep(
            0, BoundModel(FunctionModel(stream_function=multi_stream), run_settings(None))
        ),
    )
    client_multi = TestClient(app_multi)
    turn1 = _user_turn("hist-multi", "u1", "How did ISA do?")
    turn1["context"] = {
        "page": "analytics",
        "scope": "isa",
        "range": "ALL",
        "benchmark": "QQQ",
        "start": "2026-01-06",
        "end": "2026-01-20",
        "timezone": "Europe/London",
    }
    assert client_multi.post("/v1/assistant/chat?format=references", json=turn1).status_code == 200
    assert (
        client_multi.post(
            "/v1/assistant/chat", json=_user_turn("hist-multi", "u2", "And total?")
        ).status_code
        == 200
    )
    assert (
        client_multi.post(
            "/v1/assistant/chat", json=_user_turn("hist-multi", "u2", "And total?")
        ).status_code
        == 200
    )

    actual_multi_sqlite = _dump_sqlite(multi_db)
    _assert_1_97_2_json_contract(actual_multi_sqlite)
    sanitized_retry = json.dumps(
        {
            "error_code": "tool_invalid_arguments",
            "retryable": True,
            "next_action": "correct_arguments",
            "missing": ["text"],
            "unsupported": ["unknown_field"],
        },
        separators=(",", ":"),
    )
    retried_parts = [
        part
        for row in actual_multi_sqlite["entries"]
        for part in json.loads(row["entry_json"])["message"].get("parts", [])
        if part.get("tool_call_id") == "call_bad_1" and part.get("outcome") == "retried"
    ]
    assert len(retried_parts) == 1
    assert retried_parts[0]["content"] == sanitized_retry
    assert retried_parts[0]["retry"]["cause"] == "model_retry"
    conv_row = actual_multi_sqlite["conversations"][0]
    assert len(json.loads(conv_row["branches_json"])) == 1
    reloaded = client_multi.get("/v1/assistant/conversations/hist-multi").json()
    assert [m["role"] for m in reloaded["messages"]] == ["user", "assistant", "user", "assistant"]
    assert reloaded["messages"][0]["metadata"]["turnContext"]["scope"] == "isa"
    turn2_blocks = [
        p["data"]["text"]
        for p in reloaded["messages"][3]["parts"]
        if p.get("type") == "data-maxai-block"
    ]
    assert turn2_blocks == ["The portfolio summary is confirmed [ev_test] (second try)."]


def test_2_68_persisted_rich_parts_history_stays_readable(tmp_path):
    fixture = _HISTORY_FIXTURE["cases"]["rich_parts"]
    db_path = tmp_path / "rich.db"
    db = _seed_sqlite(db_path, fixture["sqlite"])
    store = SqliteConversationStore(db)
    loaded = asyncio.run(store.load("hist-rich-parts", scope="workspace"))
    assert loaded is not None
    assert len(loaded.messages) == fixture["message_count"]

    async def unused_bind(tier):
        raise AssertionError("no model invocation expected when reading history")

    app, _ = _make_app(db_path, unused_bind)
    ui = TestClient(app).get("/v1/assistant/conversations/hist-rich-parts").json()
    assert ui["messages"] == fixture["ui_messages"]


def _normalize_wire_instructions(
    body: dict[str, Any], *, expected_prompt: str | None = None
) -> None:
    local_time = "The user's local time is 2026-11-20 12:00 (Europe/London)."
    if isinstance(body.get("instructions"), str):
        if expected_prompt is not None:
            assert body["instructions"] == f"{expected_prompt}\n\n{local_time}"
        body["instructions"] = "<instructions>"
    elif isinstance(body.get("system"), list) and body["system"]:
        if expected_prompt is not None:
            assert body["system"][0]["text"] == expected_prompt
            assert body["system"][1]["text"] == local_time
        body["system"][0]["text"] = "<instructions>"
    elif isinstance(body.get("systemInstruction"), dict):
        parts = body["systemInstruction"].get("parts", [])
        if expected_prompt is not None:
            assert parts[0]["text"] == expected_prompt
            assert parts[1]["text"] == local_time
        parts[0]["text"] = "<instructions>"
    elif (
        isinstance(body.get("messages"), list)
        and body["messages"]
        and body["messages"][0].get("role") == "system"
    ):
        if expected_prompt is not None:
            assert body["messages"][0]["content"] == expected_prompt
            assert body["messages"][1]["content"] == local_time
        body["messages"][0]["content"] = "<instructions>"


@pytest.mark.parametrize("case", _REQUESTS_FIXTURE["cases"], ids=lambda row: row["id"])
def test_provider_request_payloads_match_2_68_baseline(monkeypatch, case):
    remaining = list(case["streams"])
    seen: list[dict[str, Any]] = []

    def transport(request: httpx2.Request) -> httpx2.Response:
        seen.append(_wire_snapshot(request))
        body = remaining.pop(0)
        return httpx2.Response(200, text=body, headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(
        llm_model_module, "_base_transport", lambda: httpx2.MockTransport(transport)
    )

    async def run() -> str:
        codex = case["provider"] == "openai-codex"
        local = case["provider"] == "ollama"
        conn = ModelConnection(
            provider=case["provider"],
            model=case["model"],
            base_url=case["base_url"],
            api_key=None if (codex or local) else "synthetic-key",
            codex_credentials=_SyntheticCodexCredentials() if codex else None,
        )
        model = build_model(conn, max_retries=0)
        agent = build_assistant_agent([FunctionToolset([Tool(lookup_total)])])
        deps = SyntheticDeps(page="overview", timezone="Europe/London")
        async with (
            model,
            agent.run_stream_events(
                "What is my ISA total?",
                deps=deps,
                model=model,
                model_settings=run_settings(case["reasoning"]),
                instructions="The user's local time is 2026-11-20 12:00 (Europe/London).",
            ) as stream,
        ):
            output = ""
            async for event in stream:
                if hasattr(event, "result"):
                    output = event.result.output
            return output

    output = asyncio.run(run())
    assert output == case["final_output"]
    assert not remaining
    assert len(seen) == len(case["requests"])
    for actual, expected in zip(seen, case["requests"], strict=True):
        assert actual["state_headers"] == []
        assert not _PRIVACY_FIELDS.intersection(_keys(actual["body"]))
        expected_copy = json.loads(json.dumps(expected))
        actual_copy = json.loads(json.dumps(actual))
        if case["id"] == "anthropic-claude-sonnet-5-medium-tool-continuation":
            assert actual_copy["body"]["thinking"] == {
                "type": "adaptive",
                "display": "summarized",
            }
            assert expected_copy["body"]["thinking"] == {"type": "adaptive"}
            actual_copy["body"]["thinking"] = {"type": "adaptive"}
        elif case["id"] == "ollama-qwen3.5-text":
            assert "max_completion_tokens" not in actual_copy["body"]
            assert actual_copy["body"].pop("max_tokens") == expected_copy["body"].pop(
                "max_completion_tokens"
            )
        _normalize_wire_instructions(actual_copy["body"], expected_prompt=INSTRUCTIONS)
        _normalize_wire_instructions(expected_copy["body"])
        assert actual_copy == expected_copy


@pytest.mark.parametrize(
    ("provider", "endpoint", "role"),
    [
        ("openai", "/v1/responses", "developer"),
        ("openai-codex", "/backend-api/codex/responses", "system"),
        ("deepseek", "/chat/completions", "system"),
    ],
)
def test_intent_context_roles_on_wire_and_absence_from_sqlite(
    monkeypatch, tmp_path, provider, endpoint, role
):
    case = next(row for row in _REQUESTS_FIXTURE["cases"] if row["provider"] == provider)
    streams = [
        stream.replace(r"Total is \u00a31,234.50 [ev_test].", "The lookup finished.")
        for stream in case["streams"]
    ]
    captured = []

    def transport(request):
        captured.append(_wire_snapshot(request))
        return httpx2.Response(
            200, text=streams.pop(0), headers={"content-type": "text/event-stream"}
        )

    monkeypatch.setattr(
        llm_model_module, "_base_transport", lambda: httpx2.MockTransport(transport)
    )

    async def bind(_route):
        codex = provider == "openai-codex"
        connection = ModelConnection(
            provider=provider,
            model=case["model"],
            base_url=case["base_url"],
            api_key=None if codex else "synthetic-key",
            codex_credentials=_SyntheticCodexCredentials() if codex else None,
        )
        return BoundModel(build_model(connection, max_retries=0), run_settings(case["reasoning"]))

    app, service = _make_app(tmp_path / "intent-context.db", bind)
    prompt = "Read the Invest account total."
    with TestClient(app) as client:
        response = client.post(
            "/v1/assistant/chat",
            json={
                **_user_turn("intent-context", "u1", prompt),
                "context": {"page": "overview", "timezone": "UTC"},
            },
        )
        assert response.status_code == 200
        assert not [event for event in _parse_sse(response.text) if event["type"] == "error"]

    marker = "Verified turn context"
    assert len(captured) == 2
    for request in captured:
        assert request["endpoint"] == endpoint
        body = request["body"]
        wire_messages = body["messages"] if provider == "deepseek" else body["input"]
        [summary] = [message for message in wire_messages if marker in json.dumps(message)]
        assert summary["role"] == role
        assert summary == wire_messages[-1]
        assert "2026-11-20 12:00 (UTC)" in summary["content"]
        assert "the overview page" in summary["content"]

    async def reload():
        conversation = await service.store.load("intent-context", scope="workspace")
        assert conversation is not None
        parts = [part for message in conversation.messages for part in message.parts]
        assert [part.content for part in parts if isinstance(part, UserPromptPart)] == [prompt]
        assert marker not in str(conversation.messages)

    asyncio.run(reload())


def test_sse_tool_continuation_and_retry_match_2_68_baseline(tmp_path):
    async def tool_cont_stream(messages, info: AgentInfo):
        last = messages[-1]
        if isinstance(last, ModelRequest) and any(
            isinstance(p, ToolReturnPart) for p in last.parts
        ):
            yield "{{/data/total_value_gbp}} [ev_test]\n"
            yield "{{cash-flows}} [inference]"
            return
        yield {
            0: DeltaToolCall(
                name="lookup_total", json_args='{"scope":"isa"}', tool_call_id="call_1"
            )
        }

    app1, _ = _make_app(
        tmp_path / "sse1.db",
        lambda tier: asyncio.sleep(
            0, BoundModel(FunctionModel(stream_function=tool_cont_stream), run_settings(None))
        ),
    )
    res1 = TestClient(app1).post(
        "/v1/assistant/chat?format=references",
        json={
            **_user_turn("sse-tool", "u1", "What is my total?"),
            "context": {"page": "overview", "timezone": "Europe/London"},
        },
    )
    exp1 = _SSE_FIXTURE["cases"]["tool_continuation"]
    chunks1 = _parse_sse(res1.text)
    assert res1.status_code == exp1["status_code"]
    assert ("data: [DONE]" in res1.text) is exp1["raw_sse_has_done"]
    assert [c["type"] for c in chunks1] == [
        "start",
        "start-step",
        "tool-input-start",
        "tool-input-delta",
        "tool-input-available",
        "tool-output-available",
        "finish-step",
        "start-step",
        "data-maxai-block",
        "data-turn-outcome",
        "data-conversation-saved",
        "message-metadata",
        "finish-step",
        "finish",
    ]
    assert "".join(c["data"]["text"] for c in chunks1 if c["type"] == "data-maxai-block") == (
        "{{/data/total_value_gbp}} [ev_test]\n{{cash-flows}} [inference]"
    )
    assert (len(TestClient(app1).get("/v1/assistant/conversations").json()) == 1) is exp1["saved"]

    retry_calls: list[str] = []

    async def retry_stream(messages, info: AgentInfo):
        last = messages[-1]
        returns = (
            [p for p in last.parts if isinstance(p, ToolReturnPart)]
            if isinstance(last, ModelRequest)
            else []
        )
        if any(p.outcome == "success" for p in returns):
            yield "Recovered with note ok."
            return
        if not retry_calls:
            retry_calls.append("bad")
            yield {
                0: DeltaToolCall(
                    name="lookup_note", json_args='{"wrong":1}', tool_call_id="call_bad"
                )
            }
        else:
            retry_calls.append("good")
            yield {
                0: DeltaToolCall(
                    name="lookup_note", json_args='{"text":"ok"}', tool_call_id="call_good"
                )
            }

    app2, _ = _make_app(
        tmp_path / "sse2.db",
        lambda tier: asyncio.sleep(
            0, BoundModel(FunctionModel(stream_function=retry_stream), run_settings(None))
        ),
    )
    res2 = TestClient(app2).post(
        "/v1/assistant/chat", json=_user_turn("sse-retry", "u1", "Check note")
    )
    exp2 = _SSE_FIXTURE["cases"]["tool_retry_recovery"]
    chunks2 = _parse_sse(res2.text)
    sanitized_error = json.dumps(
        {
            "error_code": "tool_invalid_arguments",
            "retryable": True,
            "next_action": "correct_arguments",
            "missing": ["text"],
            "unsupported": ["unknown_field"],
        },
        separators=(",", ":"),
    )
    assert [c["type"] for c in chunks2] == [
        "start",
        "start-step",
        "tool-input-start",
        "tool-input-delta",
        "tool-input-error",
        "finish-step",
        "start-step",
        "tool-input-start",
        "tool-input-delta",
        "tool-input-available",
        "tool-output-available",
        "finish-step",
        "start-step",
        "data-maxai-block",
        "data-turn-outcome",
        "data-conversation-saved",
        "message-metadata",
        "finish-step",
        "finish",
    ]
    error_chunks = [
        c
        for c in chunks2
        if c.get("type") == "tool-input-error" and c.get("toolCallId") == "call_bad"
    ]
    assert len(error_chunks) == 1
    assert error_chunks[0]["errorText"] == sanitized_error
    assert "".join(c["data"]["text"] for c in chunks2 if c["type"] == "data-maxai-block") == (
        "Recovered with note ok."
    )
    assert (len(TestClient(app2).get("/v1/assistant/conversations").json()) == 1) is exp2["saved"]


def test_sse_approval_stop_and_timeout_match_2_68_baseline(tmp_path, monkeypatch, caplog):
    async def approve_stream(messages, info: AgentInfo):
        last = messages[-1]
        if isinstance(last, ModelRequest) and any(
            isinstance(p, ToolReturnPart) for p in last.parts
        ):
            yield "Done."
            return
        yield {
            0: DeltaToolCall(
                name="save_note", json_args='{"text":"hi"}', tool_call_id="call_approve"
            )
        }

    db_app = tmp_path / "sse_approve.db"
    app3, _ = _make_app(
        db_app,
        lambda tier: asyncio.sleep(
            0, BoundModel(FunctionModel(stream_function=approve_stream), run_settings(None))
        ),
    )
    pause = TestClient(app3).post(
        "/v1/assistant/chat", json=_user_turn("sse-approve", "u1", "Save hi")
    )
    pause_chunks = _parse_sse(pause.text)
    exp3 = _SSE_FIXTURE["cases"]["approval_pause_and_resume"]
    assert [c["type"] for c in pause_chunks] == exp3["pause_chunk_types"]
    assert _normalize_sse(pause_chunks) == exp3["pause_normalized_chunks"]

    req_chunk = next(c for c in pause_chunks if c["type"] == "tool-approval-request")
    call_chunk = next(c for c in pause_chunks if c["type"] == "tool-input-available")
    app3_resumed, _ = _make_app(
        db_app,
        lambda tier: asyncio.sleep(
            0, BoundModel(FunctionModel(stream_function=approve_stream), run_settings(None))
        ),
    )
    resumed = TestClient(app3_resumed).post(
        "/v1/assistant/chat",
        json={
            "trigger": "submit-message",
            "id": "sse-approve",
            "messages": [
                {
                    "id": "a1",
                    "role": "assistant",
                    "parts": [
                        {
                            "type": "tool-save_note",
                            "toolCallId": call_chunk["toolCallId"],
                            "state": "approval-responded",
                            "input": {"text": "hi"},
                            "approval": {"id": req_chunk["approvalId"], "approved": True},
                        }
                    ],
                }
            ],
        },
    )
    resumed_chunks = _parse_sse(resumed.text)
    assert [c["type"] for c in resumed_chunks] == [
        "start",
        "tool-input-available",
        "tool-output-available",
        "start-step",
        "data-maxai-block",
        "data-turn-outcome",
        "data-conversation-saved",
        "message-metadata",
        "finish-step",
        "finish",
    ]
    assert "".join(
        c["data"]["text"] for c in resumed_chunks if c["type"] == "data-maxai-block"
    ) == ("Done.")
    reloaded_resume = TestClient(app3_resumed).get("/v1/assistant/conversations/sse-approve").json()
    resume_tool_parts = [
        p
        for m in reloaded_resume["messages"]
        for p in m["parts"]
        if p.get("toolCallId") == call_chunk["toolCallId"]
    ]
    assert len(resume_tool_parts) == 1
    assert resume_tool_parts[0]["output"] == "saved:hi"

    token = CancellationToken()

    async def cancel_stream(messages, info: AgentInfo):
        yield "partial "
        token.cancel()
        await anyio.sleep(0.05)
        yield "never"

    async def bind_cancel(tier):
        return BoundModel(FunctionModel(stream_function=cancel_stream), run_settings(None), token)

    app4, _ = _make_app(tmp_path / "sse_stop.db", bind_cancel)
    res4 = TestClient(app4).post("/v1/assistant/chat", json=_user_turn("sse-stop", "u1", "Stop me"))
    chunks4 = _parse_sse(res4.text)
    exp4 = _SSE_FIXTURE["cases"]["stop_cancelled"]
    assert [c["type"] for c in chunks4] == [
        "start",
        "start-step",
        "data-turn-outcome",
        "abort",
        "finish-step",
    ]
    assert (len(TestClient(app4).get("/v1/assistant/conversations").json()) == 1) is exp4["saved"]

    async def slow_stream(messages, info: AgentInfo):
        yield "starting "
        await anyio.sleep(5)
        yield "never"

    monkeypatch.setattr(service_module, "RUN_TIMEOUT_SECONDS", 0.25)
    app5, _ = _make_app(
        tmp_path / "sse_timeout.db",
        lambda tier: asyncio.sleep(
            0, BoundModel(FunctionModel(stream_function=slow_stream), run_settings(None))
        ),
    )
    with caplog.at_level("INFO", logger="trading_max.assistant"):
        res5 = TestClient(app5).post(
            "/v1/assistant/chat", json=_user_turn("sse-timeout", "u1", "Slow")
        )
    chunks5 = _parse_sse(res5.text)
    exp5 = _SSE_FIXTURE["cases"]["timeout"]
    assert [c["type"] for c in chunks5] == [
        "start",
        "start-step",
        "data-turn-outcome",
        "error",
        "finish-step",
    ]
    assert [c["errorText"] for c in chunks5 if c["type"] == "error"] == ["assistant_timeout"]
    for interrupted in (chunks4, chunks5):
        assert [c["data"]["outcome"] for c in interrupted if c["type"] == "data-turn-outcome"] == [
            "interrupted"
        ]
    assert (len(TestClient(app5).get("/v1/assistant/conversations").json()) == 1) is exp5["saved"]
    assert any(getattr(rec, "status", None) == "timed_out" for rec in caplog.records)


def _run_wire_sse_case(
    tmp_path: Path, monkeypatch, name: str, provider: str, model_name: str, handler
):
    monkeypatch.setattr(llm_model_module, "_base_transport", lambda: httpx2.MockTransport(handler))
    codex = provider == "openai-codex"
    conn = ModelConnection(
        provider=provider,
        model=model_name,
        base_url=REMOTE_BASE_URLS[provider],
        api_key=None if codex else "synthetic-key",
        codex_credentials=_SyntheticCodexCredentials() if codex else None,
    )

    async def bind_real(tier):
        return BoundModel(build_model(conn, max_retries=0), run_settings(None))

    app, service = _make_app(tmp_path / f"wire_{name}.db", bind_real)
    response = TestClient(app).post(
        "/v1/assistant/chat", json=_user_turn(f"wire-{name}", "u1", "Check")
    )
    saved = len(TestClient(app).get("/v1/assistant/conversations").json()) == 1
    loaded = asyncio.run(service.store.load(f"wire-{name}", scope="workspace")) if saved else None
    return response, _parse_sse(response.text), saved, loaded


def test_sse_broken_streams_and_provider_refusals(tmp_path, monkeypatch):
    class _DroppingByteStream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield (
                b'data: {"type":"response.created","response":{"id":"resp_drop","object":"response","created_at":1,"status":"in_progress","model":"gpt-5.6-sol","output":[],"incomplete_details":null},"sequence_number":0}\n\n'
                b'data: {"type":"response.output_item.added","output_index":0,"item":{"id":"msg_drop","type":"message","role":"assistant","status":"in_progress","content":[]},"sequence_number":1}\n\n'
                b'data: {"type":"response.content_part.added","item_id":"msg_drop","output_index":0,"content_index":0,"part":{"type":"output_text","text":"","annotations":[]},"sequence_number":2}\n\n'
                b'data: {"type":"response.output_text.delta","item_id":"msg_drop","output_index":0,"content_index":0,"delta":"Halfway","sequence_number":3}\n\n'
            )
            raise httpx2.RemoteProtocolError("synthetic premature EOF")

        async def aclose(self) -> None:
            pass

    _, chunks, saved, _ = _run_wire_sse_case(
        tmp_path,
        monkeypatch,
        "reset_openai",
        "openai",
        "gpt-5.6-sol",
        lambda _req: httpx2.Response(
            200, stream=_DroppingByteStream(), headers={"content-type": "text/event-stream"}
        ),
    )
    assert [c["type"] for c in chunks] == [
        "start",
        "start-step",
        "data-turn-outcome",
        "error",
        "finish-step",
        "finish",
    ]
    assert [c["errorText"] for c in chunks if c["type"] == "error"] == ["provider_unavailable"]
    assert saved is False

    truncated_openai = (
        'data: {"type":"response.created","response":{"id":"resp_cut","object":"response","created_at":1,"status":"in_progress","model":"gpt-5.6-sol","output":[],"incomplete_details":null},"sequence_number":0}\n\n'
        'data: {"type":"response.output_item.added","output_index":0,"item":{"id":"msg_cut","type":"message","role":"assistant","status":"in_progress","content":[]},"sequence_number":1}\n\n'
        'data: {"type":"response.content_part.added","item_id":"msg_cut","output_index":0,"content_index":0,"part":{"type":"output_text","text":"","annotations":[]},"sequence_number":2}\n\n'
        'data: {"type":"response.output_text.delta","item_id":"msg_cut","output_index":0,"content_index":0,"delta":"Partial cut-off","sequence_number":3}\n\n'
    )
    _, chunks, saved, loaded_oai = _run_wire_sse_case(
        tmp_path,
        monkeypatch,
        "trunc_openai",
        "openai",
        "gpt-5.6-sol",
        lambda _req: httpx2.Response(
            200, text=truncated_openai, headers={"content-type": "text/event-stream"}
        ),
    )
    assert not any(
        c["type"] in {"text-delta", "data-maxai-block", "data-conversation-saved"} for c in chunks
    )
    assert saved is False
    assert loaded_oai is None

    truncated_anthropic = (
        'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_cut","type":"message","role":"assistant","content":[],"model":"claude-haiku-4-5-20251001","usage":{"input_tokens":10,"output_tokens":0}}}\n\n'
        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Partial cut-off"}}\n\n'
    )
    _, chunks, saved, loaded_ant = _run_wire_sse_case(
        tmp_path,
        monkeypatch,
        "trunc_anthropic",
        "anthropic",
        "claude-haiku-4-5-20251001",
        lambda _req: httpx2.Response(
            200, text=truncated_anthropic, headers={"content-type": "text/event-stream"}
        ),
    )
    assert not any(
        c["type"] in {"text-delta", "data-maxai-block", "data-conversation-saved"} for c in chunks
    )
    assert saved is False
    assert loaded_ant is None

    for provider, model_name, body in (
        ("openai", "gpt-5.6-sol", truncated_openai),
        ("anthropic", "claude-haiku-4-5-20251001", truncated_anthropic),
    ):
        monkeypatch.setattr(
            llm_model_module,
            "_base_transport",
            lambda text=body: httpx2.MockTransport(
                lambda _req: httpx2.Response(
                    200, text=text, headers={"content-type": "text/event-stream"}
                )
            ),
        )
        conn = ModelConnection(
            provider=provider,
            model=model_name,
            base_url=REMOTE_BASE_URLS[provider],
            api_key="synthetic-key",
        )
        with pytest.raises(ProviderError) as failure:
            asyncio.run(
                request_completion(
                    conn,
                    messages=[{"role": "user", "content": "Check"}],
                    max_retries=0,
                )
            )
        assert failure.value.code in {"provider_unavailable", "provider_invalid_output"}

    truncated_tool_openai = (
        'data: {"type":"response.created","response":{"id":"resp_tcut","object":"response","created_at":1,"status":"in_progress","model":"gpt-5.6-sol","output":[],"incomplete_details":null},"sequence_number":0}\n\n'
        'data: {"type":"response.output_item.added","output_index":0,"item":{"id":"fc_cut","type":"function_call","call_id":"call_cut","name":"lookup_total","arguments":"","status":"in_progress"},"sequence_number":1}\n\n'
        'data: {"type":"response.function_call_arguments.delta","item_id":"fc_cut","output_index":0,"delta":"{\\"scope\\":\\"is","sequence_number":2}\n\n'
    )
    _, chunks, saved, _ = _run_wire_sse_case(
        tmp_path,
        monkeypatch,
        "trunc_tool",
        "openai",
        "gpt-5.6-sol",
        lambda _req: httpx2.Response(
            200, text=truncated_tool_openai, headers={"content-type": "text/event-stream"}
        ),
    )
    exp_trunc_tool = _SSE_FIXTURE["cases"]["broken_stream_truncated_tool_call_openai"]
    sanitized_json_error = json.dumps(
        {
            "error_code": "tool_invalid_arguments",
            "retryable": True,
            "next_action": "correct_arguments",
            "invalid": ["arguments"],
        },
        separators=(",", ":"),
    )
    expected_trunc_chunks = [
        {**chunk, "errorText": sanitized_json_error}
        if (
            chunk.get("type") == "tool-input-error"
            and chunk.get("toolCallId") == "call_cut"
            and "json_invalid" in str(chunk.get("errorText", ""))
        )
        else chunk
        for chunk in exp_trunc_tool["normalized_chunks"]
    ]
    sdk_chunks = [chunk for chunk in chunks if chunk["type"] != "data-turn-outcome"]
    assert [c["type"] for c in sdk_chunks] == exp_trunc_tool["chunk_types"]
    assert _normalize_sse(sdk_chunks) == expected_trunc_chunks
    assert saved is False

    for case_key, provider, model_name in (
        ("broken_stream_empty_openai", "openai", "gpt-5.6-sol"),
        ("broken_stream_empty_deepseek", "deepseek", "deepseek-v4-flash"),
    ):
        _, chunks, saved, _ = _run_wire_sse_case(
            tmp_path,
            monkeypatch,
            case_key,
            provider,
            model_name,
            lambda _req: httpx2.Response(
                200, text="", headers={"content-type": "text/event-stream"}
            ),
        )
        exp = _SSE_FIXTURE["cases"][case_key]
        sdk_chunks = [chunk for chunk in chunks if chunk["type"] != "data-turn-outcome"]
        assert [c["type"] for c in sdk_chunks] == exp["chunk_types"]
        assert _normalize_sse(sdk_chunks) == exp["normalized_chunks"]
        assert saved is False

    for status in (400, 401, 408, 429, 500):
        resp, chunks, saved, _ = _run_wire_sse_case(
            tmp_path,
            monkeypatch,
            f"http_{status}",
            "openai",
            "gpt-5.6-sol",
            lambda _req, code=status: httpx2.Response(
                code,
                json={
                    "error": {
                        "message": f"sensitive upstream {code} synthetic-secret",
                        "type": "invalid_request_error",
                    }
                },
            ),
        )
        exp = _SSE_FIXTURE["cases"][f"provider_refusal_http_{status}"]
        assert "synthetic-secret" not in resp.text
        assert "sensitive upstream" not in resp.text
        sdk_chunks = [chunk for chunk in chunks if chunk["type"] != "data-turn-outcome"]
        assert [c["type"] for c in sdk_chunks] == exp["chunk_types"]
        assert _normalize_sse(sdk_chunks) == exp["normalized_chunks"]
        assert saved is False

    refusal_streams = [
        (
            "provider_refusal_content_filter_openai",
            "openai",
            "gpt-5.6-sol",
            'data: {"type":"response.created","response":{"id":"resp_ref","object":"response","created_at":1,"status":"in_progress","model":"gpt-5.6-sol","output":[],"incomplete_details":null},"sequence_number":0}\n\n'
            'data: {"type":"response.incomplete","response":{"id":"resp_ref","object":"response","created_at":1,"status":"incomplete","model":"gpt-5.6-sol","output":[],"incomplete_details":{"reason":"content_filter"},"usage":{"input_tokens":10,"output_tokens":0,"total_tokens":10}},"sequence_number":1}\n\n',
        ),
        (
            "provider_refusal_content_filter_deepseek",
            "deepseek",
            "deepseek-v4-flash",
            'data: {"id":"cf_1","object":"chat.completion.chunk","created":1,"model":"deepseek-v4-flash","choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":"content_filter"}]}\n\n',
        ),
        (
            "provider_refusal_anthropic",
            "anthropic",
            "claude-haiku-4-5-20251001",
            'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_ref","type":"message","role":"assistant","content":[],"model":"claude-haiku-4-5-20251001","usage":{"input_tokens":10,"output_tokens":0}}}\n\n'
            'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"refusal","stop_sequence":null},"usage":{"output_tokens":1}}\n\n'
            'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ),
    ]
    for case_key, provider, model_name, sse_body in refusal_streams:
        _, chunks, saved, _ = _run_wire_sse_case(
            tmp_path,
            monkeypatch,
            case_key,
            provider,
            model_name,
            lambda _req, text=sse_body: httpx2.Response(
                200, text=text, headers={"content-type": "text/event-stream"}
            ),
        )
        exp = _SSE_FIXTURE["cases"][case_key]
        sdk_chunks = [chunk for chunk in chunks if chunk["type"] != "data-turn-outcome"]
        assert [c["type"] for c in sdk_chunks] == exp["chunk_types"]
        assert _normalize_sse(sdk_chunks) == exp["normalized_chunks"]
        assert saved is False


@pytest.mark.parametrize(
    ("provider", "model_name", "reasoning", "expected_field", "expected_value"),
    [
        ("openai", "gpt-5.4", "minimal", "reasoning", {"effort": "low", "context": "all_turns"}),
        (
            "openai",
            "gpt-5.4-mini",
            "minimal",
            "reasoning",
            {"effort": "low", "context": "all_turns"},
        ),
        (
            "openai",
            "gpt-6-luna",
            "minimal",
            "reasoning",
            {"effort": "low", "context": "all_turns"},
        ),
        (
            "openai",
            "gpt-6.2-sol",
            "medium",
            "reasoning",
            {"effort": "medium", "context": "all_turns"},
        ),
        (
            "openai",
            "gpt-6.2-astra",
            "minimal",
            "reasoning",
            {"effort": "low", "context": "all_turns"},
        ),
        (
            "openai-codex",
            "gpt-6-luna",
            "minimal",
            "reasoning",
            {"effort": "low", "context": "all_turns"},
        ),
        (
            "openai-codex",
            "gpt-6.2-sol",
            "medium",
            "reasoning",
            {"effort": "medium", "context": "all_turns"},
        ),
        (
            "openai-codex",
            "gpt-6.2-astra",
            "minimal",
            "reasoning",
            {"effort": "low", "context": "all_turns"},
        ),
        (
            "google",
            "gemini-2.5-flash-lite",
            "minimal",
            "generationConfig.thinkingConfig",
            {"include_thoughts": True, "thinking_budget": 512},
        ),
        (
            "anthropic",
            "claude-haiku-4-5-20251001",
            "minimal",
            "thinking",
            {"type": "enabled", "budget_tokens": 1024, "display": "summarized"},
        ),
        (
            "anthropic",
            "claude-haiku-4-5-20251001",
            "low",
            "thinking",
            {"type": "enabled", "budget_tokens": 2048, "display": "summarized"},
        ),
        (
            "anthropic",
            "claude-haiku-4-5-20251001",
            "medium",
            "thinking",
            {"type": "enabled", "budget_tokens": 10000, "display": "summarized"},
        ),
        (
            "anthropic",
            "claude-haiku-4-5-20251001",
            "high",
            "thinking",
            {"type": "enabled", "budget_tokens": 16384, "display": "summarized"},
        ),
        (
            "anthropic",
            "claude-haiku-4-5-20251001",
            "xhigh",
            "thinking",
            {"type": "enabled", "budget_tokens": 32768, "display": "summarized"},
        ),
        (
            "anthropic",
            "claude-haiku-4-5",
            "medium",
            "thinking",
            {"type": "enabled", "budget_tokens": 10000, "display": "summarized"},
        ),
        (
            "anthropic",
            "claude-sonnet-5",
            "medium",
            "thinking",
            {"type": "adaptive", "display": "summarized"},
        ),
        (
            "anthropic",
            "claude-sonnet-4-6",
            "medium",
            "thinking",
            {"type": "adaptive", "display": "summarized"},
        ),
        (
            "anthropic",
            "claude-opus-4-6",
            "medium",
            "thinking",
            {"type": "adaptive", "display": "summarized"},
        ),
        (
            "anthropic",
            "claude-fable-5-1",
            "medium",
            "thinking",
            {"type": "adaptive", "display": "summarized"},
        ),
    ],
)
def test_saved_reasoning_wire_changes_match_2_77_contract(
    monkeypatch, provider, model_name, reasoning, expected_field, expected_value
):
    captured: list[dict[str, Any]] = []

    def transport(request: httpx2.Request) -> httpx2.Response:
        captured.append(json.loads(request.content))
        return httpx2.Response(400, json={"error": {"message": "synthetic stop"}})

    monkeypatch.setattr(
        llm_model_module, "_base_transport", lambda: httpx2.MockTransport(transport)
    )
    codex = provider == "openai-codex"
    conn = ModelConnection(
        provider=provider,
        model=model_name,
        base_url=REMOTE_BASE_URLS[provider],
        api_key=None if codex else "synthetic-key",
        codex_credentials=_SyntheticCodexCredentials() if codex else None,
    )

    async def send() -> None:
        model = build_model(conn, max_retries=0)
        async with model:
            with pytest.raises(ModelHTTPError):
                await model.request(
                    [ModelRequest(parts=[UserPromptPart("Synthetic check")])],
                    run_settings(reasoning),
                    ModelRequestParameters(),
                )

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        asyncio.run(send())

    assert len(captured) == 1
    body = captured[0]
    actual: Any = body
    for key in expected_field.split("."):
        actual = actual[key]
    assert actual == expected_value
    if provider == "anthropic" and expected_value.get("type") == "adaptive":
        assert body["output_config"] == {"effort": reasoning}


@pytest.mark.parametrize(
    ("model_name", "expected_budget"),
    [
        ("gemini-2.5-flash", 128),
        ("gemini-2.5-flash-lite", 0),
    ],
)
def test_google_synthesis_thinking_budget_distinguishes_flash_and_flash_lite(
    monkeypatch, model_name, expected_budget
):
    captured: list[dict[str, Any]] = []

    def transport(request: httpx2.Request) -> httpx2.Response:
        captured.append(json.loads(request.content))
        return httpx2.Response(400, json={"error": {"message": "synthetic stop"}})

    monkeypatch.setattr(
        llm_model_module, "_base_transport", lambda: httpx2.MockTransport(transport)
    )
    conn = ModelConnection(
        provider="google",
        model=model_name,
        base_url=REMOTE_BASE_URLS["google"],
        api_key="synthetic-key",
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with pytest.raises(ProviderError):
            asyncio.run(
                request_completion(
                    conn,
                    messages=[{"role": "user", "content": "Synthetic check"}],
                    max_retries=0,
                )
            )
    assert len(captured) == 1
    assert captured[0]["generationConfig"]["thinkingConfig"] == {"thinking_budget": expected_budget}
