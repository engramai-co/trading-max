"""Verify that a tagged main commit passed every required ci.yml push job."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

try:
    from tools.release_contract import ReleaseContractError
except ModuleNotFoundError:
    from release_contract import ReleaseContractError

COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
WORKFLOW_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

REQUIRED_CI_JOB_NAMES: tuple[str, ...] = (
    "Backend checks",
    "Backend tests (core)",
    "Backend tests (eval)",
    "Backend tests (upgrade 1/3)",
    "Backend tests (upgrade 2/3)",
    "Backend tests (upgrade 3/3)",
    "Detect operational changes",
    "Local upgrade (macOS)",
    "Backend (pytest)",
    "Frontend (lint, types, tests, build)",
    "Admin (isolated)",
    "Migration and deployment contracts",
    "Secret and artifact scan",
    "Dependency audit",
)


@dataclass(frozen=True)
class VerifiedCiRun:
    run_id: int
    run_attempt: int
    sha: str
    verified_jobs: tuple[str, ...]


def _gh_executable() -> str:
    gh = shutil.which("gh")
    if gh is None:
        raise RuntimeError("gh executable is required")
    return gh


def _gh_api_slurp(cwd: Path, endpoint: str) -> object:
    result = subprocess.run(  # noqa: S603
        [_gh_executable(), "api", "--paginate", "--slurp", endpoint],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"gh api {endpoint} failed: {detail}")
    raw = result.stdout.strip()
    if not raw:
        return []
    return json.loads(raw)


def _extract_paginated_items(payload: object, key: str) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    pages = payload if isinstance(payload, list) else [payload]
    for page in pages:
        if isinstance(page, dict):
            nested = page.get(key)
            if isinstance(nested, list):
                items.extend(entry for entry in nested if isinstance(entry, dict))
            elif key not in page:
                items.append(page)
        elif isinstance(page, list):
            items.extend(entry for entry in page if isinstance(entry, dict))
    return items


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _run_sort_key(run: dict[str, object]) -> tuple[int, str, int]:
    run_number = _positive_int(run.get("run_number")) or 0
    created_at = run.get("created_at")
    created_text = created_at if isinstance(created_at, str) else ""
    run_id = _positive_int(run.get("id")) or 0
    return (run_number, created_text, run_id)


def verify_main_ci_run(
    *,
    repo: str,
    sha: str,
    cwd: Path,
    workflow: str = "ci.yml",
    branch: str = "main",
    event: str = "push",
    required_jobs: tuple[str, ...] = REQUIRED_CI_JOB_NAMES,
) -> VerifiedCiRun:
    if REPO_RE.fullmatch(repo) is None:
        raise ReleaseContractError(f"invalid GitHub repository identifier: {repo!r}")
    if COMMIT_SHA_RE.fullmatch(sha) is None:
        raise ReleaseContractError(
            f"commit SHA must be a 40-character lowercase hex value: {sha!r}"
        )
    if WORKFLOW_NAME_RE.fullmatch(workflow) is None:
        raise ReleaseContractError(f"invalid workflow filename: {workflow!r}")

    runs_endpoint = (
        f"repos/{repo}/actions/workflows/{workflow}/runs"
        f"?head_sha={sha}&event={event}&branch={branch}&per_page=100"
    )
    runs_payload = _gh_api_slurp(cwd, runs_endpoint)
    raw_runs = _extract_paginated_items(runs_payload, "workflow_runs")

    matching_runs: list[dict[str, object]] = []
    for run in raw_runs:
        if run.get("head_sha") != sha:
            continue
        if run.get("event") != event:
            continue
        if run.get("head_branch") != branch:
            continue
        path = run.get("path")
        if isinstance(path, str) and not (path == workflow or path.endswith(f"/{workflow}")):
            continue
        matching_runs.append(run)

    if not matching_runs:
        raise ReleaseContractError(
            f"no {workflow} {event} workflow run on {branch} found for commit {sha}"
        )

    latest_run = max(matching_runs, key=_run_sort_key)
    run_id = _positive_int(latest_run.get("id"))
    run_attempt = _positive_int(latest_run.get("run_attempt"))
    if run_id is None or run_attempt is None:
        raise ReleaseContractError(
            f"latest {workflow} run for {sha} is missing a valid id or run_attempt"
        )

    jobs_endpoint = f"repos/{repo}/actions/runs/{run_id}/attempts/{run_attempt}/jobs?per_page=100"
    jobs_payload = _gh_api_slurp(cwd, jobs_endpoint)
    jobs = _extract_paginated_items(jobs_payload, "jobs")

    jobs_by_name: dict[str, list[dict[str, object]]] = {}
    for job in jobs:
        name = job.get("name")
        if isinstance(name, str) and name:
            jobs_by_name.setdefault(name, []).append(job)

    failures: list[str] = []
    for required_name in required_jobs:
        matched = jobs_by_name.get(required_name, [])
        if not matched:
            failures.append(f"{required_name}: missing")
            continue
        if len(matched) != 1:
            failures.append(f"{required_name}: expected 1 job entry, found {len(matched)}")
            continue
        job = matched[0]
        status = job.get("status")
        conclusion = job.get("conclusion")
        if status != "completed" or conclusion != "success":
            failures.append(f"{required_name}: status={status!r}, conclusion={conclusion!r}")

    if failures:
        detail = "; ".join(failures)
        raise ReleaseContractError(
            f"{workflow} {event} run {run_id} (attempt {run_attempt}) on {branch} for {sha} "
            f"did not pass all required checks ({detail})"
        )

    return VerifiedCiRun(
        run_id=run_id,
        run_attempt=run_attempt,
        sha=sha,
        verified_jobs=required_jobs,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--sha", required=True)
    parser.add_argument("--workflow", default="ci.yml")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--event", default="push")
    parser.add_argument("--cwd", type=Path, default=Path.cwd())
    arguments = parser.parse_args(argv)
    try:
        verified = verify_main_ci_run(
            repo=arguments.repo,
            sha=arguments.sha,
            cwd=arguments.cwd.resolve(),
            workflow=arguments.workflow,
            branch=arguments.branch,
            event=arguments.event,
        )
    except (OSError, RuntimeError, ValueError, ReleaseContractError) as error:
        print(f"main CI verification failed: {error}")
        return 1
    print(
        f"verified {arguments.workflow} {arguments.event} run {verified.run_id} "
        f"(attempt {verified.run_attempt}) on {arguments.branch} for {verified.sha}: "
        f"all {len(verified.verified_jobs)} required jobs succeeded"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
