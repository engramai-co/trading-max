import asyncio
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from pydantic_ai import FunctionToolset
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from trading_max.llm_defaults import OPENAI_ASTRA_MODEL
from trading_max_api.agent import tracing
from trading_max_api.agent.deps import TurnState
from trading_max_api.agent.runtime import build_assistant_agent, run_settings
from trading_max_api.agent.service import AssistantUnavailable, BoundModel

from .test_assistant_runtime import events, make_app, user_turn

_MARKER = "synthetic-secret"
_AMOUNT = 87654.32


@asynccontextmanager
async def _client(app, service, root):
    async with tracing.chat_tracing(root) as instrumentation:
        service.instrumentation = instrumentation
        settings = instrumentation.settings
        assert not settings.include_content
        assert not settings.include_binary_content
        assert not settings.include_model_request_parameters
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client


def _rows(root):
    text = "".join(p.read_text() for p in sorted((root / "logs/maxai").glob("*.jsonl")))
    assert _MARKER not in text and str(_AMOUNT) not in text
    return [json.loads(line) for line in text.splitlines()]


def test_chat_span_chain_is_allowlisted_and_isolated(tmp_path):
    def read_portfolio(view: str):
        return {"status": "ok", "data": {"nested": [{"body": view, "amount": _AMOUNT}]}}

    async def stream(messages, info):
        calls = sum(message.kind == "response" for message in messages)
        if calls >= 2:
            yield "Your portfolio summary is ready."
            return
        args = {"view": _MARKER} if calls else {"invalid": [_MARKER, _AMOUNT]}
        yield {
            0: DeltaToolCall(
                name="read_portfolio", json_args=json.dumps(args), tool_call_id=f"{_MARKER}{calls}"
            )
        }

    async def bind(target):
        return BoundModel(
            FunctionModel(stream_function=stream, model_name=OPENAI_ASTRA_MODEL),
            run_settings("high"),
        )

    app, service = make_app(tmp_path, stream, bind=bind)
    service.agent = build_assistant_agent([FunctionToolset([read_portfolio])])

    async def scenario():
        async with _client(app, service, tmp_path) as client:
            return await asyncio.gather(
                *(
                    client.post(
                        "/v1/assistant/chat",
                        json=user_turn(f"{_MARKER}{i}", "u", f"{_MARKER} {_AMOUNT}"),
                    )
                    for i in range(2)
                )
            )

    responses = asyncio.run(scenario())
    rows = _rows(tmp_path)
    assert len({row["trace_id"] for row in rows}) == 2
    for response in responses:
        assert response.status_code == 200
        (outcome,) = [
            chunk["data"] for chunk in events(response.text) if chunk["type"] == "data-turn-outcome"
        ]
        turn = [row for row in rows if "att_" + row["trace_id"] == outcome["attempt_id"]]
        stages = [row["stage"] for row in turn]
        assert set(stages) == {
            "request",
            "first_event",
            "invoke_agent",
            "chat",
            "execute_tool",
            "validation",
            "presentation",
            "partial_failure",
            "recovered",
            "save",
            "terminal",
        }
        assert stages.count("terminal") == stages.count("first_event") == 1
        assert stages.count("chat") == 3
        assert all(row["duration_ms"] >= 0 for row in turn)
        attempts = [row for row in turn if row["stage"] == "execute_tool"]
        assert [row["tool"] for row in attempts] == ["read_portfolio", "read_portfolio"]
        assert [row.get("error_code") for row in attempts] == ["validation_failed", None]
        assert turn[-1]["outcome"] == outcome["outcome"] == "answered"
        assert turn[-1]["model"] == OPENAI_ASTRA_MODEL
        assert turn[-1]["reasoning"] == "high"


def test_unverified_answer_rewrite_keeps_one_attempt_id(tmp_path):
    replies = iter([f"Your balance is £{_AMOUNT}.", "I cannot verify your balance."])

    async def stream(messages, info):
        yield next(replies)

    app, service = make_app(tmp_path, stream)
    service.deps_for_run = lambda page, tz: SimpleNamespace(turn_state=TurnState())

    async def scenario():
        async with _client(app, service, tmp_path) as client:
            response = await client.post(
                "/v1/assistant/chat", json=user_turn("chat", "u", "Balance?")
            )
            saved = (await client.get("/v1/assistant/conversations/chat")).json()["messages"]
            return events(response.text), saved[-1]["parts"]

    live, stored = asyncio.run(scenario())
    rows = _rows(tmp_path)
    assert sum(row["stage"] == "chat" for row in rows) == 2
    assert any(row.get("error_code") == "validation_failed" for row in rows)
    (terminal,) = [row for row in rows if row["stage"] == "terminal"]
    assert {row["trace_id"] for row in rows} == {terminal["trace_id"]}
    for parts in (live, stored):
        for kind in ("data-maxai-block", "data-turn-outcome"):
            assert {part["data"]["attempt_id"] for part in parts if part["type"] == kind} == {
                "att_" + terminal["trace_id"]
            }


