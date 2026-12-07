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
        "check_version_bump.py",
        "check_version_consistency.py",
        "extract_release_notes.py",
    ):
        shutil.copy2(ROOT / "tools" / name, tools_dir / name)


def _write_version_surfaces(repo: Path, version: str) -> None:
    files = {
        "VERSION": f"{version}\n",
        "pyproject.toml": (
            f'[project]\nname = "trading-max"\nversion = "{version}"\n'
            '[tool.uv.workspace]\nmembers = ["backend"]\n'
        ),
        "backend/pyproject.toml": (
            f'[project]\nname = "trading-max-backend"\nversion = "{version}"\n'
        ),
        "backend/src/trading_max/__init__.py": f'__version__ = "{version}"\n',
        "package.json": json.dumps({"name": "trading-max", "version": version, "private": True}),
        "apps/web/package.json": json.dumps({"name": "trading-max-web", "version": version}),
        "apps/web/package-lock.json": json.dumps(
            {
                "name": "trading-max-web",
                "version": version,
                "packages": {"": {"name": "trading-max-web", "version": version}},
            }
        ),
        "contracts/openapi.json": json.dumps({"openapi": "3.1.0", "info": {"version": version}}),
        "uv.lock": (
            f'[[package]]\nname = "trading-max"\nversion = "{version}"\n'
            f'[[package]]\nname = "trading-max-backend"\nversion = "{version}"\n'
        ),
    }
    for rel_path, content in files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _run_auto_release_step(
    repo: Path,
    shim_bin: Path,
    output_file: Path,
    step_name: str,
    *,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    output_file.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{shim_bin}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(output_file),
    }
    if extra_env:
        env.update(extra_env)
    completed = subprocess.run(
        ["/bin/bash", "-c", step_script("auto-release.yml", step_name)],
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
    (repo / "VERSION").write_text("1.97.21\n", encoding="utf-8")
    (repo / "README.md").write_text("# Trading Max updated\n", encoding="utf-8")
    (repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.97.21] - 2026-12-07\n\n### Changed\n\n- Docs milestone.\n\n"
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

    _git(repo, "tag", "-a", "v1.97.21", "-m", "Release 1.97.21")
    _git(repo, "push", "origin", "v1.97.21")

    before_product = _git(repo, "rev-parse", "HEAD")
    (repo / "hub" / "backend" / "src").mkdir(parents=True)
    (repo / "hub" / "backend" / "src" / "app.py").write_text("OK = True\n", encoding="utf-8")
    (repo / "VERSION").write_text("1.97.22\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "product change")
    _git(repo, "push", "origin", "main")
    res_product, out_product = _run_auto_release_decision(
        repo, shim_bin, output_file, before_sha=before_product
    )
    assert res_product.returncode == 0, res_product.stderr
    assert out_product["should_release"] == "true"


def test_auto_release_recovers_untagged_product_release_after_ci_fix_push(tmp_path: Path):
    shim_bin = tmp_path / "bin"
    shim_bin.mkdir()
    (shim_bin / "python").symlink_to(sys.executable)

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
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "tag", "-a", "v1.97.20", "-m", "Release 1.97.20")
    _git(repo, "push", "-u", "origin", "main", "--tags")
    baseline_sha = _git(repo, "rev-parse", "HEAD")

    output_file = tmp_path / "github-output"

    (repo / "hub" / "backend" / "src").mkdir(parents=True)
    (repo / "hub" / "backend" / "src" / "app.py").write_text("OK = True\n", encoding="utf-8")
    (repo / "VERSION").write_text("1.97.21\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "product bump 1.97.21")
    _git(repo, "push", "origin", "main")
    product_sha = _git(repo, "rev-parse", "HEAD")

    res_push1, out_push1 = _run_auto_release_decision(
        repo, shim_bin, output_file, event_name="push", before_sha=baseline_sha
    )
    assert res_push1.returncode == 0, res_push1.stderr
    assert out_push1["should_release"] == "true"

    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "fix CI while 1.97.21 still untagged")
    _git(repo, "push", "origin", "main")
    ci_fix_sha = _git(repo, "rev-parse", "HEAD")

    res_push2, out_push2 = _run_auto_release_decision(
        repo, shim_bin, output_file, event_name="push", before_sha=product_sha
    )
    assert res_push2.returncode == 0, res_push2.stderr
    assert out_push2["should_release"] == "true"

    res_dispatch, out_dispatch = _run_auto_release_decision(
        repo, shim_bin, output_file, event_name="workflow_dispatch", before_sha=""
    )
    assert res_dispatch.returncode == 0, res_dispatch.stderr
    assert out_dispatch["should_release"] == "true"

    _git(repo, "tag", "-a", "v1.97.21", "-m", "Release 1.97.21")
    _git(repo, "push", "origin", "v1.97.21")

    (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI v2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "follow-up CI change after tag exists")
    _git(repo, "push", "origin", "main")

    res_push3, out_push3 = _run_auto_release_decision(
        repo, shim_bin, output_file, event_name="push", before_sha=ci_fix_sha
    )
    assert res_push3.returncode == 0, res_push3.stderr
    assert out_push3["should_release"] == "false"


def test_auto_release_validate_is_idempotent_across_concurrent_runs(tmp_path: Path):
    shim_bin = tmp_path / "bin"
    shim_bin.mkdir()
    (shim_bin / "python").symlink_to(sys.executable)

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
    _write_version_surfaces(repo, "1.97.20")
    (repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.97.20] - 2026-12-07\n\n### Fixed\n\n- Baseline.\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "baseline 1.97.20")
    _git(repo, "tag", "-a", "v1.97.20", "-m", "Release 1.97.20")
    _git(repo, "push", "-u", "origin", "main", "--tags")
    commit_a = _git(repo, "rev-parse", "HEAD")

    _write_version_surfaces(repo, "1.97.21")
    (repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.97.21] - 2026-12-07\n\n### Fixed\n\n- Product fix.\n\n"
        "## [1.97.20] - 2026-12-07\n\n### Fixed\n\n- Baseline.\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "product 1.97.21")
    commit_b = _git(repo, "rev-parse", "HEAD")

    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "ci fix 1.97.21")
    commit_c = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "origin", "main")

    output_file = tmp_path / "validate-output"

    _git(repo, "tag", "-a", "v1.97.21", commit_c, "-m", "Release 1.97.21 at C")
    _git(repo, "push", "origin", "refs/tags/v1.97.21")
    _git(repo, "checkout", "--quiet", commit_b)

    res_desc, out_desc = _run_auto_release_step(
        repo, shim_bin, output_file, "Validate releasable main commit"
    )
    assert res_desc.returncode == 0, res_desc.stderr
    assert out_desc["release"] == "false"

    res_dec_desc, out_dec_desc = _run_auto_release_decision(
        repo, shim_bin, output_file, event_name="push", before_sha=commit_a
    )
    assert res_dec_desc.returncode == 0, res_dec_desc.stderr
    assert out_dec_desc["should_release"] == "false"

    _git(repo, "push", "origin", ":refs/tags/v1.97.21")
    _git(repo, "tag", "-d", "v1.97.21")
    _git(repo, "tag", "-a", "v1.97.21", commit_b, "-m", "Release 1.97.21 at B")
    _git(repo, "push", "origin", "refs/tags/v1.97.21")
    _git(repo, "checkout", "--quiet", commit_c)

    res_anc, out_anc = _run_auto_release_step(
        repo, shim_bin, output_file, "Validate releasable main commit"
    )
    assert res_anc.returncode == 0, res_anc.stderr
    assert out_anc["release"] == "false"

    _git(repo, "push", "origin", ":refs/tags/v1.97.21")
    _git(repo, "tag", "-d", "v1.97.21")
    _git(repo, "checkout", "--quiet", "-b", "side-branch", commit_a)
    (repo / "SIDE.txt").write_text("unrelated\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "unrelated side commit")
    _git(repo, "tag", "-a", "v1.97.21", "-m", "Unrelated tag")
    _git(repo, "push", "origin", "refs/tags/v1.97.21")
    _git(repo, "checkout", "--quiet", commit_b)

    res_unrelated, _ = _run_auto_release_step(
        repo, shim_bin, output_file, "Validate releasable main commit"
    )
    assert res_unrelated.returncode != 0

    _git(repo, "push", "origin", ":refs/tags/v1.97.21")
    _git(repo, "tag", "-d", "v1.97.21")

    racer = tmp_path / "racer"
    _git(tmp_path, "clone", "--quiet", origin.as_uri(), str(racer))
    _git(racer, "config", "user.name", "Racer")
    _git(racer, "config", "user.email", "racer@example.org")
    _git(racer, "config", "commit.gpgsign", "false")

    real_git = shutil.which("git")
    assert real_git is not None
    race_bin = tmp_path / "race-bin"
    race_bin.mkdir()
    (race_bin / "python").symlink_to(sys.executable)
    race_flag = tmp_path / "raced"
    git_wrapper = race_bin / "git"
    git_wrapper.write_text(
        f"#!/bin/sh\n"
        f'if [ "$1" = "push" ] && [ ! -f "{race_flag}" ]; then\n'
        f'  touch "{race_flag}"\n'
        f'  "{real_git}" -C "{racer}" tag -a v1.97.21 "{commit_c}" -m "Concurrent tag"\n'
        f'  "{real_git}" -C "{racer}" push origin refs/tags/v1.97.21 >/dev/null 2>&1\n'
        f"fi\n"
        f'exec "{real_git}" "$@"\n',
        encoding="utf-8",
    )
    git_wrapper.chmod(0o700)

    res_race, out_race = _run_auto_release_step(
        repo, race_bin, output_file, "Validate releasable main commit"
    )
    assert res_race.returncode == 0, res_race.stderr
    assert out_race["release"] == "false"
    assert _git(repo, "rev-list", "-n", "1", "refs/tags/v1.97.21") == commit_c

    _git(repo, "push", "origin", ":refs/tags/v1.97.21")
    _git(repo, "tag", "-d", "v1.97.21")
    fail_bin = tmp_path / "fail-bin"
    fail_bin.mkdir()
    (fail_bin / "python").symlink_to(sys.executable)
    fail_git = fail_bin / "git"
    fail_git.write_text(
        f"#!/bin/sh\n"
        f'if [ "$1" = "push" ]; then\n'
        f'  echo "simulated network failure" >&2\n'
        f"  exit 1\n"
        f"fi\n"
        f'exec "{real_git}" "$@"\n',
        encoding="utf-8",
    )
    fail_git.chmod(0o700)

    res_fail, _ = _run_auto_release_step(
        repo, fail_bin, output_file, "Validate releasable main commit"
    )
    assert res_fail.returncode != 0


def test_ci_and_security_workflows_cover_isolated_admin_without_conflicting_job_names():
    ci_workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    security_workflow = yaml.safe_load(
        (ROOT / ".github/workflows/security.yml").read_text(encoding="utf-8")
    )
    auto_release_text = (ROOT / ".github/workflows/auto-release.yml").read_text(encoding="utf-8")

    admin_job = ci_workflow["jobs"]["admin"]
    assert admin_job["name"] not in auto_release_text
    admin_steps_text = "\n".join(step.get("run", "") for step in admin_job["steps"])
    assert "uv workspace list" in admin_steps_text
    assert "uv lock --check --project admin" in admin_steps_text
    assert "uv sync --locked --project admin" in admin_steps_text
    assert "uv run --no-sync --project admin" in admin_steps_text
    assert "trading_max" in admin_steps_text
    assert "trading_max_api" in admin_steps_text

    dep_audit = security_workflow["jobs"]["dependency-audit"]
    assert dep_audit["name"] == "Dependency audit"
    audit_text = "\n".join(step.get("run", "") for step in dep_audit["steps"])
    assert "uv lock --check --project admin" in audit_text
    assert "uv export --project admin --all-groups --no-emit-project --locked" in audit_text
    assert "pip-audit" in audit_text


def _copy_admin_workspace_fixture(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "pyproject.toml", dest / "pyproject.toml")
    (dest / "backend").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "backend/pyproject.toml", dest / "backend/pyproject.toml")
    shutil.copytree(
        ROOT / "admin",
        dest / "admin",
        ignore=shutil.ignore_patterns(".venv", ".pytest_cache", ".ruff_cache", "__pycache__"),
    )


