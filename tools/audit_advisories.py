"""Emit only advisory identifiers from completed dependency scans."""

import json
import os
import re
from pathlib import Path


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
                ids.update(item["id"] for item in package["vulns"])
    return sorted(key for key in ids if re.fullmatch(r"(GHSA|CVE|PYSEC)-[a-zA-Z0-9-]+", key))


if __name__ == "__main__":
    print("advisories=" + " ".join(advisory_ids(Path(os.environ["RUNNER_TEMP"]))))
