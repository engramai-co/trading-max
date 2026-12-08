"""Run release workflow shell decisions with synthetic GitHub responses."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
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
        ("npm", "/hub/backend/src/trading_max/synthesis/_pi"),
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


def test_auto_release_relaxes_check_wait_and_job_timeout():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/auto-release.yml").read_text(encoding="utf-8")
    )
    release_job = workflow["jobs"]["release"]
    assert release_job["timeout-minutes"] == 40
    assert "deadline=$((SECONDS + 1800))" in step_script(
        "auto-release.yml", "Wait for protected main checks"
    )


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


def _create_admin_workspace_fixture(
    dest: Path,
    members: tuple[str, ...] = ("backend", "services/api"),
) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    members_toml = ", ".join(json.dumps(member) for member in members)
    (dest / "pyproject.toml").write_text(
        "[project]\n"
        'name = "trading-max"\n'
        'version = "0.1.0"\n'
        'requires-python = ">=3.12,<3.13"\n\n'
        "[tool.uv]\n"
        "package = false\n\n"
        "[tool.uv.workspace]\n"
        f"members = [{members_toml}]\n",
        encoding="utf-8",
    )
    for member in members:
        if member == "admin" or any(ch in member for ch in "*?["):
            continue
        member_dir = dest / member
        member_dir.mkdir(parents=True, exist_ok=True)
        package_name = "synthetic-" + member.replace("/", "-")
        (member_dir / "pyproject.toml").write_text(
            "[project]\n"
            f'name = "{package_name}"\n'
            'version = "0.1.0"\n'
            'requires-python = ">=3.12,<3.13"\n',
            encoding="utf-8",
        )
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


@pytest.mark.parametrize(
    ("members", "expected_error"),
    [
        pytest.param(("backend", "services/api"), None, id="normal-legacy-members"),
        pytest.param(("hub/backend", "hub/api"), None, id="normal-hub-members"),
        pytest.param(
            ("backend", "services/api", "admin"),
            "root uv workspace must not include admin",
            id="explicit-admin-legacy",
        ),
        pytest.param(
            ("hub/backend", "hub/api", "admin"),
            "root uv workspace must not include admin",
            id="explicit-admin-hub",
        ),
        pytest.param(
            ("backend", "services/api", "a*"),
            "root uv workspace must not include admin",
            id="glob-admin-legacy",
        ),
        pytest.param(
            ("hub/backend", "hub/api", "a*"),
            "root uv workspace must not include admin",
            id="glob-admin-hub",
        ),
    ],
)
def test_ci_admin_isolation_step_enforces_root_workspace_exclusion(
    tmp_path: Path,
    members: tuple[str, ...],
    expected_error: str | None,
):
    script = step_script("ci.yml", "Sync, test, and verify admin isolation")
    repo = tmp_path / "repo"
    _create_admin_workspace_fixture(repo, members=members)
    result = subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=repo,
        env=_clean_uv_env(),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if expected_error is None:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert expected_error in result.stderr


def test_ci_admin_isolation_step_rejects_stale_lockfile(tmp_path: Path):
    script = step_script("ci.yml", "Sync, test, and verify admin isolation")
    stale_lock_repo = tmp_path / "stale-lock"
    _create_admin_workspace_fixture(stale_lock_repo)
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
        env=_clean_uv_env(),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert stale_res.returncode != 0
    assert "root uv workspace must not include admin" not in stale_res.stderr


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
    _create_admin_workspace_fixture(clean_repo)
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
    _create_admin_workspace_fixture(stale_repo)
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
