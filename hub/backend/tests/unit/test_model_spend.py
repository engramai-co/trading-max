"""Synthetic Hub billing and incident examples."""

import asyncio
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from time import monotonic
from unittest.mock import Mock

import httpx2
import pytest
from pydantic_ai.messages import ModelRequest, UserPromptPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.providers.openai_codex import OpenAICodexCredentials, OpenAICodexCredentialSource
from pydantic_ai.usage import RequestUsage
from trading_max.diagnostics import DiagnosticsStore, RuleEvaluationResult
from trading_max.diagnostics.rules import read_model_limit_events
from trading_max.infrastructure.sqlite import SqliteDatabase
from trading_max.llm import REMOTE_BASE_URLS, ModelConnection, ProviderError, build_model, spend
from trading_max.llm import model as llm_model
from trading_max.llm.completion import request_completion
from trading_max.llm.spend import (
    CENT,
    CIRCUIT_OPEN_SECONDS,
    CIRCUIT_WINDOW_SECONDS,
    RATE_WINDOW_SECONDS,
    TURN_TTL_SECONDS,
    Attempt,
    SpendError,
    acquire_turn,
    release_turn,
)

BODY = b'{"max_output_tokens":10000}' + b" " * 10000


class _StaticCodex(OpenAICodexCredentialSource):
    async def load(self) -> OpenAICodexCredentials:
        return OpenAICodexCredentials(
            access_token="synthetic-access",
            refresh_token="synthetic-refresh",
            account_id="synthetic-account",
        )

    async def save(self, _credentials: OpenAICodexCredentials) -> None:
        pytest.fail("synthetic codex credentials must not refresh")


def _conn(
    db: SqliteDatabase, provider: str = "openai", model: str = "gpt-6-luna"
) -> ModelConnection:
    codex = provider == "openai-codex"
    return ModelConnection(
        provider=provider,
        model=model,
        base_url=REMOTE_BASE_URLS[provider],
        api_key=None if codex else "synthetic-secret",
        codex_credentials=_StaticCodex() if codex else None,
        database=db,
    )


def _sse_ok(model: str = "gpt-6-luna", text: str = "OK") -> bytes:
    events = [
        {
            "type": "response.created",
            "response": {
                "id": "resp_1",
                "object": "response",
                "created_at": 1,
                "status": "in_progress",
                "model": model,
                "output": [],
                "incomplete_details": None,
            },
            "sequence_number": 0,
        },
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "status": "in_progress",
                "content": [],
            },
            "sequence_number": 1,
        },
        {
            "type": "response.content_part.added",
            "item_id": "msg_1",
            "output_index": 0,
            "content_index": 0,
            "part": {"type": "output_text", "text": "", "annotations": []},
            "sequence_number": 2,
        },
        {
            "type": "response.output_text.delta",
            "item_id": "msg_1",
            "output_index": 0,
            "content_index": 0,
            "delta": text,
            "sequence_number": 3,
        },
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            },
            "sequence_number": 4,
        },
        {
            "type": "response.completed",
            "response": {
                "id": "resp_1",
                "object": "response",
                "created_at": 1,
                "status": "completed",
                "model": model,
                "output": [
                    {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": text, "annotations": []}],
                    }
                ],
                "incomplete_details": None,
                "usage": {
                    "input_tokens": 12,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 6,
                    "output_tokens_details": {"reasoning_tokens": 0},
                    "total_tokens": 18,
                },
            },
            "sequence_number": 5,
        },
    ]
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


def _install_clock(monkeypatch, start: datetime) -> list[datetime]:
    now = [start]
    clock = Mock()
    clock.now.side_effect = lambda zone: now[0].astimezone(zone)
    monkeypatch.setattr(spend, "datetime", clock)
    return now


