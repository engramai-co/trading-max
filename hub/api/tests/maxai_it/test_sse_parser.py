"""Unit tests for browser-faithful SSE framing and non-destructive LiveSSEStream reads."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from .sse import LiveSSEStream, StreamEndedWithoutMatch


async def _yield_chunks(*chunks: bytes) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def test_sse_parser_waits_for_blank_line_before_dispatching_event() -> None:
    async def scenario() -> None:
        release_blank_line = asyncio.Event()

        async def chunks() -> AsyncIterator[bytes]:
            yield b'data: {"type":"text-delta","delta":"held"}\n'
            await release_blank_line.wait()
            yield b"\n"
            yield b'data: {"type":"text-delta","delta":"second"}\n\n'
            yield b"data: [DONE]\n\n"

        stream = LiveSSEStream.from_byte_stream(chunks())
        try:
            with pytest.raises(TimeoutError):
                await stream.next_event(wait_seconds=0.05)
            assert stream.events == []

            release_blank_line.set()
            first = await stream.next_event(wait_seconds=2.0)
            assert first == {"type": "text-delta", "delta": "held"}

            second = await stream.next_event(wait_seconds=2.0)
            assert second == {"type": "text-delta", "delta": "second"}

            assert await stream.next_event(wait_seconds=2.0) is None
            assert stream.saw_done is True
            assert stream.done_event_index == 2
            assert stream.done_at_end is True
            assert stream.has_unterminated_event is False
        finally:
            await stream.close()

    asyncio.run(scenario())


def test_sse_parser_discards_unterminated_event_at_eof() -> None:
    async def scenario() -> None:
        stream = LiveSSEStream.from_byte_stream(
            _yield_chunks(
                b'data: {"type":"start"}\n\n',
                b'data: {"type":"text-delta","delta":"unterminated"}\n',
            )
        )
        try:
            events = await stream.drain(wait_seconds=2.0)
            assert events == [{"type": "start"}]
            assert stream.saw_done is False
            assert stream.done_at_end is False
            assert stream.has_unterminated_event is True
        finally:
            await stream.close()

    asyncio.run(scenario())


def test_sse_parser_supports_no_space_multiline_data_comments_bom_and_split_crlf() -> None:
    async def scenario() -> None:
        raw = (
            b"\xef\xbb\xbf"
            b": keep-alive comment\r\n"
            b'data:{"type":"start"}\r'
            b"\n\r"
            b"\n"
            b'data: {"type": "text-delta",\n'
            b'data:  "delta": "A\\nB"}\n\n'
            b"data:[DONE]\r\n\r\n"
        )
        chunks = [raw[idx : idx + 3] for idx in range(0, len(raw), 3)]
        stream = LiveSSEStream.from_byte_stream(_yield_chunks(*chunks))
        try:
            events = await stream.drain(wait_seconds=2.0)
            assert events == [
                {"type": "start"},
                {"type": "text-delta", "delta": "A\nB"},
            ]
            assert stream.saw_done is True
            assert stream.done_event_index == 2
            assert stream.done_at_end is True
            assert stream.has_unterminated_event is False
        finally:
            await stream.close()

    asyncio.run(scenario())


def test_sse_parser_decodes_byte_split_multibyte_utf8() -> None:
    async def scenario() -> None:
        payload = (
            'data: {"type":"text-delta","delta":"投资账户 £1,005.66 📈📊"}\n\ndata: [DONE]\n\n'
        )
        encoded = payload.encode("utf-8")
        single_bytes = [encoded[i : i + 1] for i in range(len(encoded))]
        stream = LiveSSEStream.from_byte_stream(_yield_chunks(*single_bytes))
        try:
            events = await stream.drain(wait_seconds=2.0)
            assert events == [{"type": "text-delta", "delta": "投资账户 £1,005.66 📈📊"}]
            assert stream.saw_done is True
            assert stream.done_at_end is True
        finally:
            await stream.close()

    asyncio.run(scenario())


def test_sse_parser_records_early_done_position_before_trailing_event() -> None:
    async def scenario() -> None:
        stream = LiveSSEStream.from_byte_stream(
            _yield_chunks(
                b'data: {"type":"text-delta","delta":"before"}\n\n',
                b"data: [DONE]\n\n",
                b'data: {"type":"text-delta","delta":"after-done"}\n\n',
            )
        )
        try:
            events = await stream.drain(wait_seconds=2.0)
            assert len(events) == 2
            assert stream.saw_done is True
            assert stream.done_event_index == 1
            assert stream.done_at_end is False
        finally:
            await stream.close()

    asyncio.run(scenario())


def test_sse_parser_next_matching_raises_dedicated_eof_error() -> None:
    async def scenario() -> None:
        stream = LiveSSEStream.from_byte_stream(
            _yield_chunks(b'data: {"type":"start"}\n\ndata: [DONE]\n\n')
        )
        try:
            with pytest.raises(StreamEndedWithoutMatch):
                await stream.next_matching(
                    lambda event: event.get("type") == "data-maxai-block",
                    wait_seconds=2.0,
                )
            assert stream.saw_done is True
            assert stream.done_at_end is True
        finally:
            await stream.close()

    asyncio.run(scenario())
