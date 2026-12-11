"""Instruction-only capabilities for the intent tool profile."""

from __future__ import annotations

import json
from dataclasses import replace
from functools import cache
from importlib.resources import files
from typing import Any

from pydantic_ai import RunContext, messages
from pydantic_ai.capabilities import Capability
from pydantic_ai.models import ModelRequestContext

MANUAL_IDS = ("earnings-comparison", "return-attribution", "decision-review")


@cache
def manual_capabilities() -> tuple[Capability, ...]:
    root = files("trading_max_api.agent").joinpath("skills")
    capabilities = []
    for manual_id in MANUAL_IDS:
        markdown = root.joinpath(manual_id, "SKILL.md").read_text(encoding="utf-8")
        _, frontmatter, body = markdown.split("---\n", 2)
        description = frontmatter.partition("\ndescription: ")[2]
        capabilities.append(
            Capability(
                id=manual_id,
                description=json.loads(description),
                instructions=body.strip(),
                defer_loading=True,
            )
        )
    return tuple(capabilities)


async def hide_manual_history(
    _ctx: RunContext[Any], request: ModelRequestContext
) -> ModelRequestContext:
    calls: set[str] = set()
    projected = []
    for message in request.messages:
        kept = []
        for part in message.parts:
            if (
                isinstance(part, messages.ToolCallPart)
                and part.tool_name == "load_capability"
                and part.args_as_dict().get("id") in MANUAL_IDS
            ):
                calls.add(part.tool_call_id)
                continue
            if (
                isinstance(part, (messages.ToolReturnPart, messages.RetryPromptPart))
                and part.tool_name == "load_capability"
                and part.tool_call_id in calls
            ):
                continue
            if (
                isinstance(part, messages.InstructionDeltaPart)
                and part.id is not None
                and isinstance(source := part.id.source, messages.CapabilityInstructionSource)
                and source.id in MANUAL_IDS
            ):
                continue
            if isinstance(part, messages.CapabilityLoadDeltaPart):
                loaded = [capability for capability in part.loaded if capability not in MANUAL_IDS]
                if loaded != part.loaded:
                    if not loaded:
                        continue
                    part = replace(part, loaded=loaded)
            kept.append(part)
        if kept == message.parts:
            projected.append(message)
        elif kept:
            projected.append(replace(message, parts=kept))
    return replace(request, messages=projected) if projected != request.messages else request