def test_single_reservation_across_connections(tmp_path):
    stores = [SqliteDatabase(tmp_path / "trading_max.db") for _ in range(2)]
    with stores[0].transaction() as db:
        db.execute("UPDATE llm_route_policy SET daily_limit_cents=15")
    ready = Barrier(2)

    def dispatch(database):
        attempt = Attempt(database, "openai", "gpt-6.2-sol")
        ready.wait()
        attempt.reserve(BODY)
        return attempt

    with ThreadPoolExecutor(2) as pool:
        attempts = list(pool.map(dispatch, stores))
    accepted, blocked = sorted(attempts, key=lambda a: a.request_id is None)
    assert accepted.request_id is not None
    assert blocked.request_id is None and str(blocked.refusal) == "model_daily_limit"
    accepted.settle(RequestUsage(input_tokens=10_000, output_tokens=1000))
    accepted.settle(RequestUsage(input_tokens=1, output_tokens=1))
    with stores[0].read() as db:
        assert db.execute("SELECT cost_nano_usd FROM model_requests").fetchone()[0] == 3 * CENT
    after = Attempt(stores[1], "openai", "gpt-6.2-sol")
    after.reserve(b'{"max_output_tokens":10000}')
    assert after.request_id is not None
    for database in stores:
        database.close()


def test_utc_rollover_and_restart(monkeypatch, tmp_path):
    now = datetime(2026, 12, 30, 23, 59, tzinfo=UTC)

    clock = Mock()
    clock.now.side_effect = lambda zone: now.astimezone(zone)
    monkeypatch.setattr(spend, "datetime", clock)
    path = tmp_path / "trading_max.db"
    database = SqliteDatabase(path)
    with database.transaction() as db:
        db.execute("UPDATE llm_route_policy SET daily_limit_cents=13,monthly_limit_cents=16")

    def dispatch():
        attempt = Attempt(database, "openai", "gpt-6.2-sol")
        attempt.reserve(BODY)
        return attempt

    first = dispatch()
    clock.now.assert_called_with(UTC)
    now += timedelta(minutes=2)
    first.settle(RequestUsage(input_tokens=10000, output_tokens=1000))
    assert dispatch().request_id is not None
    database.close()
    database = SqliteDatabase(path)
    assert str(dispatch().refusal) == "model_monthly_limit"
    assert str(dispatch().refusal) == "model_monthly_limit"
    now += timedelta(days=1)
    assert dispatch().request_id is not None
    events = read_model_limit_events(database, now - timedelta(days=2), monotonic() + 5)
    assert len(events) == 1
    diagnostics = DiagnosticsStore(tmp_path)
    for _ in range(2):
        diagnostics.reconcile_rules(
            rule_results={"assistant": RuleEvaluationResult(point_in_time=events)}, now=now
        )
    assert [(i.issue_code, i.subject) for i in diagnostics.read_issues().issues] == [
        ("model_spend_limit", "model:monthly")
    ]
    diagnostics.close()
    database.close()


