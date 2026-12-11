"""Instruction-only capabilities for the intent tool profile."""

from __future__ import annotations

import json
from functools import cache
from importlib.resources import files

from pydantic_ai.capabilities import Capability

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
