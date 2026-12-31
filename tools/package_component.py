"""Validate an independent component tag and archive only its tracked release inputs."""

import argparse
import re
import tomllib
from pathlib import Path

from tools.prepare_release import run_git
from tools.release_contract import SEMVER_RE


def package(root: Path, ref: str, output: Path, *, dry_run: bool = False) -> Path:
    component = ref if dry_run else ref.partition("-v")[0]

    def source(path: str) -> str:
        return run_git(root, "show", f"HEAD:{path}").stdout

    if component == "admin":
        project = tomllib.loads(source("admin/pyproject.toml"))["project"]
        packages = tomllib.loads(source("admin/uv.lock"))["package"]
        locked = [p["version"] for p in packages if p["name"] == project["name"]]
        init = source("admin/src/trading_max_admin/__init__.py")
        declared = re.findall(r'^__version__ = "([^"]+)"$', init, re.MULTILINE)
        version = project["version"]
        if locked != [version] or declared != [version]:
            raise ValueError("Admin project, lock and package versions must match")
        paths = (
            "admin/src",
            "admin/deploy",
            "admin/pyproject.toml",
            "admin/uv.lock",
            "admin/README.md",
        )
    elif component == "ios":
        config = source("apps/ios/Reader.xcconfig")
        (version,) = re.findall(r"^MARKETING_VERSION = (.+)$", config, re.MULTILINE)
        paths = (
            "apps/ios/Reader.xcconfig",
            "apps/ios/HubModels.swift",
            "apps/ios/HubReader.swift",
            "apps/ios/App",
            "apps/ios/TradingMax.xcodeproj/project.pbxproj",
            "apps/ios/Resources",
            "apps/ios/README.md",
        )
    else:
        raise ValueError("Unknown component tag")

    if not version.isascii() or not SEMVER_RE.fullmatch(version):
        raise ValueError("Expected X.Y.Z component version")
    tag = f"{component}-v{version}"
    if not dry_run and ref != tag:
        raise ValueError(f"Expected tag {tag}")

    name = f"trading-max-{tag}"
    target = output / f"{name}.tar.gz"
    run_git(
        root,
        "archive",
        "--format=tar.gz",
        f"--output={target.resolve()}",
        f"--prefix={name}/",
        "HEAD",
        "--",
        "LICENSE",
        "NOTICE",
        *paths,
    )
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Use the committed version")
    parser.add_argument("ref", help="Component tag, or admin or ios for --dry-run")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(package(Path(__file__).resolve().parents[1], args.ref, args.output, dry_run=args.dry_run))