def test_cross_process_concurrency_multi_request_turn_and_crash_expiry(monkeypatch, tmp_path):
    path = tmp_path / "trading_max.db"
    stores = [SqliteDatabase(path) for _ in range(3)]
    ready = Barrier(3)

    def grab(database):
        ready.wait()
        try:
            return acquire_turn(database, "openai"), None
        except SpendError as exc:
            return None, str(exc)

    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(grab, stores))
    acquired = [tid for tid, err in results if tid is not None]
    rejected = [err for tid, err in results if err is not None]
    assert len(acquired) == 2
    assert rejected == ["model_concurrency_limit"]
    for tid in acquired:
        release_turn(stores[0], tid)

    child = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-c",
            "import sys, time; from pathlib import Path; "
            "from trading_max.infrastructure.sqlite import SqliteDatabase; "
            "from trading_max.llm.spend import acquire_turn; "
            "db = SqliteDatabase(Path(sys.argv[1])); "
            "acquire_turn(db, 'openai'); "
            "print('READY', flush=True); "
            "time.sleep(60)",
            str(path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "READY"
        parent_turn = acquire_turn(stores[0], "openai")
        with pytest.raises(SpendError, match="model_concurrency_limit"):
            acquire_turn(stores[1], "openai")
        release_turn(stores[0], parent_turn)
    finally:
        child.kill()
        child.wait(timeout=5)

    now = _install_clock(monkeypatch, datetime.now(UTC) + timedelta(seconds=1))
    second_crash = acquire_turn(stores[0], "openai")
    assert second_crash is not None
    with pytest.raises(SpendError, match="model_concurrency_limit"):
        acquire_turn(stores[1], "openai")
    now[0] += timedelta(seconds=TURN_TTL_SECONDS + 5)

    calls = 0

    def handler(_request):
        nonlocal calls
        calls += 1
        return httpx2.Response(
            200, content=_sse_ok(), headers={"content-type": "text/event-stream"}
        )

    monkeypatch.setattr(llm_model, "_base_transport", lambda: httpx2.MockTransport(handler))

    async def multi_request_turn():
        model = build_model(_conn(stores[0]), max_retries=0)
        messages = [ModelRequest(parts=[UserPromptPart("Synthetic")])]
        async with model:
            for _ in range(8):
                async with model.request_stream(
                    messages, {"max_tokens": 32}, ModelRequestParameters()
                ) as stream:
                    async for _ in stream:
                        pass

    asyncio.run(multi_request_turn())
    assert calls == 8
    with stores[0].read() as db:
        rows = db.execute("SELECT finished_at FROM model_turns").fetchall()
        assert len(rows) == 1 and rows[0][0] is not None
    for store in stores:
        store.close()


def test_six_turns_per_minute_and_subscription_route_limits(monkeypatch, tmp_path):
    now = _install_clock(monkeypatch, datetime(2026, 12, 17, 12, 0, tzinfo=UTC))
    db = SqliteDatabase(tmp_path / "trading_max.db")
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx2.Response(
            200, content=_sse_ok(), headers={"content-type": "text/event-stream"}
        )

    monkeypatch.setattr(llm_model, "_base_transport", lambda: httpx2.MockTransport(handler))
    messages = [{"role": "user", "content": "Synthetic"}]
    for idx in range(6):
        provider = "openai-codex" if idx % 2 else "openai"
        asyncio.run(request_completion(_conn(db, provider), messages=messages, max_tokens=32))
        now[0] += timedelta(seconds=5)
    assert len(calls) == 6

    with pytest.raises(ProviderError, match="model_rate_limit"):
        asyncio.run(request_completion(_conn(db, "openai-codex"), messages=messages, max_tokens=32))
    assert len(calls) == 6

    now[0] += timedelta(seconds=RATE_WINDOW_SECONDS)
    held = [acquire_turn(db, "openai-codex") for _ in range(2)]
    with pytest.raises(ProviderError, match="model_concurrency_limit"):
        asyncio.run(request_completion(_conn(db, "openai-codex"), messages=messages, max_tokens=32))
    assert len(calls) == 6
    for tid in held:
        release_turn(db, tid)

    asyncio.run(request_completion(_conn(db, "openai-codex"), messages=messages, max_tokens=32))
    assert len(calls) == 7
    db.close()


def test_circuit_breaker_open_probe_recovery_and_window(monkeypatch, tmp_path):
    now = _install_clock(monkeypatch, datetime(2026, 12, 17, 12, 0, tzinfo=UTC))
    path = tmp_path / "trading_max.db"
    api_db, worker_db = SqliteDatabase(path), SqliteDatabase(path)
    script: list[object] = [
        httpx2.Response(429, headers={"retry-after": "0"}),
        httpx2.Response(401, json={"error": {"message": "bad key"}}),
        httpx2.Response(503, headers={"retry-after": "0"}),
        httpx2.ConnectError("synthetic down"),
    ]
    calls = []

    def handler(request):
        calls.append(request.url.host)
        item = script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(llm_model, "_base_transport", lambda: httpx2.MockTransport(handler))
    messages = [{"role": "user", "content": "Synthetic"}]

    for expected_code in (
        "provider_rate_limited",
        "provider_auth_failed",
        "provider_unavailable",
        "provider_unavailable",
    ):
        with pytest.raises(ProviderError, match=expected_code):
            asyncio.run(
                request_completion(
                    _conn(api_db, "openai"), messages=messages, max_tokens=32, max_retries=0
                )
            )
        now[0] += timedelta(seconds=10)
    assert len(calls) == 4
    with api_db.read() as conn:
        assert conn.execute("SELECT count(*) FROM model_requests").fetchone()[0] == 3

    with api_db.read() as conn:
        turns_before = conn.execute("SELECT count(*) FROM model_turns").fetchone()[0]
    with pytest.raises(ProviderError, match="provider_circuit_open"):
        asyncio.run(
            request_completion(_conn(worker_db, "openai"), messages=messages, max_tokens=32)
        )
    assert len(calls) == 4
    with api_db.read() as conn:
        assert conn.execute("SELECT count(*) FROM model_turns").fetchone()[0] == turns_before

    script.append(
        httpx2.Response(200, content=_sse_ok(), headers={"content-type": "text/event-stream"})
    )
    asyncio.run(
        request_completion(_conn(worker_db, "openai-codex"), messages=messages, max_tokens=32)
    )
    assert len(calls) == 5

    now[0] += timedelta(seconds=CIRCUIT_OPEN_SECONDS + 1)
    probe_barrier = Barrier(2)
    probe_calls = []

    def probe_handler(request):
        probe_calls.append(request.url.host)
        return httpx2.Response(503, headers={"retry-after": "0"})

    monkeypatch.setattr(llm_model, "_base_transport", lambda: httpx2.MockTransport(probe_handler))

    def race_probe(database):
        attempt = Attempt(database, "openai", "gpt-6-luna")
        probe_barrier.wait()
        attempt.reserve(b'{"max_output_tokens":32}')
        return attempt

    with ThreadPoolExecutor(2) as pool:
        attempts = list(pool.map(race_probe, (api_db, worker_db)))
    winners = [a for a in attempts if a.probe]
    losers = [a for a in attempts if a.refusal is not None]
    assert len(winners) == 1 and len(losers) == 1
    assert str(losers[0].refusal) == "provider_circuit_open"
    winners[0].finish(rejected=True, transient=False)

    with pytest.raises(ProviderError, match="provider_unavailable"):
        asyncio.run(
            request_completion(
                _conn(api_db, "openai"), messages=messages, max_tokens=32, max_retries=1
            )
        )
    assert len(probe_calls) == 1

    with pytest.raises(ProviderError, match="provider_circuit_open"):
        asyncio.run(
            request_completion(_conn(worker_db, "openai"), messages=messages, max_tokens=32)
        )
    assert len(probe_calls) == 1

    now[0] += timedelta(seconds=CIRCUIT_OPEN_SECONDS + 1)
    script = [
        httpx2.Response(200, content=_sse_ok(), headers={"content-type": "text/event-stream"}),
        httpx2.Response(200, content=_sse_ok(), headers={"content-type": "text/event-stream"}),
        httpx2.Response(503, headers={"retry-after": "0"}),
        httpx2.Response(503, headers={"retry-after": "0"}),
        httpx2.Response(503, headers={"retry-after": "0"}),
    ]
    monkeypatch.setattr(llm_model, "_base_transport", lambda: httpx2.MockTransport(handler))
    asyncio.run(request_completion(_conn(worker_db, "openai"), messages=messages, max_tokens=32))
    asyncio.run(request_completion(_conn(api_db, "openai"), messages=messages, max_tokens=32))
    for _ in range(2):
        with pytest.raises(ProviderError, match="provider_unavailable"):
            asyncio.run(
                request_completion(
                    _conn(api_db, "openai"), messages=messages, max_tokens=32, max_retries=0
                )
            )
        now[0] += timedelta(seconds=10)
    now[0] += timedelta(seconds=CIRCUIT_WINDOW_SECONDS + 5)
    with pytest.raises(ProviderError, match="provider_unavailable"):
        asyncio.run(
            request_completion(
                _conn(api_db, "openai"), messages=messages, max_tokens=32, max_retries=0
            )
        )
    with api_db.read() as conn:
        assert (
            conn.execute(
                "SELECT open_until FROM model_circuits WHERE provider='openai'"
            ).fetchone()[0]
            is None
        )
    api_db.close()
    worker_db.close()


def test_pre_stream_retry_once_and_no_replay_after_stream_opens(monkeypatch, tmp_path):
    now = _install_clock(monkeypatch, datetime(2026, 12, 17, 13, 0, tzinfo=UTC))
    db = SqliteDatabase(tmp_path / "trading_max.db")
    messages = [{"role": "user", "content": "Synthetic"}]

    responses = [
        httpx2.Response(503, headers={"retry-after": "0.01"}),
        httpx2.Response(200, content=_sse_ok(), headers={"content-type": "text/event-stream"}),
    ]
    calls = 0

    def handler(_request):
        nonlocal calls
        calls += 1
        return responses.pop(0)

    monkeypatch.setattr(llm_model, "_base_transport", lambda: httpx2.MockTransport(handler))
    asyncio.run(request_completion(_conn(db, "openai"), messages=messages, max_tokens=32))
    assert calls == 2

    now[0] += timedelta(seconds=CIRCUIT_WINDOW_SECONDS + 5)
    calls = 0
    responses = [
        httpx2.Response(503, headers={"retry-after": "0.01"}),
        httpx2.Response(503, headers={"retry-after": "0.01"}),
        httpx2.Response(200, content=_sse_ok(), headers={"content-type": "text/event-stream"}),
    ]
    with pytest.raises(ProviderError, match="provider_unavailable"):
        asyncio.run(
            request_completion(_conn(db, "openai"), messages=messages, max_tokens=32, max_retries=4)
        )
    assert calls == 2

    now[0] += timedelta(seconds=CIRCUIT_WINDOW_SECONDS + 5)
    stream_calls = 0

    class _FailingStream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"response.created","response":{"id":"r1","object":"response","created_at":1,"status":"in_progress","model":"gpt-6-luna","output":[]},"sequence_number":0}\n\n'
            raise httpx2.ReadError("synthetic mid-stream drop")

        async def aclose(self):
            return None

    def mid_stream_drop(_request):
        nonlocal stream_calls
        stream_calls += 1
        return httpx2.Response(
            200, stream=_FailingStream(), headers={"content-type": "text/event-stream"}
        )

    monkeypatch.setattr(llm_model, "_base_transport", lambda: httpx2.MockTransport(mid_stream_drop))
    with pytest.raises(ProviderError, match="provider_unavailable"):
        asyncio.run(request_completion(_conn(db, "openai"), messages=messages, max_tokens=32))
    assert stream_calls == 1
    db.close()


