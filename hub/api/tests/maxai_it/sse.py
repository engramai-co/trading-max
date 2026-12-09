"""Browser-faithful incremental UTF-8 Server-Sent Events reader for live MaxAI streams."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx


class StreamEndedWithoutMatch(AssertionError):
    """Raised when an SSE stream reaches EOF before a matching event arrives."""


@dataclass(frozen=True, slots=True)
class _EventItem:
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _DoneItem:
    pass


@dataclass(frozen=True, slots=True)
class _EofItem:
    pass


@dataclass(frozen=True, slots=True)
class _ErrorItem:
    error: BaseException


_QueueItem = _EventItem | _DoneItem | _EofItem | _ErrorItem


@dataclass
class LiveSSEStream:
    """Read Vercel AI SDK SSE frames incrementally, dispatching only on blank-line boundaries."""

    response: httpx.Response | None = None
    byte_iter: AsyncIterator[bytes] | None = None
    _byte_iter: AsyncIterator[bytes] = field(init=False, repr=False)
    _decoder: codecs.IncrementalDecoder = field(init=False, repr=False)
    _buffer: str = field(default="", init=False, repr=False)
    _data_lines: list[str] = field(default_factory=list, init=False, repr=False)
    _event_type: str | None = field(default=None, init=False, repr=False)
    _event_id: str | None = field(default=None, init=False, repr=False)
    _first_chunk: bool = field(default=True, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)
    _eof_delivered: bool = field(default=False, init=False, repr=False)
    _queue: asyncio.Queue[_QueueItem] = field(init=False, repr=False)
    _pump_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    events: list[dict[str, Any]] = field(default_factory=list, init=False)
    raw_lines: list[str] = field(default_factory=list, init=False)
    saw_done: bool = field(default=False, init=False)
    done_event_index: int | None = field(default=None, init=False)
    done_positions: list[int] = field(default_factory=list, init=False)
    has_unterminated_event: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        if self.byte_iter is not None:
            self._byte_iter = self.byte_iter
        elif self.response is not None:
            self._byte_iter = self.response.aiter_bytes()
        else:
            raise ValueError("LiveSSEStream requires either response or byte_iter")
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        self._queue = asyncio.Queue()

    @classmethod
    def from_byte_stream(cls, byte_iter: AsyncIterator[bytes]) -> LiveSSEStream:
        """Build a LiveSSEStream directly from an async chunk iterator for unit testing."""
        return cls(response=None, byte_iter=byte_iter)

    @property
    def done_at_end(self) -> bool:
        return self.saw_done and self.done_event_index == len(self.events)

    def _ensure_pump_started(self) -> None:
        if self._pump_task is None and not self._closed:
            self._pump_task = asyncio.create_task(self._pump())

    def _dispatch_current_event(self) -> None:
        if not self._data_lines:
            self._event_type = None
            return
        data = "\n".join(self._data_lines)
        self._data_lines.clear()
        self._event_type = None
        if data == "[DONE]":
            self._queue.put_nowait(_DoneItem())
            return
        parsed = json.loads(data)
        self._queue.put_nowait(_EventItem(parsed))

    def _process_line(self, line: str) -> None:
        self.raw_lines.append(line)
        if line == "":
            self._dispatch_current_event()
            return
        if line.startswith(":"):
            return
        colon = line.find(":")
        if colon == -1:
            field_name = line
            value = ""
        else:
            field_name = line[:colon]
            value = line[colon + 1 :]
            if value.startswith(" "):
                value = value[1:]
        if field_name == "data":
            self._data_lines.append(value)
        elif field_name == "event":
            self._event_type = value or None
        elif field_name == "id" and "\x00" not in value:
            self._event_id = value

    def _feed_text(self, text: str, *, final: bool) -> None:
        if not text and not final:
            return
        if self._first_chunk and text:
            self._first_chunk = False
            if text.startswith("\ufeff"):
                text = text[1:]
        self._buffer += text
        buf = self._buffer
        idx = 0
        length = len(buf)
        while idx < length:
            cr = buf.find("\r", idx)
            lf = buf.find("\n", idx)
            if cr != -1 and lf != -1:
                if cr < lf:
                    line_end = cr
                    next_idx = cr + 2 if cr + 1 < length and buf[cr + 1] == "\n" else cr + 1
                else:
                    line_end = lf
                    next_idx = lf + 1
            elif cr != -1:
                if cr == length - 1 and not final:
                    break
                line_end = cr
                next_idx = cr + 1
            elif lf != -1:
                line_end = lf
                next_idx = lf + 1
            else:
                break
            self._process_line(buf[idx:line_end])
            idx = next_idx
        self._buffer = buf[idx:]
        if final and (self._buffer or self._data_lines):
            self.has_unterminated_event = True

    async def _pump(self) -> None:
        try:
            async for raw in self._byte_iter:
                if not raw:
                    continue
                decoded = self._decoder.decode(raw, final=False)
                self._feed_text(decoded, final=False)
            tail = self._decoder.decode(b"", final=True)
            self._feed_text(tail, final=True)
            self._queue.put_nowait(_EofItem())
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            self._queue.put_nowait(_ErrorItem(exc))

    async def next_event(self, *, wait_seconds: float = 10.0) -> dict[str, Any] | None:
        """Read and return the next blank-line-terminated SSE event, or None at EOF."""
        if self._eof_delivered:
            return None
        self._ensure_pump_started()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for next SSE event")
            item = await asyncio.wait_for(self._queue.get(), timeout=remaining)
            if isinstance(item, _DoneItem):
                pos = len(self.events)
                if self.done_event_index is None:
                    self.done_event_index = pos
                self.done_positions.append(pos)
                self.saw_done = True
                continue
            if isinstance(item, _EofItem):
                self._eof_delivered = True
                return None
            if isinstance(item, _ErrorItem):
                self._eof_delivered = True
                raise item.error
            self.events.append(item.payload)
            return item.payload

    async def next_matching(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        *,
        wait_seconds: float = 10.0,
    ) -> dict[str, Any]:
        """Advance the live stream until an event matches *predicate* without cancelling I/O."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError(
                    "Timed out waiting for matching SSE event; "
                    f"observed types={self.event_types()!r}"
                )
            event = await self.next_event(wait_seconds=remaining)
            if event is None:
                raise StreamEndedWithoutMatch(
                    "Stream ended before matching event arrived; "
                    f"observed types={self.event_types()!r}"
                )
            if predicate(event):
                return event

    async def drain(self, *, wait_seconds: float = 10.0) -> list[dict[str, Any]]:
        """Consume all remaining SSE events until stream EOF."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out draining SSE stream; observed types={self.event_types()!r}"
                )
            event = await self.next_event(wait_seconds=remaining)
            if event is None:
                return list(self.events)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._pump_task is not None:
            self._pump_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._pump_task
            self._pump_task = None
        if self.response is not None:
            await self.response.aclose()

    def blocks(self) -> list[dict[str, Any]]:
        return [event for event in self.events if event.get("type") == "data-maxai-block"]

    def text(self) -> str:
        blocks = self.blocks()
        if blocks:
            return "".join(str((event.get("data") or {}).get("text", "")) for event in blocks)
        return "".join(
            str(event.get("delta", ""))
            for event in self.events
            if event.get("type") == "text-delta"
        )

    def event_types(self) -> list[str]:
        return [str(event.get("type", "")) for event in self.events]

    def tool_inputs(self) -> list[dict[str, Any]]:
        return [event for event in self.events if event.get("type") == "tool-input-available"]

    def tool_outputs(self) -> list[dict[str, Any]]:
        return [event for event in self.events if event.get("type") == "tool-output-available"]

    def errors(self) -> list[dict[str, Any]]:
        return [event for event in self.events if event.get("type") == "error"]


@dataclass(frozen=True, slots=True)
class CompletedTurn:
    """Snapshot of a finished chat request and all parsed SSE frames."""

    status_code: int
    headers: dict[str, str]
    events: list[dict[str, Any]]
    saw_done: bool
    done_event_index: int | None = None
    body: bytes = b""

    @property
    def done_at_end(self) -> bool:
        return self.saw_done and self.done_event_index == len(self.events)

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    def blocks(self) -> list[dict[str, Any]]:
        return [event for event in self.events if event.get("type") == "data-maxai-block"]

    def text(self) -> str:
        blocks = self.blocks()
        if blocks:
            return "".join(str((event.get("data") or {}).get("text", "")) for event in blocks)
        return "".join(
            str(event.get("delta", ""))
            for event in self.events
            if event.get("type") == "text-delta"
        )

    def event_types(self) -> list[str]:
        return [str(event.get("type", "")) for event in self.events]

    def tool_inputs(self) -> list[dict[str, Any]]:
        return [event for event in self.events if event.get("type") == "tool-input-available"]

    def tool_outputs(self) -> list[dict[str, Any]]:
        return [event for event in self.events if event.get("type") == "tool-output-available"]

    def errors(self) -> list[dict[str, Any]]:
        return [event for event in self.events if event.get("type") == "error"]
