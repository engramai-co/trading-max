"""Reject generated/runtime material in newly productized repository areas."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRODUCT_ROOTS = (
    ".github/",
    "backend/",
    "services/",
    "hub/",
    "apps/",
    "admin/",
    "contracts/",
    "deploy/",
)
BLOCKED_COMPONENTS = {
    "DerivedData",
    "runtime",
    "data",
    "outputs",
    "tmp",
    "cache",
    "snapshots",
    "generated",
    "logs",
    "xcuserdata",
}
BLOCKED_NAMES = {
    ".env",
    ".env.local",
    "config.local.json",
    "credentials.json",
    "secrets.json",
}
ALLOWED_ENV_EXAMPLE_PATHS = {
    ".env.example",
    "admin/.env.example",
}
PRIVATE_DOCUMENT_ROOTS = (
    ".codegraph/",
    ".codex/",
    ".cursor/",
    ".github/hooks/",
    ".impeccable/",
    "design-system/",
    "docs/internal/",
    "docs/research/",
    ".impeccable/critique/",
    ".impeccable/live/",
    "docs/handoffs/",
)
PRIVATE_DOCUMENT_NAMES = {
    "DESIGN.md",
    "PRODUCT.md",
    "design-qa.md",
    "local-performance-baseline-and-benchmark-matrix.md",
    "local-performance-baseline-results-2026-08-29.md",
    "typescript-full-stack-migration-plan.md",
}
PRIVATE_TOOL_PATHS = {
    "apps/web/scripts/run-browser-baseline.mjs",
}
HARDCODED_HOME_MARKERS = ("/Users/", "/home/")
PRIVATE_MARKERS = (".ts.net",)
BLOCKED_SIGNING_SUFFIXES = {
    ".cer",
    ".mobileprovision",
    ".p12",
}
BLOCKED_BINARY_SUFFIXES = {
    ".csv",
    ".db",
    ".jpeg",
    ".jpg",
    ".pdf",
    ".png",
    ".sqlite",
    ".sqlite3",
}
ALLOWED_PUBLIC_BINARY_PREFIXES = (
    "apps/web/public/brand/",
    "apps/desktop/src-tauri/icons/",
    "docs/assets/",
)
ALLOWED_IOS_ASSET_SUFFIXES = {".png"}
ALLOWED_REFERENCE_DATA_PREFIXES = (
    "backend/src/trading_max/reference/data/",
    "hub/backend/src/trading_max/reference/data/",
)


def is_versioned_reference_data(path: str) -> bool:
    """Return whether a tracked JSON file is packaged, read-only reference data."""
    return Path(path).suffix.lower() == ".json" and path.startswith(ALLOWED_REFERENCE_DATA_PREFIXES)


def is_allowed_ios_asset(path: str) -> bool:
    """Return whether a tracked PNG lives inside an iOS Xcode asset catalog."""
    parsed = Path(path)
    return (
        path.startswith("apps/ios/")
        and "Assets.xcassets" in parsed.parts
        and parsed.suffix.lower() in ALLOWED_IOS_ASSET_SUFFIXES
    )


def is_blocked_env_file(path: str) -> bool:
    """Return whether a tracked path is a secret environment file outside allowed templates."""
    if path in ALLOWED_ENV_EXAMPLE_PATHS:
        return False
    name = Path(path).name
    return name == ".env" or name.startswith(".env.")


def tracked_files() -> list[str]:
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git executable is required for repository hygiene checks")
    result = subprocess.run(  # noqa: S603 - executable resolved from trusted PATH
        [git, "ls-files", "-z"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    return [path for path in result.stdout.decode().split("\0") if path]


def violations() -> list[str]:
    found: list[str] = []
    for path in tracked_files():
        parts = Path(path).parts
        if Path(path).name in PRIVATE_DOCUMENT_NAMES or path in PRIVATE_TOOL_PATHS:
            found.append(f"{path}: private working artifact")
            continue
        if path.startswith(PRIVATE_DOCUMENT_ROOTS):
            found.append(f"{path}: private working document")
            continue
        if any(
            component in BLOCKED_COMPONENTS for component in parts
        ) and not is_versioned_reference_data(path):
            found.append(path)
            continue
        if Path(path).name in BLOCKED_NAMES or is_blocked_env_file(path):
            found.append(path)
            continue
        if Path(path).suffix.lower() in BLOCKED_SIGNING_SUFFIXES:
            found.append(f"{path}: blocked signing artifact")
            continue
        if (
            Path(path).suffix.lower() in BLOCKED_BINARY_SUFFIXES
            and not path.startswith(ALLOWED_PUBLIC_BINARY_PREFIXES)
            and not is_allowed_ios_asset(path)
        ):
            found.append(f"{path}: blocked binary/data artifact")
            continue
        try:
            content = (ROOT / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if path in {
            "tools/check_public_history.py",
            "tools/check_repository_hygiene.py",
        }:
            continue
        if any(marker in content for marker in HARDCODED_HOME_MARKERS):
            found.append(f"{path}: hardcoded user-home path")
        if any(marker in content for marker in PRIVATE_MARKERS):
            found.append(f"{path}: private host/network marker")
    return sorted(found)


def main() -> int:
    found = violations()
    if found:
        print("repository hygiene violations:")
        print("\n".join(f"- {path}" for path in found))
        return 1
    print("repository hygiene: clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