def test_synthetic_stress_concurrency_rate_limit_and_circuit_recovery(monkeypatch, tmp_path):
    now = _install_clock(monkeypatch, datetime(2026, 12, 17, 14, 0, tzinfo=UTC))
    path = tmp_path / "trading_max.db"
    stores = [SqliteDatabase(path) for _ in range(4)]
    barrier = Barrier(4)

    def storm(database):
        barrier.wait()
        try:
            return acquire_turn(database, "openai"), None
        except SpendError as exc:
            return None, str(exc)

    with ThreadPoolExecutor(4) as pool:
        outcomes = list(pool.map(storm, stores))
    tids = [tid for tid, _ in outcomes if tid is not None]
    errs = [err for _, err in outcomes if err is not None]
    assert len(tids) == 2 and errs == ["model_concurrency_limit"] * 2
    for tid in tids:
        release_turn(stores[0], tid)

    for _ in range(4):
        release_turn(stores[0], acquire_turn(stores[0], "openai"))
    with pytest.raises(SpendError, match="model_rate_limit"):
        acquire_turn(stores[1], "openai")

    now[0] += timedelta(seconds=RATE_WINDOW_SECONDS + 1)
    for _ in range(3):
        attempt = Attempt(stores[0], "openai", "gpt-6-luna")
        attempt.reserve(b'{"max_output_tokens":32}')
        attempt.finish(rejected=True, transient=True)
    with pytest.raises(SpendError, match="provider_circuit_open"):
        acquire_turn(stores[2], "openai")

    now[0] += timedelta(seconds=CIRCUIT_OPEN_SECONDS + 1)
    probe = Attempt(stores[3], "openai", "gpt-6-luna")
    probe.reserve(b'{"max_output_tokens":32}')
    assert probe.probe is True
    probe.finish(ok=True)
    tid = acquire_turn(stores[1], "openai")
    release_turn(stores[1], tid)
    for store in stores:
        store.close()


