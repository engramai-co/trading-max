"""Read successful same-repository PR checks for an identical tested merge tree."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime, timedelta

from tools.ci_scope import git

REPO = "engramai-co/trading-max"
SHA = re.compile("[0-9a-f]{40}")
REUSABLE = {
    "frontend": "Frontend (lint, types, tests, build)",
    "backend-tests-core": "Backend tests (core)",
    "backend-tests-eval": "Backend tests (eval)",
    **{f"backend-tests-upgrade-{n}": f"Backend tests (upgrade {n}/3)" for n in (1, 2, 3)},
}


def api(path: str):
    gh = shutil.which("gh")
    if not gh:
        raise RuntimeError("GitHub CLI missing")
    return json.loads(
        subprocess.check_output(  # noqa: S603
            [gh, "api", f"repos/{REPO}/{path}"], timeout=10, stderr=subprocess.DEVNULL
        )
    )


def passed(item: dict) -> bool:
    return item["status"] == "completed" and item["conclusion"] == "success"


def latest_check(head: str) -> tuple[dict, dict]:
    runs = api(f"actions/workflows/ci.yml/runs?event=pull_request&head_sha={head}&per_page=5")
    for run in runs["workflow_runs"]:
        if not passed(run) or run["run_attempt"] != 1 or run["head_sha"] != head:
            break
        page = api(f"actions/runs/{int(run['id'])}/attempts/1/jobs?per_page=100")
        jobs = page["jobs"]
        if len(jobs) != page["total_count"]:
            break
        if any(job["name"] == "Ignored label" for job in jobs) and all(
            job["status"] == "completed" and job["conclusion"] == "skipped" for job in jobs
        ):
            continue
        return run, page
    raise ValueError("No complete PR check")


def verified_jobs(base: str, tier: str) -> dict[str, str] | None:
    sha = os.environ["GITHUB_SHA"]
    if (
        os.environ["GITHUB_REPOSITORY"] != REPO
        or os.environ["GITHUB_REF"] != "refs/heads/main"
        or os.environ["GITHUB_EVENT_NAME"] != "push"
        or os.environ["GITHUB_RUN_ATTEMPT"] != "1"
        or git("rev-parse", "HEAD") != sha
    ):
        return None
    (pr,) = api(f"commits/{sha}/pulls")
    head = pr["head"]["sha"]
    if (
        not pr["merged_at"]
        or pr["merge_commit_sha"] != sha
        or pr["base"]["ref"] != "main"
        or pr["base"]["sha"] != base
        or pr["base"]["repo"]["full_name"] != REPO
        or pr["head"]["repo"]["full_name"] != REPO
        or not SHA.fullmatch(head)
        or any(label["name"].lower() == "ci:full" for label in pr["labels"])
    ):
        return None
    run, response = latest_check(head)
    ref = f"refs/pull/{pr['number']}/merge"
    (merge,) = {item["sha"] for item in run["referenced_workflows"]}
    expected = {
        f"{REPO}/.github/workflows/{name}.yml@{merge}"
        for name in ("release-contract", "publish-release")
    }
    now = datetime.now(UTC)
    created = datetime.fromisoformat(run["created_at"])
    updated = datetime.fromisoformat(run["updated_at"])
    merged = datetime.fromisoformat(pr["merged_at"])
    if (
        run["event"] != "pull_request"
        or run["path"] != ".github/workflows/ci.yml"
        or run["repository"]["full_name"] != REPO
        or run["head_repository"]["full_name"] != REPO
        or len(run["referenced_workflows"]) != len(expected)
        or {item["path"] for item in run["referenced_workflows"]} != expected
        or any(item["ref"] != ref for item in run["referenced_workflows"])
        or not SHA.fullmatch(merge)
        or not now - timedelta(hours=12) <= created <= updated <= merged <= now
    ):
        return None
    run_id = int(run["id"])
    jobs = {job["name"]: job for job in response["jobs"]}
    if len(jobs) != len(response["jobs"]):
        return None

    def passed_job(name: str) -> bool:
        job = jobs[name]
        return (
            passed(job)
            and job["run_id"] == run_id
            and job["run_attempt"] == 1
            and job["head_sha"] == head
            and job["labels"] == ["ubuntu-latest"]
        )

    gate = jobs["CI required"]
    if not all(
        passed_job(name)
        for name in (
            "CI required",
            "Detect operational changes",
            "release-contract / Release contract",
        )
    ):
        return None
    (step,) = (s for s in gate["steps"] if s["name"].startswith("Verify "))
    _, checked, *runtimes = step["name"].split()
    if not passed(step) or checked != tier:
        return None
    commit = api(f"git/commits/{merge}")
    if (
        commit["sha"] != merge
        or [parent["sha"] for parent in commit["parents"]] != [base, head]
        or commit["tree"]["sha"] != git("rev-parse", "HEAD^{tree}")
    ):
        return None
    evidence = {}
    for (key, name), runtime in zip(REUSABLE.items(), runtimes, strict=True):
        if (
            tier == "no-release"
            or (tier == "fast" and key != "frontend")
            or (tier == "full" and not key.startswith("backend-tests-upgrade-"))
        ):
            continue
        if (
            not passed_job(name)
            or not jobs[name]["steps"]
            or not all(map(passed, jobs[name]["steps"]))
            or not re.fullmatch("[0-9a-f]{24}", runtime)
        ):
            return None
        evidence[key] = runtime
    print(f"Verified PR #{pr['number']} CI run {run_id} for {sha}")
    return evidence


def matching_run(base: str, tier: str) -> str | None:
    try:
        evidence = verified_jobs(base, tier)
        if evidence is not None:
            return json.dumps(evidence)
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
    ):
        pass
    print("No matching PR evidence. Running full checks.")
    return None