@pytest.mark.parametrize(
    "failure,code",
    [
        ("model", "provider_auth_failed"),
        ("save", "save_failed"),
        ("bind", "assistant_disabled"),
        ("bind", "assistant_reasoning_invalid"),
        ("bind", "conversation_id_invalid"),
        ("bind", "provider_runtime_unavailable"),
        ("timeout", "assistant_first_event_timeout"),
    ],
)
def test_failed_chat_has_one_terminal_even_after_headers(tmp_path, monkeypatch, failure, code):
    async def stream(messages, info):
        if failure == "model":
            raise ModelHTTPError(401, _MARKER, {"nested": [{"body": _MARKER, "amount": _AMOUNT}]})
        if failure == "timeout":
            await asyncio.sleep(1)
        yield "Normal reply."

    async def bind(target):
        if failure == "bind":
            raise AssistantUnavailable(code, 403)
        return BoundModel(FunctionModel(stream_function=stream, model_name=_MARKER), {})

    async def fail_save(*args, **kwargs):
        raise OSError(f"{_MARKER} {_AMOUNT}")

    app, service = make_app(tmp_path, stream, bind=bind)
    if failure == "save":
        monkeypatch.setattr(service.store, "save", fail_save)
    if failure == "timeout":
        monkeypatch.setattr("trading_max_api.agent.service.FIRST_EVENT_TIMEOUT_SECONDS", 0.02)

    async def scenario():
        async with _client(app, service, tmp_path) as client:
            response = await client.post("/v1/assistant/chat", json=user_turn("chat", "u", _MARKER))
            assert response.status_code == (403 if failure == "bind" else 200)

    asyncio.run(scenario())
    rows = _rows(tmp_path)
    assert len({row["trace_id"] for row in rows}) == 1
    (terminal,) = [row for row in rows if row["stage"] == "terminal"]
    assert terminal["outcome"] == ("interrupted" if failure == "timeout" else "failed")
    assert terminal["error_code"] == code
    assert terminal["model"] == "other"


def test_close_before_consumption_finishes_exactly_once(tmp_path):
    from starlette.requests import Request

    async def stream(messages, info):
        yield "Never sent."

    _, service = make_app(tmp_path, stream)

    async def receive():
        return {
            "type": "http.request",
            "body": json.dumps(user_turn("chat", "u", _MARKER)).encode(),
        }

    async def scenario():
        async with tracing.chat_tracing(tmp_path) as instrumentation:
            service.instrumentation = instrumentation
            request = Request(
                {"type": "http", "headers": [(b"content-type", b"application/json")]}, receive
            )
            response = await service.chat(request)
            await response.body_iterator.aclose()
            await response.body_iterator.aclose()

    asyncio.run(scenario())
    rows = _rows(tmp_path)
    assert [row["stage"] for row in rows] == ["request", "terminal"]
    assert rows[-1]["outcome"] == "interrupted"


def test_failed_export_runs_off_request_thread_and_keeps_answer(tmp_path, monkeypatch):
    import threading

    results = []
    original = tracing.ChatExporter.export
    caller = threading.get_ident()

    def export(exporter, spans):
        status = original(exporter, spans)
        results.append((threading.get_ident() != caller, status))

    monkeypatch.setattr(tracing.ChatExporter, "export", export)
    (tmp_path / "logs").write_text("Not a directory")

    async def stream(messages, info):
        yield "Reply."

    app, service = make_app(tmp_path, stream)

    async def scenario():
        async with _client(app, service, tmp_path) as client:
            response = await client.post("/v1/assistant/chat", json=user_turn("chat", "u", "hello"))
            assert response.status_code == 200
            assert "Reply." in response.text

    asyncio.run(scenario())
    assert results and all(item == (True, tracing.SpanExportResult.FAILURE) for item in results)


def test_expiry_and_size_cap_remove_oldest_segments_first(tmp_path, monkeypatch):
    exporter = tracing.ChatExporter(tmp_path)
    exporter.directory.mkdir(parents=True)
    now = time.time()
    segments = [
        exporter.directory / f"{tracing._hour(now - hours * 3600)}-{index:04}.jsonl"
        for index, hours in enumerate([168, 167, 0, 0])
    ]
    for path in segments:
        path.write_bytes(b"{}\n")
    exporter.prune()
    assert [p.exists() for p in segments] == [False, True, True, True]
    monkeypatch.setattr(tracing, "_MAX_BYTES", 6)
    exporter.prune()
    assert [p.exists() for p in segments] == [False, False, True, True]
