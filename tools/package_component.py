"""Validate an independent component tag and archive only its tracked release inputs."""

import argparse
import re
import tomllib
from pathlib import Path

from tools.prepare_release import run_git
from tools.release_contract import SEMVER_RE


def package(root: Path, tag: str, output: Path) -> Path:
    component, _, version = tag.partition("-v")
    if not tag.isascii() or not SEMVER_RE.fullmatch(version):
        raise ValueError("Expected admin-vX.Y.Z or ios-vX.Y.Z")

    def source(path: str) -> str:
        return run_git(root, "show", f"HEAD:{path}").stdout

    if component == "admin":
        project = tomllib.loads(source("admin/pyproject.toml"))["project"]
        packages = tomllib.loads(source("admin/uv.lock"))["package"]
        locked = [p["version"] for p in packages if p["name"] == project["name"]]
        init = source("admin/src/trading_max_admin/__init__.py")
        declared = re.findall(r'^__version__ = "([^"]+)"$', init, re.MULTILINE)
        if project["version"] != version or locked != [version] or declared != [version]:
            raise ValueError("Admin tag must match the project, lock and package versions")
        paths = (
            "admin/src",
            "admin/deploy",
            "admin/pyproject.toml",
            "admin/uv.lock",
            "admin/README.md",
        )
    elif component == "ios":
        config = source("apps/ios/Reader.xcconfig")
        if re.findall(r"^MARKETING_VERSION = (.+)$", config, re.MULTILINE) != [version]:
            raise ValueError("iOS tag must match the reader version")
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
    parser.add_argument("tag")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    package(Path(__file__).resolve().parents[1], args.tag, args.output)
