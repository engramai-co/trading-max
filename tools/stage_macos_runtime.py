"""Stage the standalone runtime from a non-editable build in the release tree."""

import json
import shutil
import sys
from pathlib import Path


def stage(root: Path, commit: str) -> None:
    node = shutil.which("node")
    if not node:
        raise RuntimeError("Node.js is required")
    root.mkdir()
    for name in ("VERSION", "LICENSE", "NOTICE"):
        shutil.copyfile(name, root / name)
    stamp = {"version": Path("VERSION").read_text().strip(), "git_commit": commit}
    (root / ".build-info.json").write_text(json.dumps(stamp) + "\n")
    (root / ".node-runtime").mkdir()
    shutil.copy2(node, root / ".node-runtime/node")
    web = Path("apps/web/.next/standalone")
    shutil.copytree(web, root / web, symlinks=True)

    python = root / ".venv"
    (python / "bin").mkdir(parents=True)
    shutil.copy2(sys.executable, python / "bin/python")
    base = Path(sys.base_prefix) / "lib"
    library = python / "lib/python3.12"
    shutil.copytree(
        base / "python3.12",
        library,
        ignore=shutil.ignore_patterns("site-packages", "__pycache__"),
    )
    shutil.copy2(base / "libpython3.12.dylib", python / "lib")
    shutil.copytree(
        Path(sys.prefix) / "lib/python3.12/site-packages",
        library / "site-packages",
        symlinks=True,
        ignore=shutil.ignore_patterns("__pycache__"),
    )


if __name__ == "__main__":
    stage(Path(sys.argv[1]), sys.argv[2])
