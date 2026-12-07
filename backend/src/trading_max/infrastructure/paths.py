"""Layout-independent repository root discovery."""

from __future__ import annotations

import tomllib
from pathlib import Path


def is_repository_root(directory: Path) -> bool:
    """Return True when directory holds both VERSION and a uv workspace pyproject.toml."""
    version_file = directory / "VERSION"
    pyproject_file = directory / "pyproject.toml"
    if not version_file.is_file() or not pyproject_file.is_file():
        return False
    try:
        payload = tomllib.loads(pyproject_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return False
    tool = payload.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    return isinstance(uv, dict) and isinstance(uv.get("workspace"), dict)


def repository_root(start: Path | None = None) -> Path | None:
    """Walk upward from start (or this module) to find the Trading Max repository root."""
    anchor = (Path(__file__) if start is None else start).expanduser().resolve()
    current = anchor if anchor.is_dir() else anchor.parent
    for candidate in (current, *current.parents):
        if is_repository_root(candidate):
            return candidate
    return None


__all__ = ["is_repository_root", "repository_root"]