@pytest.mark.parametrize("provider", ["openai", "openai-codex"])
def test_mid_stream_errors_trip_circuit_and_probe_waits_for_body(monkeypatch, tmp_path, provider):
    now = _install_clock(monkeypatch, datetime(2026, 12, 17, 16, 0, tzinfo=UTC))
    db = SqliteDatabase(tmp_path / "trading_max.db")
    messages = [{"role": "user", "content": "Synthetic"}]
    created = b'data: {"type":"response.created","response":{"id":"r1","object":"response","created_at":1,"status":"in_progress","model":"gpt-6-luna","output":[]},"sequence_number":0}\n\n'
    mode = ["drop"]
    calls = 0
    seen_mid_stream_circuit = []

    class _Stream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            if mode[0] == "drop":
                yield created
                raise httpx2.ReadError("synthetic mid-stream drop")
            if mode[0] == "cancel":
                yield created
                raise asyncio.CancelledError()
            payload = _sse_ok()
            split = payload.index(b"\n\n") + 2
            yield payload[:split]
            with db.read() as conn:
                seen_mid_stream_circuit.append(
                    conn.execute(
                        "SELECT open_until, probe_until FROM model_circuits WHERE provider=?",
                        (provider,),
                    ).fetchone()
                )
            yield payload[split:]

        async def aclose(self):
            return None

    def handler(_request):
        nonlocal calls
        calls += 1
        return httpx2.Response(200, stream=_Stream(), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(llm_model, "_base_transport", lambda: httpx2.MockTransport(handler))

    for _ in range(3):
        with pytest.raises(ProviderError, match="provider_unavailable"):
            asyncio.run(request_completion(_conn(db, provider), messages=messages, max_tokens=32))
        now[0] += timedelta(seconds=5)
    assert calls == 3

    with pytest.raises(ProviderError, match="provider_circuit_open"):
        asyncio.run(request_completion(_conn(db, provider), messages=messages, max_tokens=32))
    assert calls == 3

    now[0] += timedelta(seconds=CIRCUIT_OPEN_SECONDS + 1)
    with pytest.raises(ProviderError, match="provider_unavailable"):
        asyncio.run(request_completion(_conn(db, provider), messages=messages, max_tokens=32))
    assert calls == 4
    with db.read() as conn:
        row = conn.execute(
            "SELECT open_until, probe_until FROM model_circuits WHERE provider=?", (provider,)
        ).fetchone()
        assert row is not None and row[0] > now[0].timestamp() and row[1] is None

    with pytest.raises(ProviderError, match="provider_circuit_open"):
        asyncio.run(request_completion(_conn(db, provider), messages=messages, max_tokens=32))
    assert calls == 4

    now[0] += timedelta(seconds=CIRCUIT_OPEN_SECONDS + 1)
    mode[0] = "cancel"
    with db.read() as conn:
        fails_before = json.loads(
            conn.execute(
                "SELECT failures_json FROM model_circuits WHERE provider=?", (provider,)
            ).fetchone()[0]
        )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(request_completion(_conn(db, provider), messages=messages, max_tokens=32))
    assert calls == 5
    with db.read() as conn:
        row = conn.execute(
            "SELECT failures_json, open_until, probe_until FROM model_circuits WHERE provider=?",
            (provider,),
        ).fetchone()
        assert row is not None
        assert json.loads(row[0]) == fails_before
        assert row[1] is not None and row[2] is None

    mode[0] = "ok"
    result = asyncio.run(request_completion(_conn(db, provider), messages=messages, max_tokens=32))
    assert result["text"] == "OK"
    assert calls == 6
    assert seen_mid_stream_circuit and seen_mid_stream_circuit[0] is not None
    assert seen_mid_stream_circuit[0][1] is not None
    with db.read() as conn:
        assert (
            conn.execute("SELECT 1 FROM model_circuits WHERE provider=?", (provider,)).fetchone()
            is None
        )

    mode[0] = "cancel"
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(request_completion(_conn(db, provider), messages=messages, max_tokens=32))
    with db.read() as conn:
        assert (
            conn.execute("SELECT 1 FROM model_circuits WHERE provider=?", (provider,)).fetchone()
            is None
        )
    db.close()


def test_half_open_probe_never_retries_and_transaction_count_stays_bounded(monkeypatch, tmp_path):
    now = _install_clock(monkeypatch, datetime(2026, 12, 17, 17, 0, tzinfo=UTC))
    db = SqliteDatabase(tmp_path / "trading_max.db")
    messages = [{"role": "user", "content": "Synthetic"}]

    for _ in range(3):
        attempt = Attempt(db, "openai", "gpt-6-luna")
        attempt.reserve(b'{"max_output_tokens":32}')
        attempt.finish(rejected=True, transient=True)
    now[0] += timedelta(seconds=CIRCUIT_OPEN_SECONDS + 1)

    probe_calls = 0

    def conflict_handler(_request):
        nonlocal probe_calls
        probe_calls += 1
        return httpx2.Response(409, headers={"retry-after": "0"})

    monkeypatch.setattr(
        llm_model, "_base_transport", lambda: httpx2.MockTransport(conflict_handler)
    )
    with pytest.raises(ProviderError, match="provider_model_rejected"):
        asyncio.run(
            request_completion(_conn(db, "openai"), messages=messages, max_tokens=32, max_retries=1)
        )
    assert probe_calls == 1
    with db.read() as conn:
        row = conn.execute(
            "SELECT open_until, probe_until FROM model_circuits WHERE provider='openai'"
        ).fetchone()
        assert row is not None and row[1] is None

    with db.transaction(immediate=True) as conn:
        conn.execute("DELETE FROM model_circuits")
        conn.execute("DELETE FROM model_turns")

    class _OkStream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield _sse_ok()

        async def aclose(self):
            return None

    monkeypatch.setattr(
        llm_model,
        "_base_transport",
        lambda: httpx2.MockTransport(
            lambda _req: httpx2.Response(
                200, stream=_OkStream(), headers={"content-type": "text/event-stream"}
            )
        ),
    )

    sql_log: list[str] = []
    db.connection.set_trace_callback(sql_log.append)
    try:
        asyncio.run(request_completion(_conn(db, "openai"), messages=messages, max_tokens=32))
    finally:
        db.connection.set_trace_callback(None)

    begin_immediates = [s for s in sql_log if s.strip().upper() == "BEGIN IMMEDIATE"]
    assert len(begin_immediates) == 3
    first_tx_start = sql_log.index(begin_immediates[0])
    first_tx_end = next(
        i for i in range(first_tx_start + 1, len(sql_log)) if sql_log[i].strip().upper() == "COMMIT"
    )
    circuit_selects = [
        s
        for s in sql_log[first_tx_start:first_tx_end]
        if "SELECT" in s.upper() and "model_circuits" in s
    ]
    assert len(circuit_selects) == 1

    sql_log.clear()
    db.connection.set_trace_callback(sql_log.append)

    async def two_requests():
        model = build_model(_conn(db, "openai"), max_retries=0)
        req = [ModelRequest(parts=[UserPromptPart("Synthetic")])]
        async with model:
            for _ in range(2):
                async with model.request_stream(
                    req, {"max_tokens": 32}, ModelRequestParameters()
                ) as stream:
                    async for _ in stream:
                        pass

    try:
        asyncio.run(two_requests())
    finally:
        db.connection.set_trace_callback(None)
    assert sum(1 for s in sql_log if s.strip().upper() == "BEGIN IMMEDIATE") == 5
    db.close()
