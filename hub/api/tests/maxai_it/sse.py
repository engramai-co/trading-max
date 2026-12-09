"""Incremental UTF-8 Server-Sent Events reader for live MaxAI chat streams."""

from __future__ import annotations

import asyncio
import codecs
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx


@dataclass
class LiveSSEStream:
    """Read Vercel AI SDK SSE frames incrementally without buffering the full body."""

    response: httpx.Response
    _byte_iter: AsyncIterator[bytes] = field(init=False, repr=False)
    _decoder: codecs.IncrementalDecoder = field(init=False, repr=False)
    _buffer: str = field(default="", init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)
    _eof: bool = field(default=False, init=False, repr=False)
    events: list[dict[str, Any]] = field(default_factory=list, init=False)
    raw_lines: list[str] = field(default_factory=list, init=False)
    saw_done: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self._byte_iter = self.response.aiter_bytes()
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")

    async def _next_line(self) -> str | None:
        while True:
            newline = self._buffer.find("\n")
            if newline != -1:
                line = self._buffer[:newline]
                self._buffer = self._buffer[newline + 1 :]
                if line.endswith("\r"):
                    line = line[:-1]
                return line
            if self._eof or self._closed:
                if self._buffer:
                    tail = self._buffer
                    self._buffer = ""
                    if tail.endswith("\r"):
                        tail = tail[:-1]
                    return tail
                return None
            try:
                raw = await anext(self._byte_iter)
            except StopAsyncIteration:
                self._eof = True
                self._buffer += self._decoder.decode(b"", final=True)
                continue
            self._buffer += self._decoder.decode(raw, final=False)

    async def next_event(self, *, wait_seconds: float = 10.0) -> dict[str, Any] | None:
        """Read and parse the next SSE data event, or return None on stream EOF."""

        async def _pull() -> dict[str, Any] | None:
            while True:
                line = await self._next_line()
                if line is None:
                    return None
                self.raw_lines.append(line)
                if not line.startswith("data: "):
                    continue
                payload = line[6:]
                if payload == "[DONE]":
                    self.saw_done = True
                    continue
                parsed = json.loads(payload)
                self.events.append(parsed)
                return parsed

        return await asyncio.wait_for(_pull(), timeout=wait_seconds)

    async def next_matching(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        *,
        wait_seconds: float = 10.0,
    ) -> dict[str, Any]:
        """Advance the live stream until an event matches *predicate*."""

        async def _scan() -> dict[str, Any]:
            while True:
                event = await self.next_event(wait_seconds=wait_seconds)
                if event is None:
                    observed = [item.get("type") for item in self.events]
                    raise AssertionError(
                        f"Stream ended before matching event arrived; observed types={observed!r}"
                    )
                if predicate(event):
                    return event

        return await asyncio.wait_for(_scan(), timeout=wait_seconds)

    async def drain(self, *, wait_seconds: float = 10.0) -> list[dict[str, Any]]:
        """Consume all remaining SSE events until stream EOF."""

        async def _consume() -> list[dict[str, Any]]:
            while await self.next_event(wait_seconds=wait_seconds) is not None:
                pass
            return list(self.events)

        return await asyncio.wait_for(_consume(), timeout=wait_seconds)

    async def drain_for(self, duration_seconds: float) -> list[dict[str, Any]]:
        """Read any events that arrive within *duration_seconds*, stopping cleanly on timeout."""
        collected: list[dict[str, Any]] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + duration_seconds
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return collected
            try:
                event = await self.next_event(wait_seconds=remaining)
            except TimeoutError:
                return collected
            if event is None:
                return collected
            collected.append(event)

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            await self.response.aclose()

    def text(self) -> str:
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
    body: bytes = b""

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    def text(self) -> str:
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
