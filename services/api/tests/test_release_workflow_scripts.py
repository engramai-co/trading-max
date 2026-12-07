"""Run release workflow shell decisions with synthetic GitHub responses."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]


def step_script(workflow: str, name: str) -> str:
    lines = (ROOT / ".github/workflows" / workflow).read_text().splitlines()
    start = lines.index(f"      - name: {name}")
    run = next(i for i in range(start, len(lines)) if lines[i] == "        run: |") + 1
    end = next(
        (i for i in range(run, len(lines)) if lines[i] and not lines[i].startswith("          ")),
        len(lines),
    )
    return "\n".join(line[10:] for line in lines[run:end])


@pytest.mark.parametrize("operations", ["success", "skipped", "failure"])
def test_auto_release_requires_the_operational_check_to_finish(tmp_path: Path, operations: str):
    if shutil.which("jq") is None:
        pytest.skip("jq is required to exercise the GitHub workflow script")
    results = {
        "Backend (pytest)": "success",
        "Frontend (lint, types, tests, build)": "success",
        "Secret and artifact scan": "success",
        "Dependency audit": "success",
        "Migration and deployment contracts": operations,
    }
    payload = tmp_path / "checks.json"
    payload.write_text(
        json.dumps({"check_runs": [{"name": k, "conclusion": v} for k, v in results.items()]})
    )
    binary = tmp_path / "gh"
    binary.write_text('#!/bin/sh\nexec cat "$SYNTHETIC_CHECK_RUNS"\n')
    binary.chmod(0o700)
    result = subprocess.run(
        ["/bin/bash", "-c", step_script("auto-release.yml", "Wait for protected main checks")],
        env={
            **os.environ,
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "SYNTHETIC_CHECK_RUNS": str(payload),
            "GITHUB_REPOSITORY": "fixture/repository",
            "COMMIT_SHA": "a" * 40,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == (1 if operations == "failure" else 0), result.stderr
    if operations == "failure":
        assert "required check failed: Migration and deployment contracts" in result.stdout


@pytest.mark.parametrize("tag", ["v1.2.3", "main", "v01.2.3", "v1.2.3$(touch injected)"])
def test_release_tag_is_validated_as_data_before_checkout(tmp_path: Path, tag: str):
    output = tmp_path / "output"
    result = subprocess.run(
        ["/bin/bash", "-c", step_script("release.yml", "Resolve release tag")],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "REQUESTED_TAG": tag,
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == (0 if tag == "v1.2.3" else 1), result.stderr
    assert not (tmp_path / "injected").exists()
    if result.returncode == 0:
        assert output.read_text() == f"value={tag}\n"


def _assert_dependabot_7_day_cooldown(text: str) -> list[dict[str, object]]:
    config = yaml.safe_load(text)
    assert isinstance(config, dict)
    updates = config.get("updates")
    assert isinstance(updates, list)
    for entry in updates:
        assert isinstance(entry, dict)
        assert entry.get("cooldown") == {"default-days": 7}
    return updates


def test_dependabot_configures_7_day_cooldown_for_every_managed_ecosystem():
    updates = _assert_dependabot_7_day_cooldown((ROOT / ".github/dependabot.yml").read_text())
    observed = {(entry["package-ecosystem"], entry.get("directory")) for entry in updates}
    expected = {
        ("uv", "/"),
        ("uv", "/admin"),
        ("npm", "/apps/web"),
        ("npm", "/backend/src/trading_max/synthesis/_pi"),
        ("github-actions", "/"),
    }
    assert observed == expected


def test_dependabot_cooldown_check_catches_inline_yaml_mappings():
    text = (ROOT / ".github/dependabot.yml").read_text()
    inline_without_cooldown = (
        text
        + "\n  - {package-ecosystem: npm, directory: /apps/extra, schedule: {interval: weekly}}\n"
    )
    with pytest.raises(AssertionError):
        _assert_dependabot_7_day_cooldown(inline_without_cooldown)


def _git(repo: Path, *args: str) -> str:
    git = shutil.which("git")
    assert git is not None
    completed = subprocess.run(
        [git, *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


def _copy_release_tools(target_repo: Path) -> None:
    tools_dir = target_repo / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    for name in (
        "release_scope.py",
        "check_release_scope.py",
        "release_contract.py",
        "check_release_policy.py",
        "check_changelog_entry.py",
    ):
        shutil.copy2(ROOT / "tools" / name, tools_dir / name)


def _run_auto_release_decision(
    repo: Path,
    shim_bin: Path,
    output_file: Path,
    *,
    event_name: str = "push",
    before_sha: str = "",
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    output_file.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{shim_bin}{os.pathsep}{os.environ['PATH']}",
        "EVENT_NAME": event_name,
        "BEFORE_SHA": before_sha,
        "GITHUB_OUTPUT": str(output_file),
    }
    completed = subprocess.run(
        ["/bin/bash", "-c", step_script("auto-release.yml", "Check whether release is needed")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    parsed: dict[str, str] = {}
    for line in output_file.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            parsed[key] = value
    return completed, parsed


def test_auto_release_decides_before_waiting_and_relaxes_timeout(tmp_path: Path):
    workflow_text = (ROOT / ".github/workflows/auto-release.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    release_job = workflow["jobs"]["release"]
    assert release_job["timeout-minutes"] >= 40
    steps = release_job["steps"]
    names = [step.get("name") for step in steps]
    decision_idx = names.index("Check whether release is needed")
    wait_idx = names.index("Wait for protected main checks")
    validate_idx = names.index("Validate releasable main commit")
    assert decision_idx < wait_idx < validate_idx
    assert "steps.decision.outputs.should_release == 'true'" in steps[wait_idx]["if"]
    assert "steps.decision.outputs.should_release == 'true'" in steps[validate_idx]["if"]
    assert "deadline=$((SECONDS + 1800))" in step_script(
        "auto-release.yml", "Wait for protected main checks"
    )

    shim_bin = tmp_path / "bin"
    shim_bin.mkdir()
    python_shim = shim_bin / "python"
    python_shim.symlink_to(sys.executable)

    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.org")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "remote", "add", "origin", origin.as_uri())

    _copy_release_tools(repo)
    (repo / "VERSION").write_text("1.97.20\n", encoding="utf-8")
    (repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.97.20] - 2026-12-07\n\n### Fixed\n\n- Baseline.\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Trading Max\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "tag", "-a", "v1.97.20", "-m", "Release 1.97.20")
    _git(repo, "push", "-u", "origin", "main", "--tags")
    tagged_sha = _git(repo, "rev-parse", "HEAD")

    output_file = tmp_path / "github-output"

    (repo / "admin").mkdir()
    (repo / "admin" / "probe.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "admin only with existing tag")
    _git(repo, "push", "origin", "main")
    res_tagged, out_tagged = _run_auto_release_decision(
        repo, shim_bin, output_file, before_sha=tagged_sha
    )
    assert res_tagged.returncode == 0, res_tagged.stderr
    assert out_tagged["should_release"] == "false"

    before_untagged = _git(repo, "rev-parse", "HEAD")
    (repo / "VERSION").write_text("1.97.21\n", encoding="utf-8")
    (repo / "admin" / "probe.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "non-product admin change without tag")
    _git(repo, "push", "origin", "main")
    res_non_product, out_non_product = _run_auto_release_decision(
        repo, shim_bin, output_file, before_sha=before_untagged
    )
    assert res_non_product.returncode == 0, res_non_product.stderr
    assert out_non_product["should_release"] == "false"

    before_doc_release = _git(repo, "rev-parse", "HEAD")
    (repo / "VERSION").write_text("1.97.22\n", encoding="utf-8")
    (repo / "README.md").write_text("# Trading Max updated\n", encoding="utf-8")
    (repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.97.22] - 2026-12-07\n\n### Changed\n\n- Docs milestone.\n\n"
        "## [1.97.20] - 2026-12-07\n\n### Fixed\n\n- Baseline.\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "explicit documentation release")
    _git(repo, "push", "origin", "main")
    res_doc, out_doc = _run_auto_release_decision(
        repo, shim_bin, output_file, before_sha=before_doc_release
    )
    assert res_doc.returncode == 0, res_doc.stderr
    assert out_doc["should_release"] == "true"

    before_product = _git(repo, "rev-parse", "HEAD")
    (repo / "hub" / "backend" / "src").mkdir(parents=True)
    (repo / "hub" / "backend" / "src" / "app.py").write_text("OK = True\n", encoding="utf-8")
    (repo / "VERSION").write_text("1.97.23\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "product change")
    _git(repo, "push", "origin", "main")
    res_product, out_product = _run_auto_release_decision(
        repo, shim_bin, output_file, before_sha=before_product
    )
    assert res_product.returncode == 0, res_product.stderr
    assert out_product["should_release"] == "true"


def test_ci_and_security_workflows_cover_isolated_admin_without_conflicting_job_names():
    ci_workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    security_workflow = yaml.safe_load(
        (ROOT / ".github/workflows/security.yml").read_text(encoding="utf-8")
    )
    auto_release_text = (ROOT / ".github/workflows/auto-release.yml").read_text(encoding="utf-8")

    admin_job = ci_workflow["jobs"]["admin"]
    assert admin_job["name"] not in auto_release_text
    admin_steps_text = "\n".join(step.get("run", "") for step in admin_job["steps"])
    assert "uv sync --frozen --project admin" in admin_steps_text
    assert "trading_max" in admin_steps_text
    assert "trading_max_api" in admin_steps_text

    dep_audit = security_workflow["jobs"]["dependency-audit"]
    assert dep_audit["name"] == "Dependency audit"
    audit_text = "\n".join(step.get("run", "") for step in dep_audit["steps"])
    assert "uv export --project admin --no-dev --no-emit-project --frozen" in audit_text
    assert "pip-audit" in audit_text
