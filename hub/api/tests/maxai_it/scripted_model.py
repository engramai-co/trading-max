"""Scripted Pydantic AI FunctionModel and asyncio.Event gating primitives."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic_ai.messages import ModelMessage, ModelRequest, RetryPromptPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.profiles import ModelProfile


@dataclass
class Gate:
    """Two-event barrier that holds generation between streamed segments."""

    reached: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    continued: bool = False
    cancelled: bool = False

    async def pause(self) -> None:
        self.reached.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        self.continued = True

    async def wait_until_reached(self, *, wait_seconds: float = 5.0) -> None:
        await asyncio.wait_for(self.reached.wait(), timeout=wait_seconds)

    def open(self) -> None:
        self.release.set()


@dataclass(frozen=True, slots=True)
class ToolCallSpec:
    """One scripted tool call emitted by FunctionModel."""

    name: str
    args: dict[str, Any] | str = field(default_factory=dict)
    tool_call_id: str | None = None

    def encoded_args(self) -> str:
        if isinstance(self.args, str):
            return self.args
        return json.dumps(self.args, ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class TextStep:
    """Stream text chunks, optionally blocking on *gate* after *gate_after_index* chunks."""

    chunks: tuple[str, ...]
    gate: Gate | None = None
    gate_after_index: int = 1


@dataclass(frozen=True, slots=True)
class ToolCallsStep:
    """Stream one or multiple tool calls in a single model response."""

    calls: tuple[ToolCallSpec, ...]
    gate: Gate | None = None


@dataclass(frozen=True, slots=True)
class ErrorStep:
    """Raise a deterministic exception from the model stream."""

    error: BaseException


@dataclass(frozen=True, slots=True)
class DynamicStep:
    """Compute a streamed step dynamically from the conversation messages and AgentInfo."""

    handler: Callable[
        [list[ModelMessage], AgentInfo],
        AsyncIterator[str | dict[int, DeltaToolCall]],
    ]


ScriptStep = TextStep | ToolCallsStep | ErrorStep | DynamicStep


@dataclass(frozen=True, slots=True)
class RecordedModelCall:
    """Captured invocation metadata for one model request."""

    index: int
    messages: list[ModelMessage]
    instructions: str | None
    tool_names: tuple[str, ...]
    tool_defs: tuple[Any, ...]


def latest_tool_returns(messages: Sequence[ModelMessage]) -> list[ToolReturnPart]:
    """Return non-retried ToolReturnPart entries from the most recent ModelRequest."""
    if not messages:
        return []
    last = messages[-1]
    if not isinstance(last, ModelRequest):
        return []
    return [
        part
        for part in last.parts
        if isinstance(part, ToolReturnPart) and getattr(part, "outcome", None) != "retried"
    ]


def latest_retry_prompts(
    messages: Sequence[ModelMessage],
) -> list[RetryPromptPart | ToolReturnPart]:
    """Return retry feedback parts (RetryPromptPart or retried ToolReturnPart) from the latest turn."""
    if not messages:
        return []
    last = messages[-1]
    if not isinstance(last, ModelRequest):
        return []
    return [
        part
        for part in last.parts
        if isinstance(part, RetryPromptPart)
        or (isinstance(part, ToolReturnPart) and getattr(part, "outcome", None) == "retried")
    ]


class ScriptedModel:
    """Deterministic FIFO script runner backed by Pydantic AI FunctionModel."""

    def __init__(
        self, steps: Sequence[ScriptStep] = (), *, context_window: int | None = None
    ) -> None:
        self._steps: deque[ScriptStep] = deque(steps)
        self.context_window = context_window
        self.calls: list[RecordedModelCall] = []
        self.errors: list[BaseException] = []

    def enqueue(self, *steps: ScriptStep) -> None:
        self._steps.extend(steps)

    def set_script(self, *steps: ScriptStep) -> None:
        self._steps = deque(steps)

    def remaining(self) -> int:
        return len(self._steps)

    def as_function_model(self) -> FunctionModel:
        async def _stream(
            messages: list[ModelMessage], info: AgentInfo
        ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
            call_index = len(self.calls)
            self.calls.append(
                RecordedModelCall(
                    index=call_index,
                    messages=list(messages),
                    instructions=info.instructions,
                    tool_names=tuple(tool.name for tool in info.function_tools),
                    tool_defs=tuple(info.function_tools),
                )
            )
            if not self._steps:
                err = AssertionError(
                    f"ScriptedModel exhausted on model call #{call_index + 1}; "
                    f"tool_names={tuple(tool.name for tool in info.function_tools)!r}"
                )
                self.errors.append(err)
                raise err
            step = self._steps.popleft()
            if isinstance(step, ErrorStep):
                raise step.error
            if isinstance(step, TextStep):
                for idx, chunk in enumerate(step.chunks):
                    if step.gate is not None and idx == step.gate_after_index:
                        await step.gate.pause()
                    yield chunk
                if step.gate is not None and step.gate_after_index >= len(step.chunks):
                    await step.gate.pause()
                return
            if isinstance(step, ToolCallsStep):
                if step.gate is not None:
                    await step.gate.pause()
                payload: dict[int, DeltaToolCall] = {}
                for idx, spec in enumerate(step.calls):
                    call_id = spec.tool_call_id or f"call_{call_index}_{idx}"
                    payload[idx] = DeltaToolCall(
                        name=spec.name,
                        json_args=spec.encoded_args(),
                        tool_call_id=call_id,
                    )
                yield payload
                return
            try:
                async for item in step.handler(list(messages), info):
                    yield item
            except (asyncio.CancelledError, GeneratorExit):
                raise
            except BaseException as exc:
                self.errors.append(exc)
                raise

        profile = (
            ModelProfile(context_window=self.context_window)
            if self.context_window is not None
            else None
        )
        return FunctionModel(stream_function=_stream, profile=profile)


def text_reply(*chunks: str, gate: Gate | None = None, gate_after_index: int = 1) -> ScriptedModel:
    """Build a script that streams plain text chunks with optional gating."""
    return ScriptedModel([TextStep(chunks=chunks, gate=gate, gate_after_index=gate_after_index)])


def tool_then_answer_steps(
    tool_name: str,
    args: dict[str, Any] | str,
    answer: Sequence[str] | Callable[[list[ToolReturnPart]], Sequence[str]],
    *,
    tool_call_id: str = "call_single_1",
    gate: Gate | None = None,
    gate_after_index: int = 1,
) -> tuple[ScriptStep, ScriptStep]:
    """Return the two ScriptStep objects for a tool call followed by a continuation reply."""

    async def _continue(
        messages: list[ModelMessage], _info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        returns = latest_tool_returns(messages)
        if not returns:
            raise AssertionError("Expected tool return before continuation step")
        chunks = tuple(answer(returns)) if callable(answer) else tuple(answer)
        for idx, chunk in enumerate(chunks):
            if gate is not None and idx == gate_after_index:
                await gate.pause()
            yield chunk

    return (
        ToolCallsStep(calls=(ToolCallSpec(tool_name, args, tool_call_id=tool_call_id),)),
        DynamicStep(_continue),
    )


def tool_then_answer(
    tool_name: str,
    args: dict[str, Any] | str,
    answer: Sequence[str] | Callable[[list[ToolReturnPart]], Sequence[str]],
    *,
    tool_call_id: str = "call_single_1",
    gate: Gate | None = None,
    gate_after_index: int = 1,
) -> ScriptedModel:
    """Build a script that calls one tool and continues with a grounded reply."""
    return ScriptedModel(
        tool_then_answer_steps(
            tool_name,
            args,
            answer,
            tool_call_id=tool_call_id,
            gate=gate,
            gate_after_index=gate_after_index,
        )
    )


def parallel_tools_then_answer(
    calls: Sequence[ToolCallSpec],
    answer: Sequence[str] | Callable[[list[ToolReturnPart]], Sequence[str]],
    *,
    gate: Gate | None = None,
    gate_after_index: int = 1,
) -> ScriptedModel:
    """Build a script that emits multiple parallel tool calls in one step and then replies."""

    async def _continue(
        messages: list[ModelMessage], _info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        returns = latest_tool_returns(messages)
        if len(returns) != len(calls):
            raise AssertionError(f"Expected {len(calls)} tool returns, got {len(returns)}")
        chunks = tuple(answer(returns)) if callable(answer) else tuple(answer)
        for idx, chunk in enumerate(chunks):
            if gate is not None and idx == gate_after_index:
                await gate.pause()
            yield chunk

    return ScriptedModel(
        [
            ToolCallsStep(calls=tuple(calls)),
            DynamicStep(_continue),
        ]
    )


def retry_after_tool_error(
    bad_call: ToolCallSpec,
    fixed_call: ToolCallSpec,
    answer: Sequence[str] | Callable[[list[ToolReturnPart]], Sequence[str]],
    *,
    expected_error_substring: str | None = None,
) -> ScriptedModel:
    """Build a script that triggers a tool error, inspects the retry prompt, and retries."""

    async def _retry(
        messages: list[ModelMessage], _info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        retries = latest_retry_prompts(messages)
        if not retries:
            raise AssertionError("Expected RetryPromptPart after invalid tool call")
        if expected_error_substring is not None:
            combined = " ".join(str(part.content) for part in retries)
            if expected_error_substring not in combined:
                raise AssertionError(
                    f"Expected {expected_error_substring!r} in retry prompt, got {combined!r}"
                )
        yield {
            0: DeltaToolCall(
                name=fixed_call.name,
                json_args=fixed_call.encoded_args(),
                tool_call_id=fixed_call.tool_call_id or "call_retry_fixed",
            )
        }

    async def _continue(
        messages: list[ModelMessage], _info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        returns = latest_tool_returns(messages)
        if not returns:
            raise AssertionError("Expected tool return after retried tool call")
        chunks = tuple(answer(returns)) if callable(answer) else tuple(answer)
        for chunk in chunks:
            yield chunk

    return ScriptedModel(
        [
            ToolCallsStep(calls=(bad_call,)),
            DynamicStep(_retry),
            DynamicStep(_continue),
        ]
    )
