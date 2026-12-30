"""Select CI checks from the checked-out merge result and its exact first parent."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from tools.check_release_scope import GIT, REVISION_RE, changed_paths, product_paths
from tools.release_scope import VERSION_SURFACES

VERSION_FILES = {
    path for path in VERSION_SURFACES if not path.startswith(("backend/", "services/"))
}
DOCUMENT = re.compile(r"(?:README|CHANGELOG|CONTRIBUTING|AGENTS|docs/[\w./-]+)\.md")
PRESENTATION = re.compile(
    r"apps/web/(?:app/(?:styles/[\w-]+|globals|shadcn-theme)\.css|"
    r"app/icon\.svg|public/(?:brand|textures)/[\w-]+\.(?:png|svg))"
)
INTERFACE = re.compile(
    r"apps/web/(?:components/ui/(?:button|label|badge|card|skeleton|spinner|tooltip|tabs|"
    r"drawer|sheet|popover|dialog|empty|disclosure|separator|toggle|alert|text-link)|"
    r"workspace/(?:navigation-group|overlay|overlay-drawer|presentation-shell|reading-card)|"
    r"components/(?:color-scheme-provider|locale-provider)|app/(?:error|not-found)|"
    r"lib/(?:chart-domain|overview-layout-storage)|workspace/(?:overview-layout|research-price(?:-settings)?))"
    r"(?:\.test)?\.tsx?"
)

ANALYSIS = re.compile(
    r"hub/(?:backend/src/trading_max/(?:analytics/(?:account_review|decision_prices|"
    r"fx|historical_nav|intraday_reconstruction|ledger|nav|performance|security_pnl)|"
    r"application/(?:nav|performance)_stages|research/(?:calendars/structured|venues)|"
    r"domain/freshness)|api/trading_max_api/(?:alert_monitor|dashboard|freshness|"
    r"projections/nav|sector_monitor)|(?:backend/tests/unit|api/tests)/test_(?:"
    r"counterexamples_[a-z_]+|dashboard|data_freshness_api|decision_review|event_sources|"
    r"fx|historical_nav|holding_listings|intraday_reconstruction|ledger|listing_venues|"
    r"nav_stage|sector_monitor))\.py"
)


@dataclass(frozen=True)
class Plan:
    tier: str = "full"
    backend: bool = True
    operations: bool = True
    local_upgrade: bool = True
    openapi: bool = True
    frontend: bool = True
    reuse_upgrades: bool = False


def git(*args: str, cwd: Path | None = None) -> str:
    if GIT is None:
        raise RuntimeError("git executable is required")
    return subprocess.check_output([GIT, *args], cwd=cwd, text=True).strip()  # noqa: S603


def plan(base: str, head: str = "HEAD", *, cwd: Path | None = None) -> Plan:
    try:
        if not REVISION_RE.fullmatch(head) or not REVISION_RE.fullmatch(base):
            return Plan()
        if git("rev-parse", f"{head}^1", cwd=cwd) != base:
            return Plan()
        paths = set(changed_paths(base, head, cwd=cwd))
        summary = git("diff", "--no-renames", "--summary", base, head, cwd=cwd)
        if not paths or any(
            not line.strip().startswith(("create mode 100644 ", "delete mode 100644 "))
            for line in summary.splitlines()
        ):
            return Plan()
        versions = paths & VERSION_FILES
        if versions == VERSION_FILES and not product_paths(base, head, sorted(versions), cwd=cwd):
            paths -= versions
        source = {path for path in paths if not DOCUMENT.fullmatch(path)}
        shared_docs = any(
            path.startswith(("docs/architecture/", "docs/installation/", "docs/operations/"))
            for path in paths
        )
        if not shared_docs and all(PRESENTATION.fullmatch(path) for path in source):
            web = bool(source or versions)
            return Plan(
                tier="fast" if web else "no-release",
                backend=False,
                operations=False,
                local_upgrade=False,
                openapi=False,
                frontend=web,
            )
        other = {p for p in source if not (PRESENTATION.fullmatch(p) or INTERFACE.fullmatch(p))}
        if not other:
            return Plan(tier="regular", operations=False, local_upgrade=False, openapi=False)
        return Plan(
            reuse_upgrades=all(ANALYSIS.fullmatch(path) for path in other),
            local_upgrade=any(
                path.startswith((".github/", "deploy/local/"))
                or path in {"hub/api/tests/test_local_upgrade.py", "tools/run_ci_pytest.py"}
                or (
                    not path.startswith(
                        ("hub/", "apps/web/", "admin/", "deploy/macos/", "tools/", "docs/")
                    )
                    and path not in VERSION_FILES
                    and not DOCUMENT.fullmatch(path)
                )
                for path in paths
            ),
            openapi="contracts/openapi.json" in versions,
        )
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.CalledProcessError):
        return Plan()


def main() -> None:
    event = os.environ["GITHUB_EVENT_NAME"]
    base = os.environ["BASE_SHA"]
    selected = plan(base) if event != "workflow_dispatch" else Plan()
    if sys.argv[1:] == ["--verify-exclusion"]:
        job = os.environ["GITHUB_JOB"]
        if (
            event != "push"
            or selected.tier != os.environ["TIER"]
            or (selected.frontend if job == "frontend" else selected.backend)
        ):
            raise SystemExit(f"Scope does not exclude {job}")
        print(f"Confirmed {selected.tier} diff against {base}. No affected tests in {job}.")
        return
    if os.environ["FORCE_FULL"] == "true":
        selected = Plan()
    evidence = "{}"
    if event == "push" and (selected.tier != "full" or selected.reuse_upgrades):
        from tools.ci_reuse import matching_run

        evidence = matching_run(base, selected.tier)
        if not evidence:
            selected = Plan()
            evidence = "{}"
    print(f"Selected {selected.tier} CI")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        for key, value in asdict(selected).items():
            print(f"{key}={str(value).lower()}", file=output)
        print(f"evidence={evidence}", file=output)


if __name__ == "__main__":
    main()
