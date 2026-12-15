"""Emit only advisory identifiers from completed dependency scans."""

import json
import os
import re
import sys
import tomllib
from pathlib import Path


def _unindexed_connector(package: dict) -> bool:
    if package.get("name") != "max-connector" or "vulns" in package:
        return False
    lock = tomllib.loads(Path(__file__).resolve().parents[1].joinpath("uv.lock").read_text())
    for entry in lock["package"]:
        if entry["name"] != "max-connector":
            continue
        version = entry["version"]
        url = (
            f"https://github.com/engramai-co/max-connector/releases/download/python-v{version}/"
            f"max_connector-{version}-py3-none-any.whl"
        )
        return (
            package.get("skip_reason")
            == f"Dependency not found on PyPI and could not be audited: max-connector ({version})"
            and entry["source"].get("url") == url
            and any(
                wheel["url"] == url and re.fullmatch(r"sha256:[0-9a-f]{64}", wheel.get("hash", ""))
                for wheel in entry.get("wheels", [])
            )
        )
    return False


def advisory_ids(root: Path) -> list[str]:
    ids = set()
    for name in ("python-audit.json", "admin-python-audit.json", "web-audit.json"):
        report = root / name
        if not report.is_file():
            continue
        data = json.loads(report.read_text())
        if name == "web-audit.json":
            for finding in data["vulnerabilities"].values():
                for cause in finding["via"]:
                    if isinstance(cause, dict):
                        ids.add(cause["url"].rsplit("/", 1)[-1])
        else:
            for package in data["dependencies"]:
                if name == "python-audit.json" and _unindexed_connector(package):
                    print(f"::warning::{package['skip_reason']}", file=sys.stderr)
                    continue
                ids.update(item["id"] for item in package["vulns"])
    return sorted(key for key in ids if re.fullmatch(r"(GHSA|CVE|PYSEC)-[a-zA-Z0-9-]+", key))


if __name__ == "__main__":
    print("advisories=" + " ".join(advisory_ids(Path(os.environ["RUNNER_TEMP"]))))
