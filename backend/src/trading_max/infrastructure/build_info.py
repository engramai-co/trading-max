"""Runtime build metadata loader without invoking Git on live servers."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trading_max import __version__

ENV_BUILD_VERSION = "TRADING_MAX_BUILD_VERSION"
ENV_BUILD_COMMIT = "TRADING_MAX_BUILD_COMMIT"
ENV_BUILD_TIME = "TRADING_MAX_BUILD_TIME"

_BUILD_INFO_FILENAMES = (".build-info.json", "build-info.json")
_MAX_BUILD_INFO_BYTES = 64 * 1024
_MAX_FIELD_CHARS = 64


@dataclass(frozen=True, slots=True)
class RuntimeBuildInfo:
    """Build identity reported by a running backend or worker process."""

    version: str
    git_commit: str | None = None
    build_time: str | None = None

    def to_dict(self) -> dict[str, str | None]:
        """Serialize build metadata for JSON health responses and telemetry."""
        return {
            "version": self.version,
            "git_commit": self.git_commit,
            "build_time": self.build_time,
        }


def _clean_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return stripped[:_MAX_FIELD_CHARS]


def _read_build_info_file(path: Path) -> dict[str, Any]:
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        if path.stat().st_size > _MAX_BUILD_INFO_BYTES:
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _candidate_roots(root: Path | str | None) -> tuple[Path, ...]:
    if root is not None:
        return (Path(root),)
    resolved = Path(__file__).resolve()
    candidates: list[Path] = []
    if len(resolved.parents) > 4:
        candidates.append(resolved.parents[4])
    if len(resolved.parents) > 5:
        candidates.append(resolved.parents[5])
    candidates.append(Path.cwd())
    # Deduplicate while keeping search priority intact.
    unique: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate not in seen:
            seen.add(candidate)
            unique.append(candidate)
    return tuple(unique)


def _load_stamped_payload(root: Path | str | None) -> dict[str, Any]:
    for candidate_root in _candidate_roots(root):
        for filename in _BUILD_INFO_FILENAMES:
            payload = _read_build_info_file(candidate_root / filename)
            if payload:
                return payload
    return {}


def get_runtime_build_info(*, root: Path | str | None = None) -> RuntimeBuildInfo:
    """Return build metadata from stamped build files, explicit env fallback, or package version."""
    stamped = _load_stamped_payload(root)
    if stamped:
        version = (
            _clean_text(stamped.get("version"))
            or _clean_text(stamped.get("product_version"))
            or _clean_text(__version__)
            or __version__
        )
        git_commit = (
            _clean_text(stamped.get("git_commit"))
            or _clean_text(stamped.get("commit"))
            or _clean_text(stamped.get("source_revision"))
        )
        build_time = _clean_text(stamped.get("build_time")) or _clean_text(stamped.get("built_at"))
    else:
        version = (
            _clean_text(os.environ.get(ENV_BUILD_VERSION))
            or _clean_text(__version__)
            or __version__
        )
        git_commit = _clean_text(os.environ.get(ENV_BUILD_COMMIT))
        build_time = _clean_text(os.environ.get(ENV_BUILD_TIME))
    return RuntimeBuildInfo(
        version=version,
        git_commit=git_commit,
        build_time=build_time,
    )