def _clean_uv_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    if extra:
        env.update(extra)
    return env


def test_ci_admin_isolation_step_enforces_lockfile_and_root_workspace_exclusion(tmp_path: Path):
    script = step_script("ci.yml", "Sync, test, and verify admin isolation")
    env = _clean_uv_env()

    clean_repo = tmp_path / "clean"
    _copy_admin_workspace_fixture(clean_repo)
    clean_res = subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=clean_repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert clean_res.returncode == 0, clean_res.stderr

    stale_lock_repo = tmp_path / "stale-lock"
    _copy_admin_workspace_fixture(stale_lock_repo)
    admin_pyproject = stale_lock_repo / "admin" / "pyproject.toml"
    admin_pyproject.write_text(
        admin_pyproject.read_text(encoding="utf-8").replace(
            "dependencies = []", 'dependencies = ["packaging"]'
        ),
        encoding="utf-8",
    )
    stale_res = subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=stale_lock_repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert stale_res.returncode != 0

    explicit_member_repo = tmp_path / "explicit-member"
    _copy_admin_workspace_fixture(explicit_member_repo)
    root_pyproject = explicit_member_repo / "pyproject.toml"
    root_pyproject.write_text(
        root_pyproject.read_text(encoding="utf-8").replace(
            'members = ["backend"]', 'members = ["backend", "admin"]'
        ),
        encoding="utf-8",
    )
    explicit_res = subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=explicit_member_repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert explicit_res.returncode != 0

    glob_member_repo = tmp_path / "glob-member"
    _copy_admin_workspace_fixture(glob_member_repo)
    glob_pyproject = glob_member_repo / "pyproject.toml"
    glob_pyproject.write_text(
        glob_pyproject.read_text(encoding="utf-8").replace(
            'members = ["backend"]', 'members = ["backend", "a*"]'
        ),
        encoding="utf-8",
    )
    glob_res = subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=glob_member_repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert glob_res.returncode != 0


