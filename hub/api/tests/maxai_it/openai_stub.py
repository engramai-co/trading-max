"""Minimal loopback OpenAI-compatible HTTP/1.1 streaming stub for Layer 2 tests."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any

from .scripted_model import Gate


@dataclass(frozen=True, slots=True)
class CapturedStubRequest:
    """One inbound HTTP request captured by the loopback OpenAI stub."""

    index: int
    method: str
    path: str
    headers: dict[str, str]
    raw_body: bytes
    json_body: dict[str, Any]
    received_at: float


@dataclass(frozen=True, slots=True)
class StubToolCall:
    """One function tool call emitted over the OpenAI Chat Completions stream."""

    name: str
    args: dict[str, Any] | str = field(default_factory=dict)
    tool_call_id: str | None = None

    def encoded_args(self) -> str:
        if isinstance(self.args, str):
            return self.args
        return json.dumps(self.args, ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class StubTextStream:
    """Stream OpenAI text delta chunks with optional gating or premature truncation."""

    chunks: tuple[str, ...]
    gate: Gate | None = None
    gate_after_index: int = 1
    model: str = "synthetic-local-model"
    finish_reason: str | None = "stop"
    send_done: bool = True
    abrupt_close_after: int | None = None
    usage: dict[str, int] | None = None
    reasoning_content: str | None = None


@dataclass(frozen=True, slots=True)
class StubToolCallsStream:
    """Stream one or more OpenAI tool_calls deltas and finish with finish_reason=tool_calls."""

    calls: tuple[StubToolCall, ...]
    gate: Gate | None = None
    model: str = "synthetic-local-model"


@dataclass(frozen=True, slots=True)
class StubHttpError:
    """Return an HTTP error status (for example 429 with Retry-After) before streaming."""

    status_code: int
    body: dict[str, Any] | str
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class StubDynamicResponse:
    """Choose the next stub HTTP response dynamically from the captured outbound request."""

    handler: Callable[[CapturedStubRequest], StubResponse]


StubResponse = StubTextStream | StubToolCallsStream | StubHttpError | StubDynamicResponse


async def _read_http_request(
    reader: asyncio.StreamReader,
) -> tuple[str, str, dict[str, str], bytes] | None:
    try:
        header_bytes = await reader.readuntil(b"\r\n\r\n")
    except (asyncio.IncompleteReadError, ConnectionResetError):
        return None
    header_text = header_bytes.decode("latin-1")
    lines = header_text.split("\r\n")
    request_line = lines[0].split(" ")
    if len(request_line) < 2:
        return None
    method, path = request_line[0], request_line[1]
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        headers[key.strip().lower()] = value.strip()

    body = b""
    transfer_encoding = headers.get("transfer-encoding", "").lower()
    if "chunked" in transfer_encoding:
        parts: list[bytes] = []
        while True:
            size_line = await reader.readuntil(b"\r\n")
            size_token = size_line.split(b";", 1)[0].strip()
            size = int(size_token, 16)
            if size == 0:
                await reader.readuntil(b"\r\n")
                break
            chunk = await reader.readexactly(size)
            await reader.readexactly(2)
            parts.append(chunk)
        body = b"".join(parts)
    elif "content-length" in headers:
        length = int(headers["content-length"])
        if length > 0:
            body = await reader.readexactly(length)
    return method, path, headers, body


def _chunked_frame(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n"


def _sse_json_frame(payload: dict[str, Any]) -> bytes:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return _chunked_frame(b"data: " + encoded + b"\n\n")


def _sse_done_frame() -> bytes:
    return _chunked_frame(b"data: [DONE]\n\n")


def _http_reason(status_code: int) -> str:
    try:
        return HTTPStatus(status_code).phrase
    except ValueError:
        return "Status"


class LocalOpenAIStub:
    """Loopback HTTP/1.1 server speaking the OpenAI Chat Completions streaming protocol."""

    def __init__(self, responses: Sequence[StubResponse] = ()) -> None:
        self._responses: deque[StubResponse] = deque(responses)
        self.requests: list[CapturedStubRequest] = []
        self.sent_text_chunks: list[tuple[int, str]] = []
        self.client_disconnected = asyncio.Event()
        self.aborted_at_gate = 0
        self._server: asyncio.Server | None = None
        self._port: int | None = None
        self._active_handlers: set[asyncio.Task[None]] = set()

    @property
    def port(self) -> int:
        if self._port is None:
            raise RuntimeError("LocalOpenAIStub has not been started")
        return self._port

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def enqueue(self, *responses: StubResponse) -> None:
        self._responses.extend(responses)

    def set_responses(self, *responses: StubResponse) -> None:
        self._responses = deque(responses)

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_connection,
            host="127.0.0.1",
            port=0,
        )
        sockets = self._server.sockets
        if not sockets:
            raise RuntimeError("LocalOpenAIStub failed to bind a loopback socket")
        self._port = int(sockets[0].getsockname()[1])

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in list(self._active_handlers):
            task.cancel()
        if self._active_handlers:
            await asyncio.gather(*self._active_handlers, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()
            self._server = None

    async def __aenter__(self) -> LocalOpenAIStub:
        await self.start()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    async def _pause_with_disconnect_watch(self, gate: Gate, reader: asyncio.StreamReader) -> bool:
        gate.reached.set()
        release_task = asyncio.create_task(gate.release.wait())
        eof_task = asyncio.create_task(reader.read(1))
        try:
            done, pending = await asyncio.wait(
                {release_task, eof_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if eof_task in done and release_task not in done:
                gate.cancelled = True
                self.aborted_at_gate += 1
                self.client_disconnected.set()
                return False
            gate.continued = True
            return True
        except asyncio.CancelledError:
            gate.cancelled = True
            for task in (release_task, eof_task):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            raise

    async def _write_sse_headers(self, writer: asyncio.StreamWriter) -> None:
        headers = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/event-stream; charset=utf-8\r\n"
            "Cache-Control: no-cache\r\n"
            "Transfer-Encoding: chunked\r\n"
            "Connection: close\r\n"
            "\r\n"
        ).encode("ascii")
        writer.write(headers)
        await writer.drain()

    async def _write_http_error(self, writer: asyncio.StreamWriter, spec: StubHttpError) -> None:
        if isinstance(spec.body, dict):
            payload = json.dumps(spec.body, ensure_ascii=False).encode("utf-8")
            content_type = "application/json"
        else:
            payload = spec.body.encode("utf-8")
            content_type = "text/plain; charset=utf-8"
        extra_headers = "".join(f"{key}: {value}\r\n" for key, value in spec.headers.items())
        head = (
            f"HTTP/1.1 {spec.status_code} {_http_reason(spec.status_code)}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(payload)}\r\n"
            f"Connection: close\r\n"
            f"{extra_headers}"
            "\r\n"
        ).encode("ascii")
        writer.write(head + payload)
        await writer.drain()

    async def _write_text_stream(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        spec: StubTextStream,
        request_index: int,
    ) -> None:
        await self._write_sse_headers(writer)
        completion_id = f"chatcmpl-synth-{request_index + 1}"
        usage_payload = (
            dict(spec.usage)
            if spec.usage is not None
            else {
                "prompt_tokens": 16,
                "completion_tokens": max(1, len(spec.chunks)),
                "total_tokens": 16 + max(1, len(spec.chunks)),
            }
        )
        last_sent_index = (
            min(len(spec.chunks), spec.abrupt_close_after) - 1
            if spec.abrupt_close_after is not None
            else len(spec.chunks) - 1
        )
        for idx, chunk in enumerate(spec.chunks):
            if spec.gate is not None and idx == spec.gate_after_index:
                resumed = await self._pause_with_disconnect_watch(spec.gate, reader)
                if not resumed:
                    return
            delta: dict[str, Any] = {"content": chunk}
            if idx == 0:
                delta["role"] = "assistant"
                if spec.reasoning_content:
                    delta["reasoning_content"] = spec.reasoning_content
            payload: dict[str, Any] = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": 1770138000,
                "model": spec.model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            }
            if spec.usage is not None and spec.finish_reason is None and idx == last_sent_index:
                payload["usage"] = usage_payload
            frame = _sse_json_frame(payload)
            writer.write(frame)
            await writer.drain()
            self.sent_text_chunks.append((request_index, chunk))
            if spec.abrupt_close_after is not None and (idx + 1) >= spec.abrupt_close_after:
                return

        if spec.gate is not None and spec.gate_after_index >= len(spec.chunks):
            resumed = await self._pause_with_disconnect_watch(spec.gate, reader)
            if not resumed:
                return

        if spec.finish_reason is not None:
            writer.write(
                _sse_json_frame(
                    {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": 1770138000,
                        "model": spec.model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": spec.finish_reason}],
                        "usage": usage_payload,
                    }
                )
            )
            await writer.drain()
        if spec.send_done:
            writer.write(_sse_done_frame())
            await writer.drain()
        writer.write(b"0\r\n\r\n")
        await writer.drain()

    async def _write_tool_calls_stream(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        spec: StubToolCallsStream,
        request_index: int,
    ) -> None:
        if spec.gate is not None:
            resumed = await self._pause_with_disconnect_watch(spec.gate, reader)
            if not resumed:
                return
        await self._write_sse_headers(writer)
        completion_id = f"chatcmpl-synth-tools-{request_index + 1}"
        tool_deltas = [
            {
                "index": idx,
                "id": call.tool_call_id or f"call_stub_{request_index}_{idx}",
                "type": "function",
                "function": {"name": call.name, "arguments": call.encoded_args()},
            }
            for idx, call in enumerate(spec.calls)
        ]
        writer.write(
            _sse_json_frame(
                {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": 1770138000,
                    "model": spec.model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "tool_calls": tool_deltas},
                            "finish_reason": None,
                        }
                    ],
                }
            )
        )
        await writer.drain()
        writer.write(
            _sse_json_frame(
                {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": 1770138000,
                    "model": spec.model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                }
            )
        )
        await writer.drain()
        writer.write(_sse_done_frame())
        await writer.drain()
        writer.write(b"0\r\n\r\n")
        await writer.drain()

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._active_handlers.add(task)
        try:
            parsed = await _read_http_request(reader)
            if parsed is None:
                return
            method, path, headers, raw_body = parsed
            json_body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            captured = CapturedStubRequest(
                index=len(self.requests),
                method=method,
                path=path,
                headers=headers,
                raw_body=raw_body,
                json_body=json_body,
                received_at=time.monotonic(),
            )
            self.requests.append(captured)
            if not self._responses:
                await self._write_http_error(
                    writer,
                    StubHttpError(
                        status_code=500,
                        body={"error": {"message": "stub response queue exhausted"}},
                    ),
                )
                return
            spec = self._responses.popleft()
            if isinstance(spec, StubDynamicResponse):
                spec = spec.handler(captured)
            if isinstance(spec, StubHttpError):
                await self._write_http_error(writer, spec)
            elif isinstance(spec, StubTextStream):
                await self._write_text_stream(reader, writer, spec, captured.index)
            elif isinstance(spec, StubToolCallsStream):
                await self._write_tool_calls_stream(reader, writer, spec, captured.index)
            else:
                raise TypeError(f"Unsupported stub response spec: {type(spec)!r}")
        except (BrokenPipeError, ConnectionResetError):
            self.client_disconnected.set()
        finally:
            writer.close()
            with contextlib.suppress(OSError, ConnectionResetError, BrokenPipeError):
                await writer.wait_closed()
            if task is not None:
                self._active_handlers.discard(task)
