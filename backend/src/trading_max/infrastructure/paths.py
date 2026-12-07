"""Layout-independent repository root and workspace member discovery."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

REPOSITORY_PROJECT_NAME = "trading-max"
BACKEND_PACKAGE_NAME = "trading-max-backend"


def _read_pyproject(directory: Path) -> dict[str, Any] | None:
    pyproject_file = directory / "pyproject.toml"
    if pyproject_file.is_symlink() or not pyproject_file.is_file():
        return None
    try:
        payload = tomllib.loads(pyproject_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _workspace_table(payload: dict[str, Any]) -> dict[str, Any] | None:
    project = payload.get("project")
    if not isinstance(project, dict) or project.get("name") != REPOSITORY_PROJECT_NAME:
        return None
    tool = payload.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    workspace = uv.get("workspace") if isinstance(uv, dict) else None
    return workspace if isinstance(workspace, dict) else None


def _is_safe_member_dir(root: Path, candidate: Path) -> bool:
    if candidate.is_symlink() or not candidate.is_dir():
        return False
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        return False
    current = candidate
    while current != root:
        if current.is_symlink():
            return False
        current = current.parent
    return True


def _expand_workspace_patterns(root: Path, raw_patterns: object) -> list[Path]:
    if not isinstance(raw_patterns, list):
        return []
    results: list[Path] = []
    seen: set[Path] = set()
    for entry in raw_patterns:
        if not isinstance(entry, str):
            continue
        normalized = entry.strip().rstrip("/")
        if not normalized:
            continue
        pattern_path = Path(normalized)
        if pattern_path.is_absolute() or ".." in pattern_path.parts:
            continue
        try:
            matches = sorted(root.glob(normalized))
        except (OSError, ValueError, NotImplementedError):
            continue
        for candidate in matches:
            if not _is_safe_member_dir(root, candidate):
                continue
            resolved = candidate.resolve()
            if resolved not in seen:
                seen.add(resolved)
                results.append(resolved)
    return results


def _workspace_member_dirs(root: Path, workspace: dict[str, Any]) -> list[Path]:
    members = _expand_workspace_patterns(root, workspace.get("members"))
    excluded = set(_expand_workspace_patterns(root, workspace.get("exclude")))
    return [
        member
        for member in members
        if member not in excluded and not any(parent in excluded for parent in member.parents)
    ]


def is_repository_root(directory: Path) -> bool:
    """Return True when directory is a Trading Max uv workspace checkout root."""
    version_file = directory / "VERSION"
    if version_file.is_symlink() or not version_file.is_file():
        return False
    payload = _read_pyproject(directory)
    return payload is not None and _workspace_table(payload) is not None


def repository_root(start: Path | None = None) -> Path | None:
    """Walk upward from start (or this module) to find the Trading Max repository root."""
    anchor = (Path(__file__) if start is None else start).expanduser().resolve()
    current = anchor if anchor.is_dir() else anchor.parent
    for candidate in (current, *current.parents):
        if is_repository_root(candidate):
            return candidate
    return None


def workspace_member_root(checkout_root: Path, package_name: str) -> Path | None:
    """Return the unique workspace member directory in checkout_root matching package_name."""
    root = checkout_root.expanduser().resolve()
    payload = _read_pyproject(root)
    if payload is None:
        return None
    workspace = _workspace_table(payload)
    if workspace is None:
        return None
    matches: list[Path] = []
    for member_dir in _workspace_member_dirs(root, workspace):
        member_payload = _read_pyproject(member_dir)
        if member_payload is None:
            continue
        project = member_payload.get("project")
        if isinstance(project, dict) and project.get("name") == package_name:
            matches.append(member_dir)
    return matches[0] if len(matches) == 1 else None


def backend_package_root(checkout_root: Path) -> Path | None:
    """Return the trading-max-backend workspace member directory for checkout_root."""
    return workspace_member_root(checkout_root, BACKEND_PACKAGE_NAME)


__all__ = [
    "BACKEND_PACKAGE_NAME",
    "REPOSITORY_PROJECT_NAME",
    "backend_package_root",
    "is_repository_root",
    "repository_root",
    "workspace_member_root",
]
