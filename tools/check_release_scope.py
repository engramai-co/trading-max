"""Report whether a Git diff requires a Trading Max product release."""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
from pathlib import Path

try:
    from tools.release_scope import (
        VERSION_SURFACES,
        is_non_product_path,
        normalize_version_surface,
    )
except ModuleNotFoundError:
    from release_scope import VERSION_SURFACES, is_non_product_path, normalize_version_surface

GIT = shutil.which("git")
REVISION_RE = re.compile(r"^(?:[0-9a-f]{40}|HEAD)$")


def changed_paths(base: str, head: str, *, cwd: Path | None = None) -> list[str]:
    if GIT is None:
        raise RuntimeError("git executable is required")
    if REVISION_RE.fullmatch(base) is None or REVISION_RE.fullmatch(head) is None:
        raise ValueError("revisions must be full lowercase commit SHAs or HEAD")
    result = subprocess.run(  # noqa: S603
        [
            GIT,
            "diff",
            "--no-renames",
            "--name-only",
            "-z",
            "--diff-filter=ACDMRTUXB",
            f"{base}...{head}",
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
    )
    return [
        raw.decode("utf-8", errors="surrogateescape") for raw in result.stdout.split(b"\0") if raw
    ]


def _path_exists_in_revision(revision: str, path: str, *, cwd: Path | None = None) -> bool:
    if GIT is None:
        raise RuntimeError("git executable is required")
    probe = subprocess.run(  # noqa: S603
        [GIT, "ls-tree", "--full-tree", "-z", revision, "--", path],
        cwd=cwd,
        check=True,
        capture_output=True,
    )
    for raw_entry in probe.stdout.split(b"\0"):
        if not raw_entry:
            continue
        meta_bytes, sep, path_bytes = raw_entry.partition(b"\t")
        if not sep:
            continue
        entry_path = path_bytes.decode("utf-8", errors="surrogateescape")
        if entry_path != path:
            continue
        meta_parts = meta_bytes.decode("ascii", errors="replace").split(" ")
        if len(meta_parts) >= 2 and meta_parts[1] == "blob":
            return True
    return False


def revision_content(revision: str, path: str, *, cwd: Path | None = None) -> str | None:
    if GIT is None:
        raise RuntimeError("git executable is required")
    if REVISION_RE.fullmatch(revision) is None:
        raise ValueError("revisions must be full lowercase commit SHAs or HEAD")
    if not _path_exists_in_revision(revision, path, cwd=cwd):
        return None
    result = subprocess.run(  # noqa: S603
        [GIT, "show", f"{revision}:{path}"],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def product_paths(
    base: str,
    head: str,
    paths: list[str],
    *,
    cwd: Path | None = None,
) -> list[str]:
    product: list[str] = []
    for path in paths:
        if path in VERSION_SURFACES:
            before_raw = revision_content(base, path, cwd=cwd)
            after_raw = revision_content(head, path, cwd=cwd)
            if before_raw is None or after_raw is None:
                if before_raw != after_raw:
                    product.append(path)
                continue
            before = normalize_version_surface(path, before_raw)
            after = normalize_version_surface(path, after_raw)
            if before != after:
                product.append(path)
            continue
        if not is_non_product_path(path):
            product.append(path)
    return product


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--github-output", type=Path)
    arguments = parser.parse_args()

    paths = changed_paths(arguments.base, arguments.head)
    changed_product_paths = product_paths(arguments.base, arguments.head, paths)
    required = bool(changed_product_paths)
    documentation = any(path == "README.md" or path.startswith("docs/") for path in paths)
    label = "product release required" if required else "non-product change; release skipped"
    print(label)
    for path in changed_product_paths:
        print(f"- {path}")

    if arguments.github_output is not None:
        with arguments.github_output.open("a", encoding="utf-8") as output:
            output.write(f"release_required={'true' if required else 'false'}\n")
            output.write(f"documentation_changed={'true' if documentation else 'false'}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