def test_security_admin_audit_step_enforces_lockfile_and_audits_dev_dependencies(tmp_path: Path):
    script = step_script("security.yml", "Audit admin Python dependencies")

    shim_bin = tmp_path / "bin"
    shim_bin.mkdir()
    audit_log = tmp_path / "pip-audit.log"
    pip_audit_shim = shim_bin / "pip-audit"
    pip_audit_shim.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$@" > "$AUDIT_LOG"\n',
        encoding="utf-8",
    )
    pip_audit_shim.chmod(0o700)

    clean_repo = tmp_path / "clean"
    _copy_admin_workspace_fixture(clean_repo)
    runner_temp = tmp_path / "runner-temp-clean"
    runner_temp.mkdir()
    clean_res = subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=clean_repo,
        env=_clean_uv_env(
            {
                "PATH": f"{shim_bin}{os.pathsep}{os.environ['PATH']}",
                "RUNNER_TEMP": str(runner_temp),
                "AUDIT_LOG": str(audit_log),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert clean_res.returncode == 0, clean_res.stderr
    assert audit_log.exists(), "pip-audit was not invoked for admin dev dependencies"
    logged_args = audit_log.read_text(encoding="utf-8").splitlines()
    assert "--requirement" in logged_args
    exported = (runner_temp / "admin-audit-requirements.txt").read_text(encoding="utf-8")
    assert "pytest==" in exported
    assert "ruff==" in exported
    assert "trading-max-admin" not in exported

    stale_repo = tmp_path / "stale"
    _copy_admin_workspace_fixture(stale_repo)
    admin_pyproject = stale_repo / "admin" / "pyproject.toml"
    admin_pyproject.write_text(
        admin_pyproject.read_text(encoding="utf-8").replace(
            "dependencies = []", 'dependencies = ["packaging"]'
        ),
        encoding="utf-8",
    )
    stale_log = tmp_path / "pip-audit-stale.log"
    stale_temp = tmp_path / "runner-temp-stale"
    stale_temp.mkdir()
    stale_res = subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=stale_repo,
        env=_clean_uv_env(
            {
                "PATH": f"{shim_bin}{os.pathsep}{os.environ['PATH']}",
                "RUNNER_TEMP": str(stale_temp),
                "AUDIT_LOG": str(stale_log),
            }
        ),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert stale_res.returncode != 0
    assert not stale_log.exists()
