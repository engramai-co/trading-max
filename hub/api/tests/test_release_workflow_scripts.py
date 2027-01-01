"""Run release workflow shell decisions with synthetic GitHub responses."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
import yaml

from tools import ci_reuse, ci_scope, run_ci_pytest, verify_release_ci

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


def test_weekly_mutation_workspace_collects_money_tests(tmp_path):
    script = step_script("weekly-money-mutations.yml", "Mutate one money module")
    prepare, run, _ = script.partition("mutmut run")
    assert run
    result = subprocess.run(
        [
            "/bin/bash",
            "-ec",
            prepare + "python -I -m pytest --collect-only -q hub/backend/tests/unit",
        ],
        cwd=ROOT,
        env={**os.environ, "RUNNER_TEMP": str(tmp_path), "MODULE": "domain/broker_balance"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    collected = {line.split("::")[0] for line in result.stdout.splitlines() if "::" in line}
    assert "hub/backend/tests/unit/test_nav_stage.py" in collected
    assert len(collected) >= 14


@pytest.mark.parametrize(
    ("module", "counts", "tool_exit", "expected_exit"),
    [
        ("analytics/diluted_cost", {"killed": 79, "survived": 21, "total": 100}, 0, 1),
        ("analytics/diluted_cost", {"killed": 80, "survived": 20, "total": 100}, 0, 0),
        ("domain/broker_balance", {"killed": 79, "survived": 21, "total": 100}, 0, 1),
        ("domain/broker_balance", {"killed": 80, "survived": 20, "total": 100}, 0, 0),
        (
            "analytics/historical_nav",
            {"killed": 74, "survived": 21, "no_tests": 1, "total": 96},
            0,
            0,
        ),
        ("analytics/ledger", {"killed": 0, "survived": 0, "total": 0}, 0, 1),
        ("analytics/ledger", {"killed": 0, "survived": 0, "no_tests": 10, "total": 10}, 0, 1),
        ("analytics/ledger", {"killed": 1, "survived": 0, "total": 10}, 0, 1),
        ("analytics/ledger", {"killed": 0, "survived": 10, "total": 10}, 0, 0),
        ("analytics/ledger", {"killed": 0, "survived": 10, "total": 10}, 2, 2),
    ],
)
def test_weekly_mutation_score_gate(tmp_path, module, counts, tool_exit, expected_exit):
    stats = tmp_path / "money/mutants/mutmut-cicd-stats.json"
    stats.parent.mkdir(parents=True)
    stats.write_text(json.dumps(counts))
    summary = tmp_path / "summary"
    script = step_script("weekly-money-mutations.yml", "Mutate one money module")
    result = subprocess.run(
        ["/bin/bash", "-ec", f"mutmut() {{ return {tool_exit}; }}\n{script}"],
        cwd=ROOT,
        env={
            **os.environ,
            "RUNNER_TEMP": str(tmp_path),
            "MODULE": module,
            "GITHUB_STEP_SUMMARY": str(summary),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == expected_exit, result.stderr
    if expected_exit == 0 or module in {"analytics/diluted_cost", "domain/broker_balance"}:
        killed, total = counts["killed"], counts["total"]
        assert f"{module} killed {killed}/{total} ({killed / total:.2%})" in summary.read_text()
        assert json.loads(stats.read_text())["score_percent"] == round(100 * killed / total, 2)
    else:
        assert not summary.exists()


@pytest.mark.parametrize(
    ("repo", "is_fork", "git_ref", "tag", "expected_ok"),
    [
        ("engramai-co/trading-max", "false", "refs/tags/v1.2.3", "v1.2.3", True),
        ("engramai-co/trading-max", "true", "refs/tags/v1.2.3", "v1.2.3", False),
        ("someone-else/trading-max", "false", "refs/tags/v1.2.3", "v1.2.3", False),
        ("engramai-co/trading-max", "false", "refs/heads/main", "v1.2.3", False),
        ("engramai-co/trading-max", "false", "refs/tags/v1.2.4", "v1.2.3", False),
        ("engramai-co/trading-max", "false", "refs/tags/main", "main", False),
        ("engramai-co/trading-max", "false", "refs/tags/v01.2.3", "v01.2.3", False),
        (
            "engramai-co/trading-max",
            "false",
            "refs/tags/v1.2.3$(touch injected)",
            "v1.2.3$(touch injected)",
            False,
        ),
    ],
)
def test_release_tag_is_validated_as_data_before_checkout(
    tmp_path: Path,
    repo: str,
    is_fork: str,
    git_ref: str,
    tag: str,
    expected_ok: bool,
):
    output = tmp_path / "output"
    result = subprocess.run(
        ["/bin/bash", "-c", step_script("release.yml", "Resolve release tag")],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REPOSITORY": repo,
            "REPOSITORY_FORK": is_fork,
            "GITHUB_REF": git_ref,
            "REQUESTED_TAG": tag,
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == (0 if expected_ok else 1), result.stderr
    assert not (tmp_path / "injected").exists()
    if expected_ok:
        assert output.read_text() == f"value={tag}\n"


@pytest.mark.parametrize(
    ("repo", "is_fork", "sha", "tag", "mode", "expected_ok"),
    [
        ("engramai-co/trading-max", "false", "a" * 40, "v1.2.3", "publish", True),
        ("engramai-co/trading-max", "false", "a" * 40, "v1.2.3", "verify", True),
        ("engramai-co/trading-max", "true", "a" * 40, "v1.2.3", "publish", False),
        ("someone-else/trading-max", "false", "a" * 40, "v1.2.3", "publish", False),
        ("engramai-co/trading-max", "false", "A" * 40, "v1.2.3", "publish", False),
        ("engramai-co/trading-max", "false", "a" * 39, "v1.2.3", "publish", False),
        (
            "engramai-co/trading-max",
            "false",
            "a" * 40 + "$(touch injected)",
            "v1.2.3",
            "publish",
            False,
        ),
        ("engramai-co/trading-max", "false", "a" * 40, "main", "publish", False),
        ("engramai-co/trading-max", "false", "a" * 40, "v01.2.3", "publish", False),
        (
            "engramai-co/trading-max",
            "false",
            "a" * 40,
            "v1.2.3$(touch injected)",
            "publish",
            False,
        ),
        ("engramai-co/trading-max", "false", "a" * 40, "v1.2.3", "", False),
        ("engramai-co/trading-max", "false", "a" * 40, "v1.2.3", "skip", False),
        ("engramai-co/trading-max", "false", "a" * 40, "v1.2.3", "tag", False),
        (
            "engramai-co/trading-max",
            "false",
            "a" * 40,
            "v1.2.3",
            "verify$(touch injected)",
            False,
        ),
    ],
)
def test_publish_release_inputs_are_validated_as_data_before_checkout(
    tmp_path: Path,
    repo: str,
    is_fork: str,
    sha: str,
    tag: str,
    mode: str,
    expected_ok: bool,
):
    output = tmp_path / "output"
    result = subprocess.run(
        ["/bin/bash", "-c", step_script("publish-release.yml", "Validate release inputs")],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_REPOSITORY": repo,
            "REPOSITORY_FORK": is_fork,
            "REQUESTED_SHA": sha,
            "REQUESTED_TAG": tag,
            "REQUESTED_MODE": mode,
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == (0 if expected_ok else 1), result.stderr
    assert not (tmp_path / "injected").exists()
    if expected_ok:
        assert output.read_text() == f"sha={sha}\ntag={tag}\nmode={mode}\n"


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


def test_ci_and_security_workflows_cover_isolated_admin_and_preserve_security_job_names():
    ci_workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    security_workflow = yaml.safe_load(
        (ROOT / ".github/workflows/security.yml").read_text(encoding="utf-8")
    )

    admin_job = ci_workflow["jobs"]["admin"]
    assert admin_job["name"] == "Admin (isolated)"
    admin_steps_text = "\n".join(step.get("run", "") for step in admin_job["steps"])
    assert "uv workspace list" in admin_steps_text
    assert "uv lock --check --project admin" in admin_steps_text
    assert "uv sync --locked --project admin" in admin_steps_text
    assert "uv run --no-sync --project admin" in admin_steps_text
    assert "trading_max" in admin_steps_text
    assert "trading_max_api" in admin_steps_text

    for workflow in (ci_workflow, security_workflow):
        secret_scan = workflow["jobs"]["secret-scan"]
        assert secret_scan["name"] == "Secret and artifact scan"
        dep_audit = workflow["jobs"]["dependency-audit"]
        assert dep_audit["name"] == "Dependency audit"
        audit_text = "\n".join(step.get("run", "") for step in dep_audit["steps"])
        assert "uv lock --check --project admin" in audit_text
        assert "uv export --project admin --all-groups --no-emit-project --locked" in audit_text
        assert "pip-audit" in audit_text

    for key in ("secret-scan", "dependency-audit"):
        assert ci_workflow["jobs"][key] == {
            **security_workflow["jobs"][key],
            "if": ci_workflow["jobs"]["changes"]["if"],
        }

    security_triggers = security_workflow[True]
    assert set(security_triggers.keys()) == {"schedule", "workflow_dispatch"}
    assert "push" not in security_triggers
    assert "pull_request" not in security_triggers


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


@pytest.mark.parametrize("workflow", ["ci.yml", "security.yml"])
def test_security_admin_audit_step_enforces_lockfile_and_audits_dev_dependencies(
    tmp_path: Path,
    workflow: str,
):
    script = step_script(workflow, "Audit admin Python dependencies")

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
    assert logged_args[logged_args.index("--format") + 1] == "json"
    assert logged_args[logged_args.index("--output") + 1] == str(
        runner_temp / "admin-python-audit.json"
    )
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


def test_workflow_concurrency_groups_avoid_cancelling_main_and_release_runs():
    ci_workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    group = ci_workflow["concurrency"]["group"]
    assert group.startswith("ci-${{ github.event_name }}-${{ github.event_name == 'pull_request'")
    assert group.endswith("&& github.ref || github.sha }}-${{ inputs.e2e_only || false }}")
    jobs = ci_workflow["jobs"]
    labels = """fromJSON('["hotfix:no-release","release:documentation","api-break-approved","ci:full"]')"""
    assert f"(!github.event.label.name || contains({labels}, github.event.label.name))" in group
    assert (
        f"(!github.event.label.name || contains({labels}, github.event.label.name))"
        in jobs["changes"]["if"]
    )
    assert (
        f"github.event.label.name && !contains({labels}, github.event.label.name) && 'Ignored label' || 'CI required'"
        in jobs["required"]["name"]
    )
    assert (
        f"(!github.event.label.name || contains({labels}, github.event.label.name))"
        in jobs["required"]["if"]
    )
    assert ci_workflow["concurrency"]["cancel-in-progress"] == (
        "${{ github.event_name == 'pull_request' }}"
    )

    security_workflow = yaml.safe_load(
        (ROOT / ".github/workflows/security.yml").read_text(encoding="utf-8")
    )
    assert security_workflow["concurrency"] == {
        "group": "security-${{ github.sha }}",
        "cancel-in-progress": False,
    }

    release_workflow = yaml.safe_load(
        (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    )
    assert release_workflow["concurrency"] == {
        "group": "release-${{ inputs.tag }}",
        "cancel-in-progress": False,
    }

    publish_workflow = yaml.safe_load(
        (ROOT / ".github/workflows/publish-release.yml").read_text(encoding="utf-8")
    )
    assert publish_workflow["jobs"]["publish"]["concurrency"] == {
        "group": "publish-release",
        "cancel-in-progress": False,
        "queue": "max",
    }


@pytest.mark.parametrize("host", ["azure", "aws", "no_archive", "no_list"])
def test_browser_packages_prefer_the_hosted_ubuntu_archive_only_for_azure(tmp_path, host):
    script = step_script("ci.yml", "Install browser system dependencies")
    script = script.replace("/etc/apt/apt-mirrors.txt", "apt-mirrors.txt")
    script = script.replace("${{ matrix.project == 'mobile' && 'webkit' || '' }}", "webkit")
    first = "us-east-2.ec2" if host == "aws" else "azure"
    original = f"http://{first}.archive.ubuntu.com/ubuntu/\tpriority:1\n"
    if host != "no_archive":
        original += "https://archive.ubuntu.com/ubuntu/\tpriority:2\n"
    original += "https://security.ubuntu.com/ubuntu/\tpriority:3\n"
    source = tmp_path / "apt-mirrors.txt"
    if host != "no_list":
        source.write_text(original)
    commands = {
        "sudo": 'exec "$@"',
        "unshare": '[[ "$1 $2 $3" == "--mount --propagation private" ]]; shift 3; exec "$@"',
        "mount": '[[ "$1 $3" == "--bind apt-mirrors.txt" ]]; cat "$2" > mounted',
        "runuser": '[[ "$1 $3" == "-u --" ]]; shift 3; exec "$@"',
        "apps/web/node_modules/.bin/playwright": 'echo "$@"',
        "apt-get": 'echo "$@"; exit 42',
    }
    for name, command in commands.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/bash\nset -e\n{command}\n")
        path.chmod(0o755)
    result = subprocess.run(
        ["/bin/bash", "-ec", script],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{tmp_path}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 42, result.stderr
    assert result.stdout.splitlines()[-2:] == [
        "install-deps chromium webkit",
        "install -y fonts-inter fonts-noto-cjk poppler-utils",
    ]
    if host != "no_list":
        assert source.read_text() == original
    mounted = tmp_path / "mounted"
    if host == "azure":
        assert mounted.read_text() == original.replace("priority:1", "priority:4")
    else:
        assert not mounted.exists()


def test_ci_required_covers_every_pr_job_and_only_allows_path_skips():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    jobs = ci["jobs"]
    gate = jobs["required"]
    assert gate["name"].endswith("|| 'CI required' }}")
    assert gate["if"].startswith("always() && github.event_name != 'workflow_dispatch'")
    assert set(gate["needs"]) == jobs.keys() - {
        "required",
        "prepare-release",
        "publish-release",
        "e2e-observation",
    }
    e2e = jobs["e2e"]
    assert e2e["needs"] == "changes"
    assert e2e["if"] == "github.event_name == 'pull_request'"
    assert "continue-on-error" not in e2e
    manual = ci[True]["workflow_dispatch"]["inputs"]["e2e_only"]
    assert manual["type"] == "boolean" and manual["default"] is False
    for root in ("admin", "secret-scan", "dependency-audit"):
        assert jobs[root]["if"] == jobs["changes"]["if"]
    assert "github.event_name != 'workflow_dispatch' || !inputs.e2e_only" in jobs["changes"]["if"]
    assert e2e["strategy"] == {
        "fail-fast": False,
        "matrix": {"project": ["desktop", "mobile"], "shard": [1, 2]},
    }
    observation = jobs["e2e-observation"]
    assert observation["if"] == "github.event_name != 'pull_request'"
    assert observation["continue-on-error"] == "${{ !inputs.e2e_only }}"
    assert observation["steps"] == e2e["steps"]
    assert "needs" not in observation
    assert observation["strategy"] == {
        "fail-fast": False,
        "matrix": {
            "project": ["desktop", "mobile"],
            "shard": [1, 2, 3, 4],
            "exclude": [{"project": "desktop", "shard": 4}],
        },
    }
    nightly = yaml.safe_load((ROOT / ".github/workflows/browser-nightly.yml").read_text())
    assert set(nightly[True]) == {"schedule", "workflow_dispatch"}
    assert nightly["jobs"]["nightly"]["runs-on"] == "macos-latest"
    assert "sandbox-exec" in nightly["jobs"]["nightly"]["steps"][-1]["run"]
    assert "e2e" not in jobs["prepare-release"]["needs"]
    assert "unshare --net" in e2e["steps"][-1]["run"]
    assert jobs["release-contract"]["uses"] == "./.github/workflows/release-contract.yml"
    assert {"labeled", "unlabeled"} <= set(ci[True]["pull_request"]["types"])
    action = gate["steps"][0]
    assert action["uses"].startswith("re-actors/alls-green@")
    assert action["with"]["jobs"] == "${{ toJSON(needs) }}"
    assert "allowed-failures" not in action["with"]
    skips = action["with"]["allowed-skips"]
    assert "github.event_name == 'push' && 'release-contract,e2e'" in skips
    assert jobs["release-contract"]["needs"] == "changes"
    assert jobs["release-contract"]["if"] == "github.event_name == 'pull_request'"
    for job_id in set(gate["needs"]) - {"release-contract", "e2e"}:
        if job_id in {"changes", "backend-checks", "secret-scan", "admin", "dependency-audit"}:
            assert job_id not in skips.replace("needs.changes.outputs.", "")
            continue
        condition = jobs[job_id]["if"].removeprefix("always() && ")
        key = condition.split(".")[-1].split()[0]
        assert condition == f"needs.changes.outputs.{key} == 'true'"
        group = skips.split(f"needs.changes.outputs.{key} == 'false' && '")[1].split("'")[0]
        assert job_id in group.split(",")
        if key in {"backend", "frontend", "operations"}:
            assert jobs["changes"]["outputs"][key] == (
                f"${{{{ github.event_name != 'pull_request' || steps.filter.outputs.{key} != 'false' }}}}"
            )
    changes = jobs["changes"]
    assert changes["permissions"] == {
        "contents": "read",
        "pull-requests": "read",
        "actions": "read",
    }
    assert changes["steps"][0]["with"] == {"fetch-depth": 2, "persist-credentials": False}
    assert changes["steps"][-1]["run"] == "python3 -m tools.ci_scope"
    assert (
        changes["steps"][-1]["env"]["GH_TOKEN"]
        == "${{ github.event_name == 'push' && github.token || '' }}"
    )
    script = step_script("ci.yml", "Reject breaking changes")
    assert "git show HEAD^1:contracts/openapi.json" in script
    assert "tufin/oasdiff@sha256:" in script
    assert "--severity-levels /levels.txt" in script
    for rule in (
        "response-optional-property-added",
        "response-property-enum-value-added",
        "response-body-any-of-added",
    ):
        assert rule in script
    assert "fail_on=(--fail-on WARN)" in script
    assert '"${fail_on[@]}" /base.json /revision.json' in script
    step = next(
        s
        for s in yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))[
            "jobs"
        ]["openapi"]["steps"]
        if s.get("name") == "Reject breaking changes"
    )
    assert step["env"]["APPROVED_BREAK"] == (
        "${{ contains(github.event.pull_request.labels.*.name, 'api-break-approved') }}"
    )


def test_ci_splits_backend_jobs_and_preserves_backend_pytest_aggregator():
    ci_workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    security_workflow = yaml.safe_load(
        (ROOT / ".github/workflows/security.yml").read_text(encoding="utf-8")
    )
    jobs = ci_workflow["jobs"]

    expected_backend_jobs = [
        "backend-checks",
        "backend-tests-core",
        "backend-tests-eval",
        "backend-tests-upgrade-1",
        "backend-tests-upgrade-2",
        "backend-tests-upgrade-3",
    ]
    assert "backend-tests-upgrade" not in jobs
    assert [job_id for job_id in jobs if job_id.startswith("backend-")] == expected_backend_jobs
    for job_id in expected_backend_jobs:
        assert job_id in jobs
        assert jobs[job_id]["needs"] == "changes"
        if job_id != "backend-checks":
            assert jobs[job_id]["if"] == "needs.changes.outputs.backend == 'true'"
        assert "strategy" not in jobs[job_id]

    checks_job = jobs["backend-checks"]
    assert checks_job["name"] == "Backend checks"
    checks_runs = [step.get("run", "") for step in checks_job["steps"]]
    checks_text = "\n".join(checks_runs)
    for required_fragment in (
        "tools/check_repository_hygiene.py",
        "tools/check_release_readiness.py",
        "tools/generate_openapi.py --check",
        "uv run ruff check",
        "uv run ruff format --check",
        "tools/check_documentation.py",
        "npm --prefix apps/web ci --ignore-scripts --no-audit --no-fund",
        "tools/check_comments.py",
        "tools/run_ci_pytest.py",
        "--durations=25",
        "hub/backend/tests",
        "import trading_max; import trading_max_api.worker_main",
        "uv build --package trading-max-backend --out-dir dist/backend",
        "tools/check_backend_distribution.py dist/backend",
        "compileall -q hub/backend/src hub/api tools",
    ):
        assert required_fragment in checks_text
    comment_step_idx = next(
        idx for idx, step in enumerate(checks_job["steps"]) if step.get("name") == "Comment ratchet"
    )
    backend_pkg_tests_idx = next(
        idx
        for idx, step in enumerate(checks_job["steps"])
        if step.get("name") == "Backend package tests"
    )
    assert comment_step_idx < backend_pkg_tests_idx
    assert "if" not in checks_job
    assert "if" not in checks_job["steps"][comment_step_idx]
    assert (
        checks_job["steps"][backend_pkg_tests_idx]["if"]
        == "needs.changes.outputs.backend == 'true'"
    )

    core_job = jobs["backend-tests-core"]
    assert core_job["name"] == "Backend tests (core)"
    core_steps = {step.get("name"): step for step in core_job["steps"]}
    core_suite_step = core_steps["Core API test suite"]
    maxai_suite_step = core_steps["MaxAI integration test suite"]
    assert core_suite_step.get("continue-on-error") is not True
    assert maxai_suite_step.get("continue-on-error") is not True

    core_suite_run = core_suite_step.get("run", "")
    assert "tools/run_ci_pytest.py" in core_suite_run
    assert '--label "Backend tests (core $CORE_SHARD/2)"' in core_suite_run
    assert '--shard-index "$CORE_SHARD"' in core_suite_run
    assert "--shard-count 2" in core_suite_run
    assert "--workers 3" in core_suite_run
    assert core_suite_step["env"]["CORE_SHARD"] == "1"
    assert "--durations=25" in core_suite_run
    assert "-- hub/api/tests" in core_suite_run
    assert "--ignore=hub/api/tests/maxai_it" in core_suite_run
    assert "--ignore=hub/api/tests/test_assistant_suite_a.py" in core_suite_run
    assert "--ignore=hub/api/tests/test_assistant_suite_b.py" in core_suite_run
    assert "--ignore=hub/api/tests/test_assistant_eval_harness.py" in core_suite_run
    assert "--ignore=hub/api/tests/test_local_upgrade.py" in core_suite_run
    assert " -n " not in f" {core_suite_run} "

    maxai_suite_run = maxai_suite_step.get("run", "")
    assert "tools/run_ci_pytest.py" in maxai_suite_run
    assert '--label "Backend tests (MaxAI integration)"' in maxai_suite_run
    assert "--durations=0" in maxai_suite_run
    assert "-- hub/api/tests/maxai_it" in maxai_suite_run
    assert "--ignore=" not in maxai_suite_run
    assert " -n " not in f" {maxai_suite_run} "

    eval_job = jobs["backend-tests-eval"]
    assert eval_job["name"] == "Backend tests (eval)"
    other_core = next(
        step for step in eval_job["steps"] if step.get("name") == "Core API test suite"
    )
    assert other_core == {**core_suite_step, "env": {"CORE_SHARD": "2"}}
    eval_step = next(
        step for step in eval_job["steps"] if step.get("name") == "Assistant eval gate test suite"
    )
    assert eval_step["if"] == core_suite_step["if"]
    eval_text = eval_step["run"]
    assert "--shard-index 1 --shard-count 1 --workers 2" in eval_text
    assert "tools/run_ci_pytest.py" in eval_text
    assert "--durations=25" in eval_text
    assert "hub/api/tests/test_assistant_suite_a.py" in eval_text
    assert "hub/api/tests/test_assistant_suite_b.py" in eval_text
    assert "hub/api/tests/test_assistant_eval_harness.py" in eval_text

    expected_upgrade_setup = jobs["backend-tests-upgrade-1"]["steps"][:-1]
    for shard in (1, 2, 3):
        upgrade_job = jobs[f"backend-tests-upgrade-{shard}"]
        assert upgrade_job["name"] == f"Backend tests (upgrade {shard}/3)"
        assert "strategy" not in upgrade_job
        assert upgrade_job["steps"][:-1] == expected_upgrade_setup
        assert any(
            str(step.get("uses", "")).startswith("actions/setup-node@")
            for step in upgrade_job["steps"]
        )
        upgrade_text = "\n".join(step.get("run", "") for step in upgrade_job["steps"])
        assert "refs/tags/v1.97.20:refs/tags/v1.97.20" in upgrade_text
        assert "tools/run_ci_pytest.py" in upgrade_text
        assert f'--label "Backend tests (upgrade {shard}/3)"' in upgrade_text
        assert "--durations=25" in upgrade_text
        assert f"--shard-index {shard}" in upgrade_text
        assert "--shard-count 3" in upgrade_text
        assert "--workers 3" in upgrade_text
        assert "hub/api/tests/test_local_upgrade.py" in upgrade_text

    changes = jobs["changes"]
    assert (
        changes["outputs"]["local_upgrade"]
        == "${{ steps.filter.outputs.local_upgrade != 'false' }}"
    )
    assert (
        changes["outputs"]["openapi"]
        == "${{ github.event_name == 'pull_request' && steps.filter.outputs.openapi != 'false' }}"
    )
    macos = jobs["local-upgrade-macos"]
    assert macos["needs"] == "changes"
    assert macos["if"] == "needs.changes.outputs.local_upgrade == 'true'"
    assert macos["runs-on"] == "macos-latest"
    assert macos["steps"][:-1] == expected_upgrade_setup[:-1]
    assert macos["timeout-minutes"] == 60
    assert macos["strategy"] == {"fail-fast": False, "matrix": {"shard": [1, 2, 3, 4]}}
    assert "continue-on-error" not in macos
    mac_command = macos["steps"][-1]["run"]
    assert "tools/run_ci_pytest.py" in mac_command
    assert "--shard-index ${{ matrix.shard }} --shard-count 4 --workers 2" in mac_command
    assert mac_command.endswith("-- hub/api/tests/test_local_upgrade.py")

    aggregator = jobs["backend"]
    assert aggregator["name"] == "Backend (pytest)"
    assert aggregator["if"] == "always() && needs.changes.outputs.backend == 'true'"
    assert aggregator["needs"] == [*expected_backend_jobs, "changes", "local-upgrade-macos"]
    verify_step = aggregator["steps"][0]
    assert verify_step["env"] == {
        "CHECKS_RESULT": "${{ needs.backend-checks.result }}",
        "CORE_RESULT": "${{ needs.backend-tests-core.result }}",
        "EVAL_RESULT": "${{ needs.backend-tests-eval.result }}",
        "UPGRADE_1_RESULT": "${{ needs.backend-tests-upgrade-1.result }}",
        "UPGRADE_2_RESULT": "${{ needs.backend-tests-upgrade-2.result }}",
        "UPGRADE_3_RESULT": "${{ needs.backend-tests-upgrade-3.result }}",
        "MACOS_UPGRADE_RESULT": "${{ needs.local-upgrade-macos.result }}",
        "MACOS_UPGRADE_REQUIRED": "${{ needs.changes.outputs.local_upgrade }}",
    }

    for workflow in (ci_workflow, security_workflow):
        for job in workflow["jobs"].values():
            for step in job.get("steps", []):
                uses = step.get("uses")
                if not uses:
                    continue
                reference = str(uses).split("@", maxsplit=1)[-1]
                assert len(reference) == 40
                assert all(ch in "0123456789abcdef" for ch in reference)


@pytest.mark.parametrize(
    ("overrides", "expected_rc", "expected_error_label"),
    [
        ({}, 0, None),
        ({"CHECKS_RESULT": "failure"}, 1, "Backend checks"),
        ({"CORE_RESULT": "cancelled"}, 1, "Backend tests (core)"),
        ({"EVAL_RESULT": "skipped"}, 1, "Backend tests (eval)"),
        ({"UPGRADE_1_RESULT": "failure"}, 1, "Backend tests (upgrade 1/3)"),
        ({"UPGRADE_2_RESULT": "cancelled"}, 1, "Backend tests (upgrade 2/3)"),
        ({"UPGRADE_3_RESULT": "skipped"}, 1, "Backend tests (upgrade 3/3)"),
        ({"MACOS_UPGRADE_RESULT": "skipped", "MACOS_UPGRADE_REQUIRED": "false"}, 0, None),
        ({"MACOS_UPGRADE_RESULT": "skipped"}, 1, "Local upgrade (macOS)"),
        ({"MACOS_UPGRADE_RESULT": "failure"}, 1, "Local upgrade (macOS)"),
        ({"CHECKS_RESULT": ""}, 1, "Backend checks"),
        ({"UPGRADE_2_RESULT": None}, 1, "Backend tests (upgrade 2/3)"),
        ({"CORE_RESULT": "fake:success"}, 1, "Backend tests (core)"),
        ({"UPGRADE_3_RESULT": "fake:success"}, 1, "Backend tests (upgrade 3/3)"),
    ],
)
def test_ci_backend_aggregator_requires_every_backend_job_to_succeed(
    overrides: dict[str, str | None],
    expected_rc: int,
    expected_error_label: str | None,
):
    script = step_script("ci.yml", "Verify all backend jobs succeeded")
    env = {
        **os.environ,
        "CHECKS_RESULT": "success",
        "CORE_RESULT": "success",
        "EVAL_RESULT": "success",
        "UPGRADE_1_RESULT": "success",
        "UPGRADE_2_RESULT": "success",
        "UPGRADE_3_RESULT": "success",
        "MACOS_UPGRADE_RESULT": "success",
        "MACOS_UPGRADE_REQUIRED": "true",
    }
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    result = subprocess.run(
        ["/bin/bash", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == expected_rc, result.stderr or result.stdout
    if expected_error_label is not None:
        assert f"::error::{expected_error_label} did not succeed" in result.stdout


def test_run_ci_pytest_shards_partition_deterministically_and_writes_step_summary(tmp_path: Path):
    full = list(range(11))
    shards = [run_ci_pytest.select_shard_indices(11, idx, 3) for idx in (1, 2, 3)]
    assert [len(s) for s in shards] == [4, 4, 3]
    assert sorted(i for s in shards for i in s) == full
    assert len({i for s in shards for i in s}) == 11
    for bad in ((0, 3), (4, 3), (1, 0)):
        with pytest.raises(ValueError):
            run_ci_pytest.select_shard_indices(5, *bad)

    sample = tmp_path / "test_synthetic_shards.py"
    sample.write_text(
        "import pytest\n\n"
        "@pytest.mark.parametrize('n', range(9))\n"
        "def test_ok(n):\n"
        "    assert n >= 0\n\n"
        "@pytest.mark.skip(reason='synthetic skip')\n"
        "def test_skipped():\n"
        "    assert True\n",
        encoding="utf-8",
    )

    def collect_nodeids(*extra_args: str) -> list[str]:
        res = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools" / "run_ci_pytest.py"),
                *extra_args,
                "--",
                "--collect-only",
                "-o",
                "addopts=",
                "-q",
                str(sample),
            ],
            cwd=ROOT,
            env={**os.environ, "GITHUB_STEP_SUMMARY": str(tmp_path / "collect-summary.md")},
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert res.returncode == 0, res.stderr or res.stdout
        return [line.strip() for line in res.stdout.splitlines() if "::" in line]

    all_ids = collect_nodeids()
    assert len(all_ids) == 10
    assert not (tmp_path / "collect-summary.md").exists()

    shard_lists = [
        collect_nodeids("--shard-index", str(idx), "--shard-count", "3") for idx in (1, 2, 3)
    ]
    assert [len(items) for items in shard_lists] == [4, 3, 3]
    combined = [nodeid for items in shard_lists for nodeid in items]
    assert len(combined) == len(all_ids)
    assert set(combined) == set(all_ids)
    for idx, expected in enumerate(shard_lists, start=1):
        for workers in ("2", "3"):
            actual = collect_nodeids(
                "--shard-index", str(idx), "--shard-count", "3", "--workers", workers
            )
            assert Counter(actual) == Counter(expected)
    assert shard_lists == [
        collect_nodeids("--shard-index", str(idx), "--shard-count", "3") for idx in (1, 2, 3)
    ]

    summary_file = tmp_path / "step-summary.md"
    run_res = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools" / "run_ci_pytest.py"),
            "--label",
            "Synthetic shard 1/3",
            "--durations=2",
            "--shard-index",
            "1",
            "--shard-count",
            "3",
            "--",
            str(sample),
        ],
        cwd=ROOT,
        env={**os.environ, "GITHUB_STEP_SUMMARY": str(summary_file)},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert run_res.returncode == 0, run_res.stderr or run_res.stdout
    assert "slowest 2 durations" in run_res.stdout
    summary_text = summary_file.read_text(encoding="utf-8")
    assert "### Synthetic shard 1/3" in summary_text
    assert "Shard 1/3 (4/10 tests)" in summary_text
    assert "exit 0" in summary_text
    table_rows = [
        line
        for line in summary_text.splitlines()
        if line.startswith("| 1 |") or line.startswith("| 2 |") or line.startswith("| 3 |")
    ]
    assert len(table_rows) == 2

    failing = tmp_path / "test_synthetic_fail.py"
    failing.write_text("def test_boom():\n    assert False\n", encoding="utf-8")
    fail_summary = tmp_path / "fail-summary.md"
    fail_res = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools" / "run_ci_pytest.py"),
            "--label",
            "Synthetic failure",
            "--durations=25",
            "--",
            str(failing),
        ],
        cwd=ROOT,
        env={**os.environ, "GITHUB_STEP_SUMMARY": str(fail_summary)},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert fail_res.returncode == 1
    fail_summary_text = fail_summary.read_text(encoding="utf-8")
    assert "### Synthetic failure" in fail_summary_text
    assert "1 failed" in fail_summary_text
    assert "exit 1" in fail_summary_text
    assert "test_boom" in fail_summary_text


def test_upgrade_ports_retry_claimed_numbers_only_in_paired_runs(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from .test_local_upgrade import _free_ports

    probe = Mock()
    probe.getsockname.side_effect = [("127.0.0.1", n) for n in (51000, 51000, 51001, 51000)]
    monkeypatch.setattr("socket.socket", Mock(return_value=probe))
    monkeypatch.setenv("TRADING_MAX_CI_PORT_CLAIMS", str(tmp_path))
    assert _free_ports(1) == [51000]
    assert _free_ports(1) == [51001]
    monkeypatch.delenv("TRADING_MAX_CI_PORT_CLAIMS")
    assert _free_ports(1) == [51000]
    assert probe.close.call_count == 4


@pytest.mark.parametrize("workers,failure", [(2, -1), (2, 0), (2, 2), (3, -1), (3, 4)])
def test_ci_parallel_workers_report_every_summary_and_propagate_failure(tmp_path, workers, failure):
    sample = tmp_path / "test_pair.py"
    sample.write_text(
        "import os\n"
        "from pathlib import Path\n"
        "import pytest\n"
        "@pytest.mark.parametrize('n', range(8))\n"
        "def test_lane(n, tmp_path):\n"
        "    assert Path(os.environ['TRADING_MAX_CI_PORT_CLAIMS']).resolve() == tmp_path.parents[2]\n"
        "    assert n % 2 == 0\n"
        f"    assert n != {failure}\n"
    )
    summary = tmp_path / "pair.md"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools/run_ci_pytest.py"),
            "--workers",
            str(workers),
            "--shard-index",
            "1",
            "--shard-count",
            "2",
            "--summary-file",
            str(summary),
            "--",
            str(sample),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert result.returncode == int(failure >= 0), result.stdout + result.stderr
    body = summary.read_text()
    for index in range(1, 2 * workers, 2):
        count = len(range(index - 1, 8, 2 * workers))
        assert f"Shard {index}/{2 * workers} ({count}/8 tests)" in body
    assert body.count("exit 1") == int(failure >= 0)


@pytest.mark.parametrize("count", [3, 4])
def test_new_upgrade_cases_preserve_existing_shard_assignments(count):
    prefix = "hub/api/tests/test_local_upgrade.py::"
    cases = [f"{prefix}test_restore[case-{i}]" for i in range(24)]
    expanded = [prefix + "test_before_restore", *reversed(cases)]

    def partition(nodeids):
        shards = []
        for shard in range(1, count + 1):
            positions = run_ci_pytest.select_shard_positions(nodeids, shard, count)
            assert positions == sorted(positions)
            for workers in (2, 3):
                selected = [
                    pos
                    for index in range(shard, count * workers + 1, count)
                    for pos in run_ci_pytest.select_shard_positions(nodeids, index, count * workers)
                ]
                assert sorted(selected) == positions
            shards.append([nodeids[i] for i in positions])
        assert Counter(case for shard in shards for case in shard) == Counter(nodeids)
        return shards

    for before, after in zip(partition(cases), partition(expanded), strict=True):
        assert before
        assert [case for case in after if case in cases] == before[::-1]


def test_run_ci_pytest_shards_ignore_collection_order_across_hash_seeds(tmp_path: Path):
    order_a = ["t.py::test_b", "t.py::test_d", "t.py::test_a", "t.py::test_c"]
    order_b = ["t.py::test_c", "t.py::test_b", "t.py::test_a", "t.py::test_d"]
    pos_a = run_ci_pytest.select_shard_positions(order_a, 1, 2)
    pos_b = run_ci_pytest.select_shard_positions(order_b, 1, 2)
    assert [order_a[i] for i in pos_a] == ["t.py::test_a", "t.py::test_c"]
    assert [order_b[i] for i in pos_b] == ["t.py::test_c", "t.py::test_a"]

    sample = tmp_path / "test_set_parametrized_shards.py"
    sample.write_text(
        "import os\n"
        "from pathlib import Path\n"
        "import pytest\n\n"
        "COLORS = list(\n"
        '    {"red", "blue", "green", "yellow", "black", "white", "purple", "pink", "gray"}\n'
        ")\n\n"
        '@pytest.mark.parametrize("color", COLORS)\n'
        "def test_color(color):\n"
        '    log_path = os.environ.get("EXECUTION_ORDER_LOG")\n'
        "    if log_path:\n"
        '        with Path(log_path).open("a", encoding="utf-8") as handle:\n'
        '            handle.write(f"{color}\\n")\n'
        "    assert isinstance(color, str)\n",
        encoding="utf-8",
    )

    def collect_with_seed(seed: str, *extra_args: str) -> list[str]:
        res = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools" / "run_ci_pytest.py"),
                *extra_args,
                "--",
                "--collect-only",
                "-o",
                "addopts=",
                "-q",
                str(sample),
            ],
            cwd=ROOT,
            env={
                **os.environ,
                "PYTHONHASHSEED": seed,
                "GITHUB_STEP_SUMMARY": str(tmp_path / f"collect-{seed}.md"),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert res.returncode == 0, res.stderr or res.stdout
        return [line.strip() for line in res.stdout.splitlines() if "::" in line]

    seeds = ("1", "2", "3")
    unsharded_by_seed = {seed: collect_with_seed(seed) for seed in seeds}
    assert len({tuple(items) for items in unsharded_by_seed.values()}) >= 2
    expected_all = unsharded_by_seed["1"]
    assert len(expected_all) == 9
    for seed in seeds:
        assert set(unsharded_by_seed[seed]) == set(expected_all)

    shard_lists = [
        collect_with_seed(seed, "--shard-index", str(shard_idx), "--shard-count", "3")
        for shard_idx, seed in enumerate(seeds, start=1)
    ]
    assert [len(items) for items in shard_lists] == [3, 3, 3]
    for seed, shard_items in zip(seeds, shard_lists, strict=True):
        selected_set = set(shard_items)
        assert shard_items == [
            nodeid for nodeid in unsharded_by_seed[seed] if nodeid in selected_set
        ]

    combined = [nodeid for items in shard_lists for nodeid in items]
    assert len(combined) == len(expected_all)
    assert len(set(combined)) == len(expected_all)
    assert Counter(combined) == Counter(expected_all)

    order_log = tmp_path / "executed-order.txt"
    run_res = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools" / "run_ci_pytest.py"),
            "--shard-index",
            "1",
            "--shard-count",
            "3",
            "--",
            str(sample),
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "PYTHONHASHSEED": "1",
            "EXECUTION_ORDER_LOG": str(order_log),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "run-summary.md"),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert run_res.returncode == 0, run_res.stderr or run_res.stdout
    executed_colors = order_log.read_text(encoding="utf-8").splitlines()
    expected_colors = [nodeid.rsplit("[", maxsplit=1)[-1].rstrip("]") for nodeid in shard_lists[0]]
    assert executed_colors == expected_colors


def test_ci_publish_release_pipeline_and_reusable_publish_workflow_contracts():
    assert not (ROOT / ".github/workflows/auto-release.yml").exists()

    ci_workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    publish_workflow = yaml.safe_load(
        (ROOT / ".github/workflows/publish-release.yml").read_text(encoding="utf-8")
    )
    release_workflow = yaml.safe_load(
        (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    )

    assert ci_workflow["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert publish_workflow["permissions"] == {"contents": "read"}
    assert release_workflow["permissions"] == {"contents": "read"}

    operations_if = ci_workflow["jobs"]["operations"]["if"]
    assert operations_if == "needs.changes.outputs.operations == 'true'"

    prepare_job = ci_workflow["jobs"]["prepare-release"]
    assert prepare_job["needs"] == ["required"]
    assert prepare_job["permissions"] == {"contents": "write"}
    assert prepare_job["outputs"] == {
        "should_publish": "${{ steps.release.outputs.should_publish }}",
        "action": "${{ steps.release.outputs.action }}",
        "tag": "${{ steps.release.outputs.tag }}",
        "sha": "${{ steps.release.outputs.sha }}",
    }
    for guard in (
        "github.event_name == 'push'",
        "github.ref == 'refs/heads/main'",
        "!github.event.repository.fork",
        "github.repository == 'engramai-co/trading-max'",
    ):
        assert guard in prepare_job["if"]
    assert "always()" not in prepare_job["if"]
    assert "!cancelled() && !failure()" in prepare_job["if"]
    for dependency in prepare_job["needs"]:
        assert f"needs.{dependency}.result == 'success'" in prepare_job["if"]

    ci_publish_job = ci_workflow["jobs"]["publish-release"]
    assert ci_publish_job["name"] == "Publish release"
    assert ci_publish_job["needs"] == "prepare-release"
    assert ci_publish_job["uses"] == "./.github/workflows/publish-release.yml"
    assert ci_publish_job["permissions"] == {
        "contents": "write",
        "id-token": "write",
        "attestations": "write",
    }
    assert ci_publish_job["with"] == {
        "sha": "${{ needs.prepare-release.outputs.sha }}",
        "tag": "${{ needs.prepare-release.outputs.tag }}",
        "mode": (
            "${{ (needs.prepare-release.outputs.action == 'tag' || "
            "needs.prepare-release.outputs.action == 'resume') && 'publish' || "
            "needs.prepare-release.outputs.action }}"
        ),
    }
    for guard in (
        "github.event_name == 'push'",
        "github.ref == 'refs/heads/main'",
        "!github.event.repository.fork",
        "github.repository == 'engramai-co/trading-max'",
        "!cancelled() && !failure()",
        "needs.prepare-release.result == 'success'",
        "needs.prepare-release.outputs.should_publish == 'true'",
    ):
        assert guard in ci_publish_job["if"]

    publish_triggers = publish_workflow[True]
    assert set(publish_triggers.keys()) == {"workflow_call"}
    publish_inputs = publish_triggers["workflow_call"]["inputs"]
    assert set(publish_inputs.keys()) == {"sha", "tag", "mode"}
    assert publish_inputs["sha"]["required"] is True
    assert publish_inputs["tag"]["required"] is True
    assert publish_inputs["mode"]["required"] is True

    publish_job = publish_workflow["jobs"]["publish"]
    for guard in (
        "!github.event.repository.fork",
        "github.repository == 'engramai-co/trading-max'",
    ):
        assert guard in publish_job["if"]
    assert publish_job["concurrency"] == {
        "group": "publish-release",
        "cancel-in-progress": False,
        "queue": "max",
    }
    assert publish_job["permissions"] == {
        "contents": "write",
        "id-token": "write",
        "attestations": "write",
    }
    publish_steps = publish_job["steps"]
    publish_steps_text = "\n".join(step.get("run", "") for step in publish_steps)
    publish_uses = [str(step.get("uses", "")) for step in publish_steps if step.get("uses")]
    publish_script_text = (ROOT / "tools/publish_release.py").read_text(encoding="utf-8")
    assert "pytest" not in publish_steps_text
    assert "npm test" not in publish_steps_text
    assert "npm run lint" not in publish_steps_text
    assert "npm run typecheck" not in publish_steps_text
    assert "--clobber" not in publish_steps_text
    assert "--clobber" not in publish_script_text
    assert "gh release download" not in publish_script_text
    assert '"download"' not in publish_script_text
    assert "Accept: application/octet-stream" in publish_script_text
    assert "repos/{repo}/releases/assets/{asset.asset_id}" in publish_script_text
    assert "repos/{repo}/releases/{release_id}" in publish_script_text
    for removed_lock_fragment in (
        "acquire-lock",
        "release-lock",
        "refs/locks/publish-release",
    ):
        assert removed_lock_fragment not in publish_steps_text
        assert removed_lock_fragment not in publish_script_text
    for expected_fragment in (
        "tools/publish_release.py precheck",
        "tools/check_release_version.py",
        "tools/check_changelog_entry.py",
        "tools/extract_release_notes.py",
        "tools/check_release_readiness.py --public",
        "tools/check_public_history.py",
        "git archive --format=tar.gz",
        "sha256sum",
        "uv sync --all-packages --group dev --frozen",
        "npm ci",
        "npm run build",
        "tools/publish_release.py inspect",
        "tools/publish_release.py publish",
    ):
        assert expected_fragment in publish_steps_text
    assert any(ref.startswith("anchore/sbom-action@") for ref in publish_uses)
    assert any(ref.startswith("actions/attest-build-provenance@") for ref in publish_uses)

    uv_step = next(
        step
        for step in publish_steps
        if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")
    )
    assert uv_step["with"]["enable-cache"] is False

    node_step = next(
        step
        for step in publish_steps
        if str(step.get("uses", "")).startswith("actions/setup-node@")
    )
    assert "cache" not in node_step["with"]
    assert "cache-dependency-path" not in node_step["with"]
    assert node_step["with"]["package-manager-cache"] is False

    sbom_step = next(
        step
        for step in publish_steps
        if str(step.get("uses", "")).startswith("anchore/sbom-action@")
    )
    assert sbom_step["with"]["upload-artifact"] is False
    assert sbom_step["with"]["upload-release-assets"] is False
    assert "artifact-name" not in sbom_step["with"]
    assert (
        sbom_step["with"]["output-file"] == "trading-max-${{ steps.release.outputs.tag }}.spdx.json"
    )

    step_index = {
        step.get("name"): idx for idx, step in enumerate(publish_steps) if step.get("name")
    }
    install = step_index["Install web dependencies for SBOM"]
    build = step_index["Build web for SBOM"]
    assert install < build < step_index["Generate release SBOM"]
    for index, command in (
        (install, "npm ci --ignore-scripts --no-audit --no-fund"),
        (build, "npm run build"),
    ):
        assert publish_steps[index]["working-directory"] == "apps/web"
        assert publish_steps[index]["run"].splitlines() == ["set -euo pipefail", command]

    assert (
        step_index["Pre-check release state and SemVer monotonicity"]
        < step_index["Sync Python dependencies for SBOM"]
    )
    assert step_index["Sync Python dependencies for SBOM"] < step_index["Generate release SBOM"]
    assert "Install ChatGPT device login dependencies for SBOM" not in step_index
    assert step_index["Generate release SBOM"] < step_index["Inspect GitHub release state"]
    assert (
        step_index["Inspect GitHub release state"]
        < step_index["Attest public source bundle provenance"]
    )
    assert (
        step_index["Attest public source bundle provenance"] < step_index["Publish GitHub release"]
    )
    assert "Acquire repository publish lock" not in step_index
    assert "Re-inspect GitHub release state under lock" not in step_index
    assert "Release repository publish lock" not in step_index

    attest_step = publish_steps[step_index["Attest public source bundle provenance"]]
    publish_step = publish_steps[step_index["Publish GitHub release"]]
    assert "steps.release.outputs.mode == 'publish'" in attest_step["if"]
    assert "steps.state.outputs.should_publish == 'true'" in attest_step["if"]
    assert "steps.release.outputs.mode == 'publish'" in publish_step["if"]
    assert "steps.state.outputs.should_publish == 'true'" in publish_step["if"]

    release_triggers = release_workflow[True]
    assert set(release_triggers.keys()) == {"workflow_dispatch"}
    validate_job = release_workflow["jobs"]["validate"]
    assert validate_job["permissions"] == {"contents": "read", "actions": "read"}
    for guard in (
        "!github.event.repository.fork",
        "github.repository == 'engramai-co/trading-max'",
    ):
        assert guard in validate_job["if"]
    validate_steps = validate_job["steps"]
    validate_text = "\n".join(step.get("run", "") for step in validate_steps)
    assert "tools/verify_release_ci.py" in validate_text
    assert "uv run pytest hub/api/tests hub/backend/tests" in validate_text
    assert "npm run build" in validate_text
    validate_index = {
        step.get("name"): idx for idx, step in enumerate(validate_steps) if step.get("name")
    }
    assert validate_index["Verify main CI checks succeeded"] < validate_index["Sync dependencies"]
    release_publish_job = release_workflow["jobs"]["publish"]
    assert release_publish_job["needs"] == "validate"
    assert release_publish_job["uses"] == "./.github/workflows/publish-release.yml"
    for guard in (
        "!github.event.repository.fork",
        "github.repository == 'engramai-co/trading-max'",
    ):
        assert guard in release_publish_job["if"]
    assert release_publish_job["permissions"] == {
        "contents": "write",
        "id-token": "write",
        "attestations": "write",
    }
    assert release_publish_job["with"] == {
        "sha": "${{ needs.validate.outputs.sha }}",
        "tag": "${{ needs.validate.outputs.tag }}",
        "mode": "publish",
    }

    for doc_name in ("CONTRIBUTING.md", "AGENTS.md"):
        doc_text = (ROOT / doc_name).read_text(encoding="utf-8")
        assert "git merge-base --is-ancestor" in doc_text
        assert ".github/workflows/publish-release.yml" in doc_text
        assert "CI-6b" in doc_text

    jobs = ci_workflow["jobs"]
    expected_ci_job_names = {
        jobs[job_id]["name"]
        for job_id in set(jobs["required"]["needs"])
        - {
            "local-upgrade-macos",
            "openapi",
            "e2e",
            "release-contract",
        }
    } | {"CI required"}
    assert len(expected_ci_job_names) == 14
    assert set(verify_release_ci.REQUIRED_CI_JOB_NAMES) == expected_ci_job_names


def _git_cmd(repo: Path, *args: str) -> str:
    git = shutil.which("git")
    assert git is not None
    res = subprocess.run(
        [git, *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _write_version_surfaces(
    repo: Path,
    version: str,
    *,
    changelog_sections: list[tuple[str, str, str]],
) -> None:
    files = {
        "VERSION": f"{version}\n",
        "pyproject.toml": (
            f'[project]\nname = "trading-max"\nversion = "{version}"\n'
            'requires-python = ">=3.12,<3.13"\n'
        ),
        "hub/backend/pyproject.toml": (
            f'[project]\nname = "trading-max-backend"\nversion = "{version}"\n'
        ),
        "hub/api/pyproject.toml": f'[project]\nname = "trading-max-api"\nversion = "{version}"\n',
        "package.json": json.dumps({"name": "trading-max", "version": version}) + "\n",
        "apps/web/package.json": json.dumps({"name": "trading-max-web", "version": version}) + "\n",
        "apps/web/package-lock.json": json.dumps(
            {"name": "trading-max-web", "version": version, "packages": {"": {"version": version}}}
        )
        + "\n",
        "contracts/openapi.json": json.dumps({"info": {"version": version}}) + "\n",
        "uv.lock": (
            f'[[package]]\nname = "trading-max"\nversion = "{version}"\n\n'
            f'[[package]]\nname = "trading-max-backend"\nversion = "{version}"\n\n'
            f'[[package]]\nname = "trading-max-api"\nversion = "{version}"\n'
        ),
        "hub/backend/src/trading_max/__init__.py": f'__version__ = "{version}"\n',
    }
    changelog_blocks = ["# Changelog\n", "## [Unreleased]\n"]
    for rel_version, rel_date, bullet in changelog_sections:
        changelog_blocks.append(f"## [{rel_version}] - {rel_date}\n\n### Fixed\n\n- {bullet}\n")
    files["CHANGELOG.md"] = "\n".join(changelog_blocks)
    for rel_path, content in files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


@pytest.fixture
def ci_base(tmp_path):
    _git_cmd(tmp_path, "init", "--quiet", "-b", "main")
    _git_cmd(tmp_path, "config", "user.name", "Test")
    _git_cmd(tmp_path, "config", "user.email", "test@example.org")
    _write_version_surfaces(tmp_path, "1.0.0", changelog_sections=[])
    _git_cmd(tmp_path, "add", ".")
    _git_cmd(tmp_path, "commit", "--quiet", "-m", "baseline")
    return _git_cmd(tmp_path, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("path", "tier"),
    [
        ("docs/adr/example.md", "no-release"),
        ("apps/web/app/globals.css", "fast"),
        ("apps/web/components/ui/button.tsx", "regular"),
        ("docs/operations/upgrade.md", "regular"),
        ("apps/web/workspace/financial-values.ts", "full"),
        ("apps/web/lib/device-session-server.ts", "full"),
        ("apps/web/tests/fixtures/listing-prices-unavailable.json", "full"),
        ("hub/backend/migrations/002.sql", "full"),
        ("hub/backend/src/trading_max/analytics/historical_nav.py", "full"),
        ("hub/api/trading_max_api/credentials.py", "full"),
        ("deploy/macos/production-smoke.sh", "full"),
        ("deploy/local/upgrade.sh", "full"),
        (".github/workflows/ci.yml", "full"),
        ("admin/uv.lock", "full"),
        ("unclassified", "full"),
    ],
)
def test_plan_requires_a_known_diff_and_never_downgrades_sensitive_paths(
    tmp_path, ci_base, path, tier
):
    target = tmp_path / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("change")
    (tmp_path / "README.md").write_text("docs")
    _git_cmd(tmp_path, "add", ".")
    _git_cmd(tmp_path, "commit", "--quiet", "-m", "change")
    selected = ci_scope.plan(ci_base, cwd=tmp_path)
    assert selected.tier == tier
    assert selected.backend == (tier in {"regular", "full"})
    assert selected.operations == (tier == "full")
    assert selected.frontend == (tier != "no-release")
    assert selected.reuse_upgrades == path.endswith("analytics/historical_nav.py")
    if path in {"deploy/local/upgrade.sh", ".github/workflows/ci.yml", "unclassified"}:
        assert selected.local_upgrade
    assert ci_scope.plan("0" * 40, cwd=tmp_path) == ci_scope.Plan()


def test_plan_ignores_only_the_aligned_product_version(tmp_path, ci_base):
    _write_version_surfaces(tmp_path, "1.0.1", changelog_sections=[])
    _git_cmd(tmp_path, "commit", "--quiet", "-am", "version")
    assert ci_scope.plan(ci_base, cwd=tmp_path).tier == "fast"
    with (tmp_path / "uv.lock").open("a") as f:
        f.write('[[package]]\nname = "another"\nversion = "1.0.1"\n')
    _git_cmd(tmp_path, "commit", "--amend", "--quiet", "-am", "lock")
    assert ci_scope.plan(ci_base, cwd=tmp_path).tier == "full"
    (tmp_path / "README.md").write_text("docs")
    _git_cmd(tmp_path, "add", ".")
    _git_cmd(tmp_path, "commit", "--quiet", "-m", "docs")
    assert ci_scope.plan(ci_base, cwd=tmp_path) == ci_scope.Plan()


def test_scope_verifies_main_exclusions_and_falls_back_when_proof_is_missing(
    tmp_path, ci_base, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "README.md").write_text("docs")
    _git_cmd(tmp_path, "add", ".")
    _git_cmd(tmp_path, "commit", "--quiet", "-m", "docs")
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("BASE_SHA", ci_base)
    monkeypatch.setenv("FORCE_FULL", "false")
    monkeypatch.setattr(ci_reuse, "matching_run", lambda *_: None)
    ci_scope.main()
    assert "tier=full" in output.read_text()
    output.unlink()
    monkeypatch.setattr(ci_reuse, "matching_run", lambda *_: "{}")
    ci_scope.main()
    assert "tier=no-release" in output.read_text()
    monkeypatch.setenv("GITHUB_JOB", "frontend")
    monkeypatch.setenv("TIER", "no-release")
    monkeypatch.setattr(sys, "argv", ["ci_scope.py", "--verify-exclusion"])
    ci_scope.main()
    monkeypatch.setenv("BASE_SHA", "0" * 40)
    with pytest.raises(SystemExit, match="does not exclude"):
        ci_scope.main()


def test_reuse_requires_the_latest_complete_attempt_and_exact_tested_merge(monkeypatch):
    from datetime import UTC, datetime

    base, head, sha, merge, tree = (char * 40 for char in "abcde")
    for key, value in (
        ("GITHUB_SHA", sha),
        ("GITHUB_REF", "refs/heads/main"),
        ("GITHUB_EVENT_NAME", "push"),
        ("GITHUB_RUN_ATTEMPT", "1"),
        ("GITHUB_REPOSITORY", ci_reuse.REPO),
    ):
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(ci_reuse, "git", lambda _, rev: {"HEAD": sha, "HEAD^{tree}": tree}[rev])
    now = datetime.now(UTC).isoformat()
    repo = {"full_name": ci_reuse.REPO}
    pr = {
        "number": 42,
        "merged_at": now,
        "merge_commit_sha": sha,
        "labels": [],
        "base": {"ref": "main", "repo": repo, "sha": base},
        "head": {"sha": head, "repo": repo},
    }
    source = {
        "ref": "refs/pull/42/merge",
        "path": f"{ci_reuse.REPO}/.github/workflows/release-contract.yml@{merge}",
        "sha": merge,
    }
    passed = {"status": "completed", "conclusion": "success"}
    run = {
        **passed,
        "id": 11,
        "run_attempt": 1,
        "event": "pull_request",
        "created_at": now,
        "updated_at": now,
        "path": ".github/workflows/ci.yml",
        "head_sha": head,
        "repository": repo,
        "head_repository": repo,
        "pull_requests": [],
        "referenced_workflows": [
            source,
            {**source, "path": source["path"].replace("release-contract", "publish-release")},
        ],
    }
    commit = {"sha": merge, "parents": [{"sha": base}, {"sha": head}], "tree": {"sha": tree}}
    runtime = {job: str(i) * 24 for i, job in enumerate(ci_reuse.REUSABLE)}
    marker = {**passed, "name": "Verify regular " + " ".join(runtime.values())}
    jobs = [
        {
            **passed,
            "name": name,
            "run_id": 11,
            "run_attempt": 1,
            "head_sha": head,
            "labels": ["ubuntu-latest"],
            "steps": [{**passed, "name": "Test"}],
        }
        for name in (
            "CI required",
            "Detect operational changes",
            "release-contract / Release contract",
            *ci_reuse.REUSABLE.values(),
        )
    ]
    jobs[0]["steps"] = [marker]
    page = {"total_count": len(jobs), "jobs": jobs}
    runs = {"workflow_runs": [run]}
    responses = {
        f"commits/{sha}/pulls": [pr],
        f"actions/workflows/ci.yml/runs?event=pull_request&head_sha={head}&per_page=5": runs,
        "actions/runs/11/attempts/1/jobs?per_page=100": page,
        f"git/commits/{merge}": commit,
    }
    monkeypatch.setattr(ci_reuse, "api", responses.__getitem__)
    assert json.loads(ci_reuse.matching_run(base, "regular")) == runtime
    assert ci_reuse.matching_run(base, "fast") is None
    with monkeypatch.context() as patch:
        ignored = {**run, "id": 12}
        label = {"name": "Ignored label", "status": "completed", "conclusion": "skipped"}
        patch.setitem(runs, "workflow_runs", [ignored, run])
        responses["actions/runs/12/attempts/1/jobs?per_page=100"] = {
            "total_count": 1,
            "jobs": [label],
        }
        assert json.loads(ci_reuse.matching_run(base, "regular")) == runtime
        label["name"] = "CI required"
        assert ci_reuse.matching_run(base, "regular") is None
        ignored["conclusion"] = "failure"
        assert ci_reuse.matching_run(base, "regular") is None
    for tier, keys in (
        ("full", [key for key in runtime if key.startswith("backend-tests-upgrade-")]),
        ("fast", ["frontend"]),
        ("no-release", []),
    ):
        with monkeypatch.context() as patch:
            values = [runtime[key] if key in keys else "-" for key in runtime]
            patch.setitem(marker, "name", f"Verify {tier} " + " ".join(values))
            assert json.loads(ci_reuse.matching_run(base, tier)) == {
                key: runtime[key] for key in keys
            }
    for obj, key, value in (
        (responses, f"commits/{sha}/pulls", [pr, pr]),
        (pr["head"], "repo", {"full_name": "fork/project"}),
        (pr, "merge_commit_sha", merge),
        (pr, "labels", [{"name": "ci:full"}]),
        (run, "head_repository", None),
        (run, "event", "workflow_dispatch"),
        (run, "conclusion", "failure"),
        (run, "path", ".github/workflows/alternate.yml"),
        (run, "created_at", "2000-01-01T00:00:00Z"),
        (run, "run_attempt", 2),
        (source, "ref", "refs/pull/41/merge"),
        (source, "path", "other"),
        (commit, "parents", [{"sha": sha}, {"sha": head}]),
        (commit, "parents", [{"sha": base}, {"sha": sha}]),
        (commit["tree"], "sha", sha),
        (jobs[0], "conclusion", "skipped"),
        (jobs[2], "run_attempt", 2),
        (jobs[3], "labels", ["self-hosted"]),
        (jobs[4]["steps"][0], "conclusion", "skipped"),
        (jobs[-1], "conclusion", "cancelled"),
        (page, "jobs", jobs[:-1]),
        (page, "jobs", [*jobs, jobs[0]]),
        (marker, "name", "Verify regular incomplete"),
    ):
        with monkeypatch.context() as patch:
            patch.setitem(obj, key, value)
            assert ci_reuse.matching_run(base, "regular") is None, (key, value)


def test_reuse_compares_local_runtime_and_defaults_to_running_tests(tmp_path):
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    runtime_step = next(step for step in jobs["frontend"]["steps"] if step.get("id") == "checked")
    for job_id, name in ci_reuse.REUSABLE.items():
        job = jobs[job_id]
        assert job["name"] == name
        assert job["outputs"]["runtime"] == "${{ steps.checked.outputs.runtime }}"
        steps = job["steps"]
        index = next(i for i, step in enumerate(steps) if step.get("id") == "checked")
        assert steps[index]["working-directory"] == "."
        assert steps[index] == runtime_step
        assert steps[index + 1 :]
        assert all(
            step["if"] == "steps.checked.outputs.verified != 'true'" for step in steps[index + 1 :]
        )

    def verify(**extra):
        output = tmp_path / "output"
        output.write_text("")
        env = {
            **os.environ,
            "GITHUB_OUTPUT": str(output),
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_JOB": "frontend",
            "GITHUB_RUN_ATTEMPT": "1",
            "RUNNER_OS": "Linux",
            "RUNNER_ARCH": "X64",
            "ImageOS": "ubuntu24",
            "ImageVersion": "1",
            "HOST": "github-hosted",
            "TIER": "regular",
            "EXPECTED": "",
            **extra,
        }
        subprocess.run(["/bin/bash", "-c", runtime_step["run"]], env=env, check=True)
        return dict(line.split("=", 1) for line in output.read_text().splitlines())

    actual = verify(GITHUB_EVENT_NAME="pull_request")
    assert set(actual) == {"runtime"}
    expected = actual["runtime"]
    assert verify(EXPECTED=expected)["verified"] == "true"
    for override in (
        {"GITHUB_EVENT_NAME": "pull_request"},
        {"ImageVersion": "2"},
        {"HOST": "self-hosted"},
        {"GITHUB_RUN_ATTEMPT": "2"},
        {"TIER": "full", "REUSE_UPGRADES": "true"},
    ):
        assert "verified" not in verify(EXPECTED=expected, **override)


def _commit_and_push_main(repo: Path, message: str) -> str:
    _git_cmd(repo, "add", "-A")
    _git_cmd(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@engramai.co",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        message,
    )
    _git_cmd(repo, "push", "--quiet", "origin", "main")
    return _git_cmd(repo, "rev-parse", "HEAD")


def _create_prepare_release_repo(
    tmp_path: Path,
    version: str,
    *,
    changelog_sections: list[tuple[str, str, str]],
) -> tuple[Path, Path, str]:
    origin = tmp_path / "origin.git"
    origin.mkdir(parents=True)
    _git_cmd(origin, "init", "--bare", "--quiet", "-b", "main")

    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git_cmd(repo, "init", "--quiet", "-b", "main")
    _git_cmd(repo, "remote", "add", "origin", str(origin))
    (repo / "tools").mkdir(parents=True, exist_ok=True)
    for tool_name in ("prepare_release.py", "release_contract.py"):
        shutil.copy2(ROOT / "tools" / tool_name, repo / "tools" / tool_name)
    _write_version_surfaces(repo, version, changelog_sections=changelog_sections)
    sha = _commit_and_push_main(repo, f"release {version}")
    return repo, origin, sha


def _run_ci_prepare_release_step(
    tmp_path: Path,
    repo: Path,
    commit_sha: str,
    releases_payload: object,
    *,
    gh_exit_code: int = 0,
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    shim_dir = tmp_path / "gh-shim"
    shim_dir.mkdir(exist_ok=True)
    payload_file = tmp_path / "releases.json"
    payload_file.write_text(json.dumps(releases_payload), encoding="utf-8")
    gh_bin = shim_dir / "gh"
    gh_bin.write_text(
        "#!/bin/sh\n"
        'if [ "$SYNTHETIC_GH_EXIT" != "0" ]; then\n'
        '  echo "synthetic GitHub API outage" >&2\n'
        '  exit "$SYNTHETIC_GH_EXIT"\n'
        "fi\n"
        'exec cat "$SYNTHETIC_RELEASES_JSON"\n',
        encoding="utf-8",
    )
    gh_bin.chmod(0o700)

    output_file = tmp_path / "github-output.txt"
    if output_file.exists():
        output_file.unlink()
    output_file.touch()

    python_bin_dir = str(Path(sys.executable).parent)
    result = subprocess.run(
        ["/bin/bash", "-c", step_script("ci.yml", "Decide release and create tag")],
        cwd=repo,
        env={
            **os.environ,
            "PATH": f"{shim_dir}{os.pathsep}{python_bin_dir}{os.pathsep}{os.environ['PATH']}",
            "SYNTHETIC_RELEASES_JSON": str(payload_file),
            "SYNTHETIC_GH_EXIT": str(gh_exit_code),
            "GITHUB_REPOSITORY": "engramai-co/trading-max",
            "RELEASE_SHA": commit_sha,
            "GITHUB_OUTPUT": str(output_file),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    parsed_outputs: dict[str, str] = {}
    for line in output_file.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", maxsplit=1)
            parsed_outputs[key] = value
    return result, parsed_outputs


def test_ci_prepare_release_tags_new_version_and_skips_ancestor_commit(tmp_path: Path):
    base_changelog = [("1.2.0", "2026-12-01", "Initial synthetic baseline.")]
    repo, origin, sha_120 = _create_prepare_release_repo(
        tmp_path,
        "1.2.0",
        changelog_sections=base_changelog,
    )
    _git_cmd(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@engramai.co",
        "-c",
        "tag.gpgSign=false",
        "tag",
        "-a",
        "v1.2.0",
        sha_120,
        "-m",
        "Release v1.2.0",
    )
    _git_cmd(repo, "push", "--quiet", "origin", "refs/tags/v1.2.0")

    next_changelog = [
        ("1.2.1", "2026-12-07", "Publish release directly from main CI."),
        *base_changelog,
    ]
    _write_version_surfaces(repo, "1.2.1", changelog_sections=next_changelog)
    sha_121 = _commit_and_push_main(repo, "bump to 1.2.1")

    res_new, out_new = _run_ci_prepare_release_step(
        tmp_path,
        repo,
        sha_121,
        [[{"tag_name": "v1.2.0", "draft": False, "prerelease": False}]],
    )
    assert res_new.returncode == 0, res_new.stdout + res_new.stderr
    assert out_new == {
        "should_publish": "true",
        "action": "tag",
        "tag": "v1.2.1",
        "sha": sha_121,
    }
    assert _git_cmd(origin, "cat-file", "-t", "refs/tags/v1.2.1") == "tag"
    assert _git_cmd(origin, "rev-list", "-n", "1", "refs/tags/v1.2.1") == sha_121
    tag_message = _git_cmd(origin, "tag", "-l", "--format=%(contents)", "v1.2.1")
    assert "Publish release directly from main CI." in tag_message

    (repo / "README.md").write_text("# Docs update\n", encoding="utf-8")
    sha_docs = _commit_and_push_main(repo, "docs only follow-up")
    res_skip, out_skip = _run_ci_prepare_release_step(
        tmp_path,
        repo,
        sha_docs,
        [
            [
                {"tag_name": "v1.2.1", "draft": False, "prerelease": False},
                {"tag_name": "v1.2.0", "draft": False, "prerelease": False},
            ]
        ],
    )
    assert res_skip.returncode == 0, res_skip.stdout + res_skip.stderr
    assert out_skip == {
        "should_publish": "false",
        "action": "skip",
        "tag": "v1.2.1",
        "sha": sha_docs,
    }


@pytest.mark.parametrize(
    ("releases_payload", "expected_should_publish", "expected_action"),
    [
        (
            [[{"tag_name": "v1.2.0", "draft": False, "prerelease": False}]],
            "true",
            "resume",
        ),
        (
            [
                [
                    {"tag_name": "v1.2.1", "draft": True, "prerelease": False},
                    {"tag_name": "v1.2.0", "draft": False, "prerelease": False},
                ]
            ],
            "true",
            "resume",
        ),
        (
            [
                [
                    {"tag_name": "v1.2.1", "draft": False, "prerelease": False},
                    {"tag_name": "v1.2.0", "draft": False, "prerelease": False},
                ]
            ],
            "true",
            "verify",
        ),
    ],
)
def test_ci_prepare_release_resumes_or_verifies_when_tag_already_points_to_head(
    tmp_path: Path,
    releases_payload: object,
    expected_should_publish: str,
    expected_action: str,
):
    repo, origin, sha_121 = _create_prepare_release_repo(
        tmp_path,
        "1.2.1",
        changelog_sections=[("1.2.1", "2026-12-07", "Resume release publication.")],
    )
    _git_cmd(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@engramai.co",
        "-c",
        "tag.gpgSign=false",
        "tag",
        "-a",
        "v1.2.1",
        sha_121,
        "-m",
        "Existing tag at HEAD",
    )
    _git_cmd(repo, "push", "--quiet", "origin", "refs/tags/v1.2.1")
    tag_oid_before = _git_cmd(origin, "rev-parse", "refs/tags/v1.2.1")

    res, outputs = _run_ci_prepare_release_step(tmp_path, repo, sha_121, releases_payload)
    assert res.returncode == 0, res.stdout + res.stderr
    assert outputs == {
        "should_publish": expected_should_publish,
        "action": expected_action,
        "tag": "v1.2.1",
        "sha": sha_121,
    }
    assert _git_cmd(origin, "rev-parse", "refs/tags/v1.2.1") == tag_oid_before


def test_ci_prepare_release_fails_when_tag_points_to_unrelated_commit(tmp_path: Path):
    repo, _origin, sha_main = _create_prepare_release_repo(
        tmp_path,
        "1.2.1",
        changelog_sections=[("1.2.1", "2026-12-07", "Release on main.")],
    )
    _git_cmd(repo, "checkout", "--quiet", "-b", "side")
    (repo / "README.md").write_text("side branch\n", encoding="utf-8")
    _git_cmd(repo, "add", "README.md")
    _git_cmd(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@engramai.co",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        "side commit",
    )
    side_sha = _git_cmd(repo, "rev-parse", "HEAD")
    _git_cmd(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@engramai.co",
        "-c",
        "tag.gpgSign=false",
        "tag",
        "-a",
        "v1.2.1",
        side_sha,
        "-m",
        "Unrelated tag",
    )
    _git_cmd(repo, "push", "--quiet", "origin", "refs/tags/v1.2.1")
    _git_cmd(repo, "checkout", "--quiet", "main")

    res, outputs = _run_ci_prepare_release_step(tmp_path, repo, sha_main, [[]])
    assert res.returncode == 1
    assert "unrelated commit" in res.stdout
    assert outputs == {}

    (repo / "README.md").write_text("descendant commit\n", encoding="utf-8")
    sha_child = _commit_and_push_main(repo, "child commit")
    _git_cmd(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@engramai.co",
        "-c",
        "tag.gpgSign=false",
        "tag",
        "-f",
        "-a",
        "v1.2.1",
        sha_child,
        "-m",
        "Descendant tag",
    )
    _git_cmd(repo, "push", "--force", "--quiet", "origin", "refs/tags/v1.2.1")
    _git_cmd(repo, "checkout", "--quiet", sha_main)

    res_desc, outputs_desc = _run_ci_prepare_release_step(tmp_path, repo, sha_main, [[]])
    assert res_desc.returncode == 1
    assert "unrelated commit" in res_desc.stdout
    assert outputs_desc == {}


def test_ci_prepare_release_fails_when_version_not_greater_than_highest_released(tmp_path: Path):
    repo, origin, sha_190 = _create_prepare_release_repo(
        tmp_path,
        "1.9.0",
        changelog_sections=[("1.9.0", "2026-12-01", "Prior 1.9.0 release.")],
    )
    _git_cmd(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@engramai.co",
        "-c",
        "tag.gpgSign=false",
        "tag",
        "-a",
        "v1.9.0",
        sha_190,
        "-m",
        "Release v1.9.0",
    )
    _git_cmd(repo, "push", "--quiet", "origin", "refs/tags/v1.9.0")

    _write_version_surfaces(
        repo,
        "1.9.1",
        changelog_sections=[
            ("1.9.1", "2026-12-07", "Stale 1.9.1 attempt."),
            ("1.9.0", "2026-12-01", "Prior 1.9.0 release."),
        ],
    )
    sha_191 = _commit_and_push_main(repo, "attempt 1.9.1")

    res_pub, outputs_pub = _run_ci_prepare_release_step(
        tmp_path,
        repo,
        sha_191,
        [
            [{"tag_name": "v1.9.0", "draft": False, "prerelease": False}],
            [{"tag_name": "v1.10.0", "draft": False, "prerelease": False}],
        ],
    )
    assert res_pub.returncode == 1
    assert "highest published release v1.10.0" in res_pub.stdout
    assert outputs_pub == {}
    assert _git_cmd(origin, "tag", "-l", "v1.9.1") == ""

    _git_cmd(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@engramai.co",
        "-c",
        "tag.gpgSign=false",
        "tag",
        "-a",
        "v1.10.0",
        sha_190,
        "-m",
        "Higher existing tag",
    )
    _git_cmd(repo, "push", "--quiet", "origin", "refs/tags/v1.10.0")
    res_tag, outputs_tag = _run_ci_prepare_release_step(
        tmp_path,
        repo,
        sha_191,
        [[{"tag_name": "v1.9.0", "draft": False, "prerelease": False}]],
    )
    assert res_tag.returncode == 1
    assert "highest existing release tag v1.10.0" in res_tag.stdout
    assert outputs_tag == {}

    _write_version_surfaces(
        repo,
        "1.9.0",
        changelog_sections=[("1.9.0", "2026-12-01", "Prior 1.9.0 release.")],
    )
    sha_downgrade = _commit_and_push_main(repo, "accidental downgrade to 1.9.0")
    res_down, outputs_down = _run_ci_prepare_release_step(
        tmp_path,
        repo,
        sha_downgrade,
        [[{"tag_name": "v1.10.0", "draft": False, "prerelease": False}]],
    )
    assert res_down.returncode == 1
    assert "older than ancestor release tag v1.10.0" in res_down.stdout
    assert outputs_down == {}


def test_ci_prepare_release_handles_initial_baseline_and_gh_api_failure(tmp_path: Path):
    repo_bad, _origin_bad, sha_bad = _create_prepare_release_repo(
        tmp_path / "bad-initial",
        "0.1.0",
        changelog_sections=[("0.1.0", "2026-12-07", "Invalid initial baseline.")],
    )
    res_bad, _ = _run_ci_prepare_release_step(tmp_path / "bad-initial", repo_bad, sha_bad, [[]])
    assert res_bad.returncode == 1
    assert "1.0.0" in res_bad.stdout

    repo_ok, origin_ok, sha_ok = _create_prepare_release_repo(
        tmp_path / "good-initial",
        "1.0.0",
        changelog_sections=[("1.0.0", "2026-12-07", "Initial public release.")],
    )
    res_err, _ = _run_ci_prepare_release_step(
        tmp_path / "good-initial",
        repo_ok,
        sha_ok,
        [[]],
        gh_exit_code=1,
    )
    assert res_err.returncode == 1
    assert "failed to list GitHub releases" in res_err.stdout
    assert _git_cmd(origin_ok, "tag", "-l", "v1.0.0") == ""

    res_ok, out_ok = _run_ci_prepare_release_step(tmp_path / "good-initial", repo_ok, sha_ok, [[]])
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert out_ok == {
        "should_publish": "true",
        "action": "tag",
        "tag": "v1.0.0",
        "sha": sha_ok,
    }
    assert _git_cmd(origin_ok, "rev-list", "-n", "1", "refs/tags/v1.0.0") == sha_ok


def test_ci_prepare_release_skips_non_introducing_followup_commit_until_introducing_commit_tags(
    tmp_path: Path,
):
    base_changelog = [("1.2.0", "2026-12-01", "Baseline 1.2.0.")]
    repo, origin, sha_120 = _create_prepare_release_repo(
        tmp_path,
        "1.2.0",
        changelog_sections=base_changelog,
    )
    _git_cmd(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@engramai.co",
        "-c",
        "tag.gpgSign=false",
        "tag",
        "-a",
        "v1.2.0",
        sha_120,
        "-m",
        "Release v1.2.0",
    )
    _git_cmd(repo, "push", "--quiet", "origin", "refs/tags/v1.2.0")

    next_changelog = [
        ("1.2.1", "2026-12-07", "Product commit introducing 1.2.1."),
        *base_changelog,
    ]
    _write_version_surfaces(repo, "1.2.1", changelog_sections=next_changelog)
    sha_121 = _commit_and_push_main(repo, "product PR bumping 1.2.0 to 1.2.1")

    (repo / "README.md").write_text("# Follow-up docs before A finishes\n", encoding="utf-8")
    sha_docs = _commit_and_push_main(repo, "docs only commit sharing 1.2.1")

    (repo / "VERSION").write_text("1.2.1\n\n", encoding="utf-8")
    sha_whitespace = _commit_and_push_main(repo, "whitespace-only touch to VERSION")

    releases_payload = [[{"tag_name": "v1.2.0", "draft": False, "prerelease": False}]]

    res_ws, out_ws = _run_ci_prepare_release_step(tmp_path, repo, sha_whitespace, releases_payload)
    assert res_ws.returncode == 0, res_ws.stdout + res_ws.stderr
    assert out_ws == {
        "should_publish": "false",
        "action": "skip",
        "tag": "v1.2.1",
        "sha": sha_whitespace,
    }
    assert _git_cmd(origin, "tag", "-l", "v1.2.1") == ""

    _git_cmd(repo, "checkout", "--quiet", sha_docs)
    res_docs, out_docs = _run_ci_prepare_release_step(tmp_path, repo, sha_docs, releases_payload)
    assert res_docs.returncode == 0, res_docs.stdout + res_docs.stderr
    assert out_docs == {
        "should_publish": "false",
        "action": "skip",
        "tag": "v1.2.1",
        "sha": sha_docs,
    }
    assert sha_121 in res_docs.stdout
    assert _git_cmd(origin, "tag", "-l", "v1.2.1") == ""

    _git_cmd(repo, "checkout", "--quiet", sha_121)
    res_intro, out_intro = _run_ci_prepare_release_step(tmp_path, repo, sha_121, releases_payload)
    assert res_intro.returncode == 0, res_intro.stdout + res_intro.stderr
    assert out_intro == {
        "should_publish": "true",
        "action": "tag",
        "tag": "v1.2.1",
        "sha": sha_121,
    }
    assert _git_cmd(origin, "rev-list", "-n", "1", "refs/tags/v1.2.1") == sha_121


def test_ci_prepare_release_rejects_published_prerelease_conflict(tmp_path: Path):
    repo, origin, sha_121 = _create_prepare_release_repo(
        tmp_path,
        "1.2.1",
        changelog_sections=[("1.2.1", "2026-12-07", "Prerelease conflict check.")],
    )
    prerelease_payload = [
        [
            {"tag_name": "v1.2.1", "draft": False, "prerelease": True},
            {"tag_name": "v1.2.0", "draft": False, "prerelease": False},
        ]
    ]

    res_untagged, out_untagged = _run_ci_prepare_release_step(
        tmp_path,
        repo,
        sha_121,
        prerelease_payload,
    )
    assert res_untagged.returncode == 1
    assert "published prerelease" in res_untagged.stdout
    assert out_untagged == {}
    assert _git_cmd(origin, "tag", "-l", "v1.2.1") == ""

    _git_cmd(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@engramai.co",
        "-c",
        "tag.gpgSign=false",
        "tag",
        "-a",
        "v1.2.1",
        sha_121,
        "-m",
        "Release v1.2.1",
    )
    _git_cmd(repo, "push", "--quiet", "origin", "refs/tags/v1.2.1")

    res_tagged, out_tagged = _run_ci_prepare_release_step(
        tmp_path,
        repo,
        sha_121,
        prerelease_payload,
    )
    assert res_tagged.returncode == 1
    assert "published prerelease" in res_tagged.stdout
    assert out_tagged == {}


_STATEFUL_GH_SHIM = """#!/usr/bin/env python3
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from urllib.parse import urlparse

state_file = Path(os.environ["FAKE_GH_STATE"])
lock_file = Path(f"{state_file}.lock")
assets_dir = Path(os.environ["FAKE_GH_ASSETS"])
log_file = Path(os.environ["FAKE_GH_WRITE_LOG"])
call_log_env = os.environ.get("FAKE_GH_CALL_LOG", "")
call_log_file = Path(call_log_env) if call_log_env else None
assets_dir.mkdir(parents=True, exist_ok=True)


def load_state() -> dict[str, object]:
    if not state_file.exists():
        return {
            "releases": [],
            "ci_runs_pages": [],
            "ci_jobs_by_key": {},
            "next_asset_id": 1000,
            "hooks": [],
            "counters": {},
        }
    data = json.loads(state_file.read_text(encoding="utf-8"))
    data.setdefault("releases", [])
    data.setdefault("ci_runs_pages", [])
    data.setdefault("ci_jobs_by_key", {})
    data.setdefault("next_asset_id", 1000)
    data.setdefault("hooks", [])
    data.setdefault("counters", {})
    return data


def save_state(state: dict[str, object]) -> None:
    tmp = state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(state_file)


def log_write(entry: list[str]) -> None:
    with log_file.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry) + "\\n")


def log_call(entry: list[str]) -> None:
    if call_log_file is not None:
        with call_log_file.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry) + "\\n")


def find_release(state: dict[str, object], tag: str) -> dict[str, object] | None:
    for rel in state["releases"]:
        if rel["tag_name"] == tag:
            return rel
    return None


def find_release_by_id(state: dict[str, object], release_id: int) -> dict[str, object] | None:
    for rel in state["releases"]:
        if rel.get("id") == release_id:
            return rel
    return None


def find_asset_by_id(
    state: dict[str, object],
    asset_id: int,
) -> tuple[dict[str, object], dict[str, object]] | None:
    for rel in state["releases"]:
        for asset in rel.get("assets", []):
            if asset.get("id") == asset_id:
                return rel, asset
    return None


def next_asset_id(state: dict[str, object]) -> int:
    current = int(state.get("next_asset_id", 1000))
    state["next_asset_id"] = current + 1
    return current


def asset_id_path(asset_id: int) -> Path:
    return assets_dir / "by-id" / str(asset_id)


def run_hooks(state: dict[str, object], trigger: str) -> None:
    counters = state.setdefault("counters", {})
    count = int(counters.get(trigger, 0)) + 1
    counters[trigger] = count
    changed = False
    for hook in state.get("hooks", []):
        if hook.get("fired"):
            continue
        if hook.get("trigger") != trigger:
            continue
        if int(hook.get("call_index", 1)) != count:
            continue
        release_id = hook.get("release_id")
        if hook.get("delete_release") and release_id is not None:
            state["releases"] = [
                rel for rel in state["releases"] if rel.get("id") != release_id
            ]
        elif release_id is not None:
            rel = find_release_by_id(state, int(release_id))
            if rel is not None:
                for key, value in hook.get("set_release_fields", {}).items():
                    rel[key] = value
                if "replace_assets" in hook:
                    rel["assets"] = hook["replace_assets"]
        for removed_id in hook.get("remove_asset_ids", []):
            asset_id_path(int(removed_id)).unlink(missing_ok=True)
        for asset_id_str, source_path in hook.get("copy_assets_by_id", {}).items():
            dest = asset_id_path(int(asset_id_str))
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(Path(source_path), dest)
        hook["fired"] = True
        changed = True
    if changed or trigger in ("before_asset_download", "before_release_get"):
        save_state(state)


def handle_api(args: list[str], state: dict[str, object]) -> int:
    method = "GET"
    fields: dict[str, str] = {}
    headers: list[str] = []
    endpoint = ""
    i = 1
    while i < len(args):
        token = args[i]
        if token in ("--method", "-X"):
            method = args[i + 1].upper()
            i += 2
        elif token in ("-H", "--header"):
            headers.append(args[i + 1])
            i += 2
        elif token in ("-f", "--raw-field"):
            key, value = args[i + 1].split("=", maxsplit=1)
            fields[key] = value
            if method == "GET":
                method = "POST"
            i += 2
        elif token in ("--paginate", "--slurp"):
            i += 1
        else:
            endpoint = token
            i += 1

    parsed = urlparse(endpoint)
    path = parsed.path

    if method == "GET" and path.endswith("/releases"):
        releases = list(state.get("releases", []))
        mid = max(1, len(releases) // 2)
        pages = [releases[:mid], releases[mid:]] if len(releases) > 1 else [releases]
        print(json.dumps(pages))
        return 0

    if method == "GET" and "/releases/assets/" in path:
        asset_id_str = path.rsplit("/releases/assets/", maxsplit=1)[1]
        asset_id = int(asset_id_str)
        wants_binary = any(
            h.split(":", 1)[0].strip().lower() == "accept"
            and h.split(":", 1)[1].strip().lower() == "application/octet-stream"
            for h in headers
            if ":" in h
        )
        if wants_binary:
            run_hooks(state, "before_asset_download")
        found = find_asset_by_id(state, asset_id)
        if found is None:
            print(f"HTTP 404: Not Found (asset {asset_id})", file=sys.stderr)
            return 1
        rel, asset = found
        if not wants_binary:
            print(json.dumps(asset))
            return 0
        name = asset["name"]
        fail_download_on = os.environ.get("FAKE_GH_FAIL_DOWNLOAD_ON", "")
        if fail_download_on and (name == fail_download_on or str(asset_id) == fail_download_on):
            print(f"synthetic download failure on {name}", file=sys.stderr)
            return 1
        if asset.get("state") == "starter":
            print(
                f"HTTP 404: starter asset {name} has no downloadable content",
                file=sys.stderr,
            )
            return 1
        by_id_src = asset_id_path(asset_id)
        src = by_id_src if by_id_src.is_file() else assets_dir / rel["tag_name"] / name
        if not src.is_file():
            print(f"missing stored asset {name} (id={asset_id}) for {rel['tag_name']}", file=sys.stderr)
            return 1
        sys.stdout.buffer.write(src.read_bytes())
        sys.stdout.buffer.flush()
        return 0

    if method == "GET" and "/releases/" in path and "/releases/assets/" not in path:
        release_id_str = path.rsplit("/releases/", maxsplit=1)[1]
        if release_id_str.isdigit():
            release_id = int(release_id_str)
            run_hooks(state, "before_release_get")
            rel = find_release_by_id(state, release_id)
            if rel is None:
                print(f"HTTP 404: Not Found (release {release_id})", file=sys.stderr)
                return 1
            print(json.dumps(rel))
            return 0

    if method == "DELETE" and "/releases/assets/" in path:
        log_write(args)
        asset_id_str = path.rsplit("/releases/assets/", maxsplit=1)[1]
        asset_id = int(asset_id_str)
        for rel in state["releases"]:
            for asset in list(rel.get("assets", [])):
                if asset.get("id") == asset_id:
                    if not rel.get("draft", False):
                        print(
                            f"refusing to delete asset {asset_id} on published release {rel['tag_name']}",
                            file=sys.stderr,
                        )
                        return 1
                    rel["assets"] = [a for a in rel["assets"] if a.get("id") != asset_id]
                    asset_id_path(asset_id).unlink(missing_ok=True)
                    stored = assets_dir / rel["tag_name"] / asset["name"]
                    if stored.exists() and not any(
                        a["name"] == asset["name"] for a in rel["assets"]
                    ):
                        stored.unlink()
                    save_state(state)
                    return 0
        print(f"HTTP 404: Not Found (asset {asset_id})", file=sys.stderr)
        return 1

    if "/actions/workflows/" in path and path.endswith("/runs"):
        pages = state.get("ci_runs_pages", [])
        print(json.dumps(pages))
        return 0

    if "/actions/runs/" in path and path.endswith("/jobs"):
        parts = path.split("/")
        runs_idx = parts.index("runs")
        run_id = parts[runs_idx + 1]
        attempt = parts[runs_idx + 3] if "attempts" in parts else "1"
        key = f"{run_id}:{attempt}"
        pages = state.get("ci_jobs_by_key", {}).get(key, [])
        print(json.dumps(pages))
        return 0

    print(f"unsupported fake gh api call: {method} {endpoint}", file=sys.stderr)
    return 1


def main() -> int:
    args = sys.argv[1:]
    with lock_file.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        log_call(args)
        state = load_state()
        if args[:1] == ["api"]:
            return handle_api(args, state)

        if args[:2] == ["release", "create"]:
            log_write(args)
            tag = args[2]
            draft = False
            prerelease = False
            title = tag
            body = ""
            i = 3
            while i < len(args):
                flag = args[i]
                if flag == "--draft":
                    draft = True
                    i += 1
                elif flag.startswith("--draft="):
                    draft = flag.split("=", 1)[1] == "true"
                    i += 1
                elif flag == "--prerelease":
                    prerelease = True
                    i += 1
                elif flag.startswith("--prerelease="):
                    prerelease = flag.split("=", 1)[1] == "true"
                    i += 1
                elif flag == "--title":
                    title = args[i + 1]
                    i += 2
                elif flag == "--notes-file":
                    body = Path(args[i + 1]).read_text(encoding="utf-8")
                    i += 2
                elif flag == "--repo":
                    i += 2
                elif flag == "--verify-tag":
                    i += 1
                else:
                    print(f"unexpected create arg: {flag}", file=sys.stderr)
                    return 1
            if find_release(state, tag) is not None:
                print(f"release already exists: {tag}", file=sys.stderr)
                return 1
            state["releases"].append(
                {
                    "id": len(state["releases"]) + 1,
                    "tag_name": tag,
                    "name": title,
                    "body": body,
                    "draft": draft,
                    "prerelease": prerelease,
                    "assets": [],
                }
            )
            save_state(state)
            return 0

        if args[:2] == ["release", "edit"]:
            log_write(args)
            tag = args[2]
            rel = find_release(state, tag)
            if rel is None:
                print(f"release not found: {tag}", file=sys.stderr)
                return 1
            i = 3
            while i < len(args):
                flag = args[i]
                if flag == "--draft":
                    rel["draft"] = True
                    i += 1
                elif flag.startswith("--draft="):
                    rel["draft"] = flag.split("=", 1)[1] == "true"
                    i += 1
                elif flag == "--prerelease":
                    rel["prerelease"] = True
                    i += 1
                elif flag.startswith("--prerelease="):
                    rel["prerelease"] = flag.split("=", 1)[1] == "true"
                    i += 1
                elif flag == "--title":
                    rel["name"] = args[i + 1]
                    i += 2
                elif flag == "--notes-file":
                    rel["body"] = Path(args[i + 1]).read_text(encoding="utf-8")
                    i += 2
                elif flag == "--repo":
                    i += 2
                else:
                    print(f"unexpected edit arg: {flag}", file=sys.stderr)
                    return 1
            save_state(state)
            return 0

        if args[:2] == ["release", "delete-asset"]:
            log_write(args)
            tag = args[2]
            asset_name = args[3]
            rel = find_release(state, tag)
            if rel is None:
                print(f"release not found: {tag}", file=sys.stderr)
                return 1
            if not rel.get("draft", False):
                print(f"refusing to delete asset on published release {tag}", file=sys.stderr)
                return 1
            removed_assets = [a for a in rel.get("assets", []) if a["name"] == asset_name]
            for removed in removed_assets:
                if isinstance(removed.get("id"), int):
                    asset_id_path(removed["id"]).unlink(missing_ok=True)
            rel["assets"] = [a for a in rel.get("assets", []) if a["name"] != asset_name]
            stored = assets_dir / tag / asset_name
            if stored.exists():
                stored.unlink()
            save_state(state)
            return 0

        if args[:2] == ["release", "upload"]:
            log_write(args)
            if "--clobber" in args:
                print("--clobber is forbidden", file=sys.stderr)
                return 1
            tag = args[2]
            rel = find_release(state, tag)
            if rel is None:
                print(f"release not found: {tag}", file=sys.stderr)
                return 1
            files: list[Path] = []
            i = 3
            while i < len(args):
                if args[i] == "--repo":
                    i += 2
                else:
                    files.append(Path(args[i]))
                    i += 1
            fail_on = os.environ.get("FAKE_GH_FAIL_UPLOAD_ON", "")
            starter_on = os.environ.get("FAKE_GH_STARTER_UPLOAD_ON", "")
            corrupt_on = os.environ.get("FAKE_GH_CORRUPT_UPLOAD_ON", "")
            tag_dir = assets_dir / tag
            tag_dir.mkdir(parents=True, exist_ok=True)
            existing_names = {a["name"] for a in rel.get("assets", [])}
            for file_path in files:
                name = file_path.name
                if name == fail_on:
                    save_state(state)
                    print(f"synthetic upload failure on {name}", file=sys.stderr)
                    return 1
                if name in existing_names:
                    print(f"asset already exists without --clobber: {name}", file=sys.stderr)
                    return 1
                if name == starter_on:
                    rel.setdefault("assets", []).append(
                        {
                            "id": next_asset_id(state),
                            "name": name,
                            "size": 0,
                            "state": "starter",
                        }
                    )
                    existing_names.add(name)
                    save_state(state)
                    print(f"HTTP 502: interrupted upload left starter asset {name}", file=sys.stderr)
                    return 1
                dest = tag_dir / name
                data = file_path.read_bytes()
                if name == corrupt_on:
                    data = data + b"corrupted"
                dest.write_bytes(data)
                assigned_id = next_asset_id(state)
                by_id_dest = asset_id_path(assigned_id)
                by_id_dest.parent.mkdir(parents=True, exist_ok=True)
                by_id_dest.write_bytes(data)
                rel.setdefault("assets", []).append(
                    {
                        "id": assigned_id,
                        "name": name,
                        "size": len(data),
                        "state": "uploaded",
                        "digest": f"sha256:{hashlib.sha256(data).hexdigest()}",
                    }
                )
                existing_names.add(name)
            save_state(state)
            return 0

        print(f"unsupported fake gh command: {args}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _setup_stateful_gh_env(
    work_dir: Path,
    *,
    releases: list[dict[str, object]] | None = None,
    stored_assets: dict[tuple[str, str], bytes] | None = None,
    stored_assets_by_id: dict[int, bytes] | None = None,
    hooks: list[dict[str, object]] | None = None,
    ci_runs_pages: list[object] | None = None,
    ci_jobs_by_key: dict[str, list[object]] | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[dict[str, str], Path, Path, Path]:
    shim_dir = work_dir / "fake-gh-bin"
    shim_dir.mkdir(parents=True, exist_ok=True)
    gh_bin = shim_dir / "gh"
    gh_bin.write_text(_STATEFUL_GH_SHIM, encoding="utf-8")
    gh_bin.chmod(0o700)

    state_file = work_dir / "gh-state.json"
    assets_dir = work_dir / "gh-assets"
    write_log = work_dir / "gh-writes.jsonl"
    call_log = work_dir / "gh-calls.jsonl"
    if write_log.exists():
        write_log.unlink()
    if call_log.exists():
        call_log.unlink()
    assets_dir.mkdir(parents=True, exist_ok=True)

    state_payload = {
        "releases": releases or [],
        "ci_runs_pages": ci_runs_pages or [],
        "ci_jobs_by_key": ci_jobs_by_key or {},
        "next_asset_id": 1000,
        "hooks": hooks or [],
        "counters": {},
    }
    state_file.write_text(json.dumps(state_payload, indent=2), encoding="utf-8")

    by_id_dir = assets_dir / "by-id"
    by_id_dir.mkdir(parents=True, exist_ok=True)
    for (tag, name), content in (stored_assets or {}).items():
        tag_dir = assets_dir / tag
        tag_dir.mkdir(parents=True, exist_ok=True)
        (tag_dir / name).write_bytes(content)

    for rel in releases or []:
        rel_tag = rel.get("tag_name")
        if not isinstance(rel_tag, str):
            continue
        raw_assets = rel.get("assets")
        if not isinstance(raw_assets, list):
            continue
        for asset in raw_assets:
            if not isinstance(asset, dict):
                continue
            asset_id = asset.get("id")
            asset_name = asset.get("name")
            if (
                isinstance(asset_id, int)
                and not isinstance(asset_id, bool)
                and isinstance(asset_name, str)
                and stored_assets is not None
                and (rel_tag, asset_name) in stored_assets
            ):
                (by_id_dir / str(asset_id)).write_bytes(stored_assets[(rel_tag, asset_name)])

    for asset_id, content in (stored_assets_by_id or {}).items():
        (by_id_dir / str(asset_id)).write_bytes(content)

    python_bin_dir = str(Path(sys.executable).parent)
    env = {
        **os.environ,
        "PATH": f"{shim_dir}{os.pathsep}{python_bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_GH_STATE": str(state_file),
        "FAKE_GH_ASSETS": str(assets_dir),
        "FAKE_GH_WRITE_LOG": str(write_log),
        "FAKE_GH_CALL_LOG": str(call_log),
        "GITHUB_REPOSITORY": "engramai-co/trading-max",
        "GH_TOKEN": "synthetic-secret",
    }
    if extra_env:
        env.update(extra_env)
    return env, state_file, assets_dir, write_log


def _read_write_log(write_log: Path) -> list[list[str]]:
    if not write_log.exists():
        return []
    return [
        json.loads(line)
        for line in write_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _read_call_log(env: dict[str, str]) -> list[list[str]]:
    call_log = Path(env["FAKE_GH_CALL_LOG"])
    if not call_log.exists():
        return []
    return [
        json.loads(line)
        for line in call_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _asset_record(
    asset_id: int,
    name: str,
    data: bytes,
    *,
    state: str = "uploaded",
    include_digest: bool = True,
) -> dict[str, object]:
    record: dict[str, object] = {
        "id": asset_id,
        "name": name,
        "size": len(data),
        "state": state,
    }
    if include_digest:
        record["digest"] = f"sha256:{hashlib.sha256(data).hexdigest()}"
    return record


def _write_synthetic_release_artifacts(
    work_dir: Path,
    tag: str,
    *,
    bundle_bytes: bytes | None = None,
    sbom_created: str = "2026-12-08T02:00:00Z",
    sbom_namespace: str = "https://anchore.com/syft/dir/.-run-1",
    sbom_packages: list[dict[str, object]] | None = None,
) -> dict[str, Path]:
    bundle = work_dir / f"trading-max-{tag}.tar.gz"
    checksum = work_dir / f"trading-max-{tag}.sha256"
    sbom = work_dir / f"trading-max-{tag}.spdx.json"
    notes = work_dir / "release-notes.md"

    raw_bundle = bundle_bytes if bundle_bytes is not None else f"bundle-for-{tag}".encode()
    bundle.write_bytes(raw_bundle)
    digest = hashlib.sha256(raw_bundle).hexdigest()
    checksum.write_text(f"{digest}  {bundle.name}\n", encoding="utf-8")
    sbom_doc = {
        "spdxVersion": "SPDX-2.3",
        "dataLicense": "CC0-1.0",
        "SPDXID": "SPDXRef-DOCUMENT",
        "name": ".",
        "documentNamespace": sbom_namespace,
        "creationInfo": {
            "licenseListVersion": "3.26",
            "creators": ["Organization: Anchore, Inc", "Tool: syft-1.0.0"],
            "created": sbom_created,
        },
        "packages": sbom_packages
        if sbom_packages is not None
        else [{"name": "trading-max", "SPDXID": "SPDXRef-pkg-1", "versionInfo": tag[1:]}],
    }
    sbom.write_text(json.dumps(sbom_doc, indent=2) + "\n", encoding="utf-8")
    notes.write_text(f"### Fixed\n\n- Synthetic release notes for {tag}.\n", encoding="utf-8")
    return {"bundle": bundle, "checksum": checksum, "sbom": sbom, "notes": notes}


def _copy_publish_tools(work_dir: Path) -> None:
    tools_dir = work_dir / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    for name in ("publish_release.py", "release_contract.py", "verify_release_ci.py"):
        shutil.copy2(ROOT / "tools" / name, tools_dir / name)


def _run_publish_step(
    work_dir: Path,
    step_name: str,
    tag: str,
    env: dict[str, str],
    *,
    mode: str = "publish",
    extra_env: dict[str, str] | None = None,
    output_file: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    step_output = output_file if output_file is not None else work_dir / "step-output.txt"
    if step_output.exists():
        step_output.unlink()
    step_output.touch()
    step_env = {
        **env,
        "RELEASE_TAG": tag,
        "RELEASE_MODE": mode,
        "RUNNER_TEMP": str(work_dir),
        "GITHUB_OUTPUT": str(step_output),
    }
    if extra_env:
        step_env.update(extra_env)
    res = subprocess.run(
        ["/bin/bash", "-c", step_script("publish-release.yml", step_name)],
        cwd=work_dir,
        env=step_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    parsed: dict[str, str] = {}
    for line in step_output.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", maxsplit=1)
            parsed[key] = value
    return res, parsed


def test_publish_release_state_machine_publishes_missing_and_draft_only_after_verification(
    tmp_path: Path,
):
    missing_dir = tmp_path / "missing"
    missing_dir.mkdir()
    _copy_publish_tools(missing_dir)
    artifacts = _write_synthetic_release_artifacts(missing_dir, "v1.2.1")
    env, state_file, _assets_dir, write_log = _setup_stateful_gh_env(
        missing_dir,
        releases=[
            {
                "id": 1,
                "tag_name": "v1.2.0",
                "draft": False,
                "prerelease": False,
                "assets": [],
            }
        ],
    )

    pre_res, _ = _run_publish_step(
        missing_dir,
        "Pre-check release state and SemVer monotonicity",
        "v1.2.1",
        env,
    )
    assert pre_res.returncode == 0, pre_res.stdout + pre_res.stderr
    insp_res, insp_out = _run_publish_step(
        missing_dir,
        "Inspect GitHub release state",
        "v1.2.1",
        env,
    )
    assert insp_res.returncode == 0, insp_res.stdout + insp_res.stderr
    assert insp_out == {"should_publish": "true", "state": "missing"}
    assert _read_write_log(write_log) == []

    pub_res, _ = _run_publish_step(missing_dir, "Publish GitHub release", "v1.2.1", env)
    assert pub_res.returncode == 0, pub_res.stdout + pub_res.stderr

    writes = _read_write_log(write_log)
    assert len(writes) == 3
    assert writes[0][:2] == ["release", "create"]
    assert "--draft" in writes[0]
    assert writes[1][:2] == ["release", "upload"]
    assert "--clobber" not in writes[1]
    assert writes[2][:2] == ["release", "edit"]
    assert "--draft=false" in writes[2]

    final_state = json.loads(state_file.read_text(encoding="utf-8"))
    rel_121 = next(r for r in final_state["releases"] if r["tag_name"] == "v1.2.1")
    assert rel_121["draft"] is False
    assert rel_121["prerelease"] is False
    assert {a["name"] for a in rel_121["assets"]} == {
        artifacts["bundle"].name,
        artifacts["checksum"].name,
        artifacts["sbom"].name,
    }

    draft_dir = tmp_path / "draft-resume"
    draft_dir.mkdir()
    _copy_publish_tools(draft_dir)
    draft_artifacts = _write_synthetic_release_artifacts(draft_dir, "v1.2.2")
    draft_bundle_bytes = draft_artifacts["bundle"].read_bytes()
    stale_checksum_bytes = b"stale-checksum"
    stale_extra_bytes = b"extra"
    draft_env, draft_state_file, _draft_assets_dir, draft_write_log = _setup_stateful_gh_env(
        draft_dir,
        releases=[
            {
                "id": 1,
                "tag_name": "v1.2.1",
                "draft": False,
                "prerelease": False,
                "assets": [],
            },
            {
                "id": 2,
                "tag_name": "v1.2.2",
                "draft": True,
                "prerelease": False,
                "assets": [
                    _asset_record(201, draft_artifacts["bundle"].name, draft_bundle_bytes),
                    _asset_record(202, draft_artifacts["checksum"].name, stale_checksum_bytes),
                    _asset_record(203, "stale-extra.txt", stale_extra_bytes),
                ],
            },
        ],
        stored_assets={
            ("v1.2.2", draft_artifacts["bundle"].name): draft_bundle_bytes,
            ("v1.2.2", draft_artifacts["checksum"].name): stale_checksum_bytes,
            ("v1.2.2", "stale-extra.txt"): stale_extra_bytes,
        },
    )

    draft_pub, _ = _run_publish_step(draft_dir, "Publish GitHub release", "v1.2.2", draft_env)
    assert draft_pub.returncode == 0, draft_pub.stdout + draft_pub.stderr

    draft_writes = _read_write_log(draft_write_log)
    assert draft_writes[0][:2] == ["release", "edit"]
    assert "--draft=true" in draft_writes[0]
    assert "--draft=false" not in draft_writes[0]
    deleted = [entry[3] for entry in draft_writes if entry[:2] == ["release", "delete-asset"]]
    assert set(deleted) == {draft_artifacts["checksum"].name, "stale-extra.txt"}
    upload_call = next(entry for entry in draft_writes if entry[:2] == ["release", "upload"])
    assert "--clobber" not in upload_call
    assert draft_artifacts["bundle"].name not in " ".join(upload_call)
    assert draft_artifacts["checksum"].name in " ".join(upload_call)
    assert draft_artifacts["sbom"].name in " ".join(upload_call)
    assert draft_writes[-1][:2] == ["release", "edit"]
    assert "--draft=false" in draft_writes[-1]

    draft_final = json.loads(draft_state_file.read_text(encoding="utf-8"))
    rel_122 = next(r for r in draft_final["releases"] if r["tag_name"] == "v1.2.2")
    assert rel_122["draft"] is False
    assert {a["name"] for a in rel_122["assets"]} == {
        draft_artifacts["bundle"].name,
        draft_artifacts["checksum"].name,
        draft_artifacts["sbom"].name,
    }


def test_publish_release_rerun_after_publish_makes_zero_write_calls(tmp_path: Path):
    work_dir = tmp_path / "published-rerun"
    work_dir.mkdir()
    _copy_publish_tools(work_dir)
    (work_dir / "first").mkdir()
    first_artifacts = _write_synthetic_release_artifacts(
        work_dir / "first",
        "v1.2.1",
        sbom_created="2026-12-08T01:00:00Z",
        sbom_namespace="https://anchore.com/syft/dir/.-first-uuid",
    )
    _write_synthetic_release_artifacts(
        work_dir,
        "v1.2.1",
        sbom_created="2026-12-08T02:30:00Z",
        sbom_namespace="https://anchore.com/syft/dir/.-second-uuid",
    )
    first_bundle = first_artifacts["bundle"].read_bytes()
    first_checksum = first_artifacts["checksum"].read_bytes()
    first_sbom = first_artifacts["sbom"].read_bytes()
    env, _state_file, _assets_dir, write_log = _setup_stateful_gh_env(
        work_dir,
        releases=[
            {
                "id": 1,
                "tag_name": "v1.2.1",
                "draft": False,
                "prerelease": False,
                "assets": [
                    _asset_record(101, first_artifacts["bundle"].name, first_bundle),
                    _asset_record(102, first_artifacts["checksum"].name, first_checksum),
                    _asset_record(103, first_artifacts["sbom"].name, first_sbom),
                ],
            }
        ],
        stored_assets={
            ("v1.2.1", first_artifacts["bundle"].name): first_bundle,
            ("v1.2.1", first_artifacts["checksum"].name): first_checksum,
            ("v1.2.1", first_artifacts["sbom"].name): first_sbom,
        },
    )

    pre_res, _ = _run_publish_step(
        work_dir,
        "Pre-check release state and SemVer monotonicity",
        "v1.2.1",
        env,
    )
    assert pre_res.returncode == 0, pre_res.stdout + pre_res.stderr

    insp_res, insp_out = _run_publish_step(work_dir, "Inspect GitHub release state", "v1.2.1", env)
    assert insp_res.returncode == 0, insp_res.stdout + insp_res.stderr
    assert insp_out == {"should_publish": "false", "state": "published"}

    pub_res, _ = _run_publish_step(work_dir, "Publish GitHub release", "v1.2.1", env)
    assert pub_res.returncode == 0, pub_res.stdout + pub_res.stderr
    assert "skipping writes" in pub_res.stdout
    assert _read_write_log(write_log) == []


@pytest.mark.parametrize(
    ("scenario", "expect_precheck_fail"),
    [
        ("missing_sbom", True),
        ("tampered_bundle", False),
        ("tampered_sbom_package", False),
    ],
)
def test_publish_release_fails_on_published_missing_or_mismatched_assets(
    tmp_path: Path,
    scenario: str,
    expect_precheck_fail: bool,
):
    work_dir = tmp_path / scenario
    work_dir.mkdir()
    _copy_publish_tools(work_dir)
    artifacts = _write_synthetic_release_artifacts(work_dir, "v1.2.1")

    stored_assets = {
        ("v1.2.1", artifacts["bundle"].name): artifacts["bundle"].read_bytes(),
        ("v1.2.1", artifacts["checksum"].name): artifacts["checksum"].read_bytes(),
        ("v1.2.1", artifacts["sbom"].name): artifacts["sbom"].read_bytes(),
    }
    if scenario == "missing_sbom":
        del stored_assets[("v1.2.1", artifacts["sbom"].name)]
    elif scenario == "tampered_bundle":
        stored_assets[("v1.2.1", artifacts["bundle"].name)] = b"tampered-bundle-bytes"
    elif scenario == "tampered_sbom_package":
        tampered_dir = tmp_path / "tampered-sbom"
        tampered_dir.mkdir()
        tampered = _write_synthetic_release_artifacts(
            tampered_dir,
            "v1.2.1",
            sbom_packages=[{"name": "unexpected-pkg", "SPDXID": "SPDXRef-x", "versionInfo": "9.9"}],
        )
        stored_assets[("v1.2.1", artifacts["sbom"].name)] = tampered["sbom"].read_bytes()

    remote_assets = [
        _asset_record(asset_id, name, stored_assets[("v1.2.1", name)])
        for asset_id, name in (
            (101, artifacts["bundle"].name),
            (102, artifacts["checksum"].name),
            (103, artifacts["sbom"].name),
        )
        if ("v1.2.1", name) in stored_assets
    ]

    env, _state_file, _assets_dir, write_log = _setup_stateful_gh_env(
        work_dir,
        releases=[
            {
                "id": 1,
                "tag_name": "v1.2.1",
                "draft": False,
                "prerelease": False,
                "assets": remote_assets,
            }
        ],
        stored_assets=stored_assets,
    )

    pre_res, _ = _run_publish_step(
        work_dir,
        "Pre-check release state and SemVer monotonicity",
        "v1.2.1",
        env,
    )
    assert pre_res.returncode == (1 if expect_precheck_fail else 0)

    insp_res, insp_out = _run_publish_step(work_dir, "Inspect GitHub release state", "v1.2.1", env)
    assert insp_res.returncode == 1
    assert insp_out == {}

    pub_res, _ = _run_publish_step(work_dir, "Publish GitHub release", "v1.2.1", env)
    assert pub_res.returncode == 1
    assert _read_write_log(write_log) == []


def test_publish_release_fails_on_published_prerelease_conflict(tmp_path: Path):
    work_dir = tmp_path / "prerelease"
    work_dir.mkdir()
    _copy_publish_tools(work_dir)
    artifacts = _write_synthetic_release_artifacts(work_dir, "v1.2.1")
    bundle_bytes = artifacts["bundle"].read_bytes()
    checksum_bytes = artifacts["checksum"].read_bytes()
    sbom_bytes = artifacts["sbom"].read_bytes()
    env, state_file, _assets_dir, write_log = _setup_stateful_gh_env(
        work_dir,
        releases=[
            {
                "id": 1,
                "tag_name": "v1.2.1",
                "draft": False,
                "prerelease": True,
                "assets": [
                    _asset_record(101, artifacts["bundle"].name, bundle_bytes),
                    _asset_record(102, artifacts["checksum"].name, checksum_bytes),
                    _asset_record(103, artifacts["sbom"].name, sbom_bytes),
                ],
            }
        ],
        stored_assets={
            ("v1.2.1", artifacts["bundle"].name): bundle_bytes,
            ("v1.2.1", artifacts["checksum"].name): checksum_bytes,
            ("v1.2.1", artifacts["sbom"].name): sbom_bytes,
        },
    )

    pre_res, _ = _run_publish_step(
        work_dir,
        "Pre-check release state and SemVer monotonicity",
        "v1.2.1",
        env,
    )
    assert pre_res.returncode == 1
    assert "published prerelease" in pre_res.stdout

    insp_res, insp_out = _run_publish_step(work_dir, "Inspect GitHub release state", "v1.2.1", env)
    assert insp_res.returncode == 1
    assert insp_out == {}

    pub_res, _ = _run_publish_step(work_dir, "Publish GitHub release", "v1.2.1", env)
    assert pub_res.returncode == 1
    assert _read_write_log(write_log) == []
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["releases"][0]["prerelease"] is True
    assert state["releases"][0]["draft"] is False


@pytest.mark.parametrize("initial_state", ["missing", "draft", "corrupt_after_upload"])
def test_publish_release_leaves_draft_unpublished_when_upload_or_verification_fails(
    tmp_path: Path,
    initial_state: str,
):
    work_dir = tmp_path / initial_state
    work_dir.mkdir()
    _copy_publish_tools(work_dir)
    artifacts = _write_synthetic_release_artifacts(work_dir, "v1.2.1")

    releases: list[dict[str, object]] = []
    extra_env: dict[str, str] = {}
    if initial_state == "draft":
        releases.append(
            {
                "id": 1,
                "tag_name": "v1.2.1",
                "draft": True,
                "prerelease": False,
                "assets": [],
            }
        )
        extra_env["FAKE_GH_FAIL_UPLOAD_ON"] = artifacts["checksum"].name
    elif initial_state == "missing":
        extra_env["FAKE_GH_FAIL_UPLOAD_ON"] = artifacts["sbom"].name
    else:
        extra_env["FAKE_GH_CORRUPT_UPLOAD_ON"] = artifacts["sbom"].name

    env, state_file, _assets_dir, write_log = _setup_stateful_gh_env(
        work_dir,
        releases=releases,
        extra_env=extra_env,
    )

    pub_res, _ = _run_publish_step(work_dir, "Publish GitHub release", "v1.2.1", env)
    assert pub_res.returncode == 1

    writes = _read_write_log(write_log)
    assert not any("--draft=false" in entry for entry in writes)
    state = json.loads(state_file.read_text(encoding="utf-8"))
    rel_121 = next(r for r in state["releases"] if r["tag_name"] == "v1.2.1")
    assert rel_121["draft"] is True


def test_publish_release_rejects_interleaved_older_version_after_higher_publishes(tmp_path: Path):
    base_changelog = [("1.2.0", "2026-12-01", "Baseline 1.2.0.")]
    repo, _origin, sha_120 = _create_prepare_release_repo(
        tmp_path,
        "1.2.0",
        changelog_sections=base_changelog,
    )
    _git_cmd(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@engramai.co",
        "-c",
        "tag.gpgSign=false",
        "tag",
        "-a",
        "v1.2.0",
        sha_120,
        "-m",
        "Release v1.2.0",
    )
    _git_cmd(repo, "push", "--quiet", "origin", "refs/tags/v1.2.0")

    changelog_121 = [("1.2.1", "2026-12-07", "Version 1.2.1."), *base_changelog]
    _write_version_surfaces(repo, "1.2.1", changelog_sections=changelog_121)
    sha_121 = _commit_and_push_main(repo, "bump 1.2.1")

    res_prep_121, out_prep_121 = _run_ci_prepare_release_step(
        tmp_path,
        repo,
        sha_121,
        [[{"tag_name": "v1.2.0", "draft": False, "prerelease": False}]],
    )
    assert res_prep_121.returncode == 0
    assert out_prep_121["should_publish"] == "true"
    assert out_prep_121["tag"] == "v1.2.1"

    changelog_122 = [("1.2.2", "2026-12-08", "Version 1.2.2."), *changelog_121]
    _write_version_surfaces(repo, "1.2.2", changelog_sections=changelog_122)
    sha_122 = _commit_and_push_main(repo, "bump 1.2.2")

    res_prep_122, out_prep_122 = _run_ci_prepare_release_step(
        tmp_path,
        repo,
        sha_122,
        [[{"tag_name": "v1.2.0", "draft": False, "prerelease": False}]],
    )
    assert res_prep_122.returncode == 0
    assert out_prep_122["should_publish"] == "true"
    assert out_prep_122["tag"] == "v1.2.2"

    pub_dir = tmp_path / "interleaved-publish"
    pub_dir.mkdir()
    _copy_publish_tools(pub_dir)
    _write_synthetic_release_artifacts(pub_dir, "v1.2.1")
    _write_synthetic_release_artifacts(pub_dir, "v1.2.2")
    env, state_file, _assets_dir, write_log = _setup_stateful_gh_env(
        pub_dir,
        releases=[
            {"id": 1, "tag_name": "v1.2.0", "draft": False, "prerelease": False, "assets": []},
            {"id": 2, "tag_name": "v1.2.1", "draft": True, "prerelease": False, "assets": []},
        ],
    )

    pub_122, _ = _run_publish_step(pub_dir, "Publish GitHub release", "v1.2.2", env)
    assert pub_122.returncode == 0, pub_122.stdout + pub_122.stderr
    writes_after_122 = len(_read_write_log(write_log))

    pre_121, _ = _run_publish_step(
        pub_dir,
        "Pre-check release state and SemVer monotonicity",
        "v1.2.1",
        env,
    )
    assert pre_121.returncode == 1
    assert "highest published release v1.2.2" in pre_121.stdout

    insp_121, insp_out_121 = _run_publish_step(
        pub_dir,
        "Inspect GitHub release state",
        "v1.2.1",
        env,
    )
    assert insp_121.returncode == 1
    assert insp_out_121 == {}

    pub_121, _ = _run_publish_step(pub_dir, "Publish GitHub release", "v1.2.1", env)
    assert pub_121.returncode == 1
    assert "highest published release v1.2.2" in pub_121.stdout
    assert len(_read_write_log(write_log)) == writes_after_122

    state = json.loads(state_file.read_text(encoding="utf-8"))
    rel_121 = next(r for r in state["releases"] if r["tag_name"] == "v1.2.1")
    assert rel_121["draft"] is True


def test_publish_release_handles_stale_prepare_outputs_on_rerun(tmp_path: Path):
    stale_older_dir = tmp_path / "stale-older"
    stale_older_dir.mkdir()
    _copy_publish_tools(stale_older_dir)
    _write_synthetic_release_artifacts(stale_older_dir, "v1.9.1")
    env_older, _state_file, _assets_dir, write_log_older = _setup_stateful_gh_env(
        stale_older_dir,
        releases=[
            {"id": 1, "tag_name": "v1.9.0", "draft": False, "prerelease": False, "assets": []},
            {"id": 2, "tag_name": "v1.10.0", "draft": False, "prerelease": False, "assets": []},
        ],
    )
    res_older, _ = _run_publish_step(stale_older_dir, "Publish GitHub release", "v1.9.1", env_older)
    assert res_older.returncode == 1
    assert "highest published release v1.10.0" in res_older.stdout
    assert _read_write_log(write_log_older) == []

    stale_done_dir = tmp_path / "stale-already-published"
    stale_done_dir.mkdir()
    _copy_publish_tools(stale_done_dir)
    artifacts = _write_synthetic_release_artifacts(stale_done_dir, "v1.9.1")
    bundle_bytes = artifacts["bundle"].read_bytes()
    checksum_bytes = artifacts["checksum"].read_bytes()
    sbom_bytes = artifacts["sbom"].read_bytes()
    env_done, _state_done, _assets_done, write_log_done = _setup_stateful_gh_env(
        stale_done_dir,
        releases=[
            {
                "id": 1,
                "tag_name": "v1.9.1",
                "draft": False,
                "prerelease": False,
                "assets": [
                    _asset_record(101, artifacts["bundle"].name, bundle_bytes),
                    _asset_record(102, artifacts["checksum"].name, checksum_bytes),
                    _asset_record(103, artifacts["sbom"].name, sbom_bytes),
                ],
            }
        ],
        stored_assets={
            ("v1.9.1", artifacts["bundle"].name): bundle_bytes,
            ("v1.9.1", artifacts["checksum"].name): checksum_bytes,
            ("v1.9.1", artifacts["sbom"].name): sbom_bytes,
        },
    )
    insp_done, insp_out_done = _run_publish_step(
        stale_done_dir,
        "Inspect GitHub release state",
        "v1.9.1",
        env_done,
    )
    assert insp_done.returncode == 0, insp_done.stdout + insp_done.stderr
    assert insp_out_done == {"should_publish": "false", "state": "published"}
    assert _read_write_log(write_log_done) == []


def test_release_lineage_steps_require_event_sha_to_match_tagged_commit(tmp_path: Path):
    repo, _origin, sha_120 = _create_prepare_release_repo(
        tmp_path,
        "1.2.0",
        changelog_sections=[("1.2.0", "2026-12-01", "Baseline.")],
    )
    _git_cmd(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@engramai.co",
        "-c",
        "tag.gpgSign=false",
        "tag",
        "-a",
        "v1.2.0",
        sha_120,
        "-m",
        "Release v1.2.0",
    )
    _git_cmd(repo, "push", "--quiet", "origin", "refs/tags/v1.2.0")

    (repo / "README.md").write_text("newer main commit\n", encoding="utf-8")
    sha_newer = _commit_and_push_main(repo, "newer commit on main")
    _git_cmd(repo, "checkout", "--quiet", "refs/tags/v1.2.0")

    output_file = tmp_path / "commit-output.txt"
    bad_release_commit = subprocess.run(
        ["/bin/bash", "-c", step_script("release.yml", "Resolve release commit")],
        cwd=repo,
        env={
            **os.environ,
            "RELEASE_TAG": "v1.2.0",
            "EVENT_SHA": sha_newer,
            "GITHUB_OUTPUT": str(output_file),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_release_commit.returncode == 1
    assert "does not match tag v1.2.0" in bad_release_commit.stderr

    good_release_commit = subprocess.run(
        ["/bin/bash", "-c", step_script("release.yml", "Resolve release commit")],
        cwd=repo,
        env={
            **os.environ,
            "RELEASE_TAG": "v1.2.0",
            "EVENT_SHA": sha_120,
            "GITHUB_OUTPUT": str(output_file),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert good_release_commit.returncode == 0, good_release_commit.stderr
    assert output_file.read_text(encoding="utf-8") == f"sha={sha_120}\n"

    bad_publish_lineage = subprocess.run(
        ["/bin/bash", "-c", step_script("publish-release.yml", "Verify tag and commit lineage")],
        cwd=repo,
        env={
            **os.environ,
            "RELEASE_SHA": sha_120,
            "RELEASE_TAG": "v1.2.0",
            "EVENT_SHA": sha_newer,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_publish_lineage.returncode == 1
    assert "workflow event commit" in bad_publish_lineage.stderr

    good_publish_lineage = subprocess.run(
        ["/bin/bash", "-c", step_script("publish-release.yml", "Verify tag and commit lineage")],
        cwd=repo,
        env={
            **os.environ,
            "RELEASE_SHA": sha_120,
            "RELEASE_TAG": "v1.2.0",
            "EVENT_SHA": sha_120,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert good_publish_lineage.returncode == 0, good_publish_lineage.stderr


def _all_passing_ci_jobs() -> list[dict[str, object]]:
    return [
        {"name": name, "status": "completed", "conclusion": "success"}
        for name in verify_release_ci.REQUIRED_CI_JOB_NAMES
    ]


def test_release_verify_main_ci_checks_accepts_paginated_latest_attempt_even_if_publish_failed(
    tmp_path: Path,
):
    work_dir = tmp_path / "verify-ci-ok"
    work_dir.mkdir()
    _copy_publish_tools(work_dir)
    target_sha = "b" * 40
    passing_jobs = _all_passing_ci_jobs()
    mid = len(passing_jobs) // 2

    env, _state_file, _assets_dir, _write_log = _setup_stateful_gh_env(
        work_dir,
        ci_runs_pages=[
            {
                "total_count": 3,
                "workflow_runs": [
                    {
                        "id": 100,
                        "run_number": 50,
                        "run_attempt": 1,
                        "head_sha": target_sha,
                        "head_branch": "main",
                        "event": "push",
                        "path": ".github/workflows/ci.yml",
                        "status": "completed",
                        "conclusion": "failure",
                        "created_at": "2026-12-08T01:00:00Z",
                    },
                    {
                        "id": 101,
                        "run_number": 51,
                        "run_attempt": 1,
                        "head_sha": target_sha,
                        "head_branch": "main",
                        "event": "workflow_dispatch",
                        "path": ".github/workflows/ci.yml",
                        "status": "completed",
                        "conclusion": "success",
                        "created_at": "2026-12-08T01:05:00Z",
                    },
                ],
            },
            {
                "total_count": 3,
                "workflow_runs": [
                    {
                        "id": 102,
                        "run_number": 52,
                        "run_attempt": 2,
                        "head_sha": target_sha,
                        "head_branch": "main",
                        "event": "push",
                        "path": ".github/workflows/ci.yml",
                        "status": "completed",
                        "conclusion": "failure",
                        "created_at": "2026-12-08T01:10:00Z",
                    }
                ],
            },
        ],
        ci_jobs_by_key={
            "100:1": [
                {
                    "jobs": [
                        {"name": "Backend checks", "status": "completed", "conclusion": "failure"}
                    ]
                }
            ],
            "102:1": [
                {
                    "jobs": [
                        {"name": "Dependency audit", "status": "completed", "conclusion": "failure"}
                    ]
                }
            ],
            "102:2": [
                {"jobs": passing_jobs[:mid]},
                {
                    "jobs": [
                        *passing_jobs[mid:],
                        {
                            "name": "Local upgrade (macOS)",
                            "status": "completed",
                            "conclusion": "skipped",
                        },
                        {
                            "name": "Publish release / Publish source release",
                            "status": "completed",
                            "conclusion": "failure",
                        },
                    ]
                },
            ],
        },
        extra_env={"RELEASE_SHA": target_sha},
    )

    res = subprocess.run(
        ["/bin/bash", "-c", step_script("release.yml", "Verify main CI checks succeeded")],
        cwd=work_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "run 102 (attempt 2)" in res.stdout


@pytest.mark.parametrize(
    ("mutated_job", "mutated_status", "mutated_conclusion"),
    [
        ("CI required", "completed", "skipped"),
        ("Backend checks", "completed", "failure"),
        ("Backend tests (core)", "completed", "cancelled"),
        ("Backend tests (eval)", "completed", "skipped"),
        ("Backend tests (upgrade 1/3)", "missing", None),
        ("Backend tests (upgrade 2/3)", "completed", "failure"),
        ("Backend tests (upgrade 3/3)", "completed", "cancelled"),
        ("Backend (pytest)", "completed", "skipped"),
        ("Frontend (lint, types, tests, build)", "missing", None),
        ("Admin (isolated)", "in_progress", None),
        ("Migration and deployment contracts", "completed", "skipped"),
        ("Secret and artifact scan", "completed", "failure"),
        ("Dependency audit", "completed", "cancelled"),
    ],
)
def test_release_verify_main_ci_checks_rejects_missing_failed_cancelled_or_skipped_jobs(
    tmp_path: Path,
    mutated_job: str,
    mutated_status: str,
    mutated_conclusion: str | None,
):
    work_dir = tmp_path / "verify-ci-fail"
    work_dir.mkdir()
    _copy_publish_tools(work_dir)
    target_sha = "c" * 40

    jobs = []
    for entry in _all_passing_ci_jobs():
        if entry["name"] == mutated_job:
            if mutated_status == "missing":
                continue
            jobs.append(
                {
                    "name": mutated_job,
                    "status": mutated_status,
                    "conclusion": mutated_conclusion,
                }
            )
        else:
            jobs.append(entry)

    env, _state_file, _assets_dir, _write_log = _setup_stateful_gh_env(
        work_dir,
        ci_runs_pages=[
            {
                "total_count": 2,
                "workflow_runs": [
                    {
                        "id": 200,
                        "run_number": 60,
                        "run_attempt": 1,
                        "head_sha": target_sha,
                        "head_branch": "main",
                        "event": "push",
                        "path": ".github/workflows/ci.yml",
                        "status": "completed",
                        "conclusion": "success",
                        "created_at": "2026-12-08T01:00:00Z",
                    },
                    {
                        "id": 201,
                        "run_number": 61,
                        "run_attempt": 2,
                        "head_sha": target_sha,
                        "head_branch": "main",
                        "event": "push",
                        "path": ".github/workflows/ci.yml",
                        "status": "completed",
                        "conclusion": "failure",
                        "created_at": "2026-12-08T01:10:00Z",
                    },
                ],
            }
        ],
        ci_jobs_by_key={
            "200:1": [{"jobs": _all_passing_ci_jobs()}],
            "201:1": [{"jobs": _all_passing_ci_jobs()}],
            "201:2": [{"jobs": jobs}],
        },
        extra_env={"RELEASE_SHA": target_sha},
    )

    res = subprocess.run(
        ["/bin/bash", "-c", step_script("release.yml", "Verify main CI checks succeeded")],
        cwd=work_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res.returncode == 1
    assert mutated_job in res.stdout


def test_release_verify_main_ci_checks_rejects_missing_push_run_on_main(tmp_path: Path):
    work_dir = tmp_path / "verify-ci-no-run"
    work_dir.mkdir()
    _copy_publish_tools(work_dir)
    target_sha = "d" * 40
    env, _state_file, _assets_dir, _write_log = _setup_stateful_gh_env(
        work_dir,
        ci_runs_pages=[
            {
                "total_count": 1,
                "workflow_runs": [
                    {
                        "id": 300,
                        "run_number": 70,
                        "run_attempt": 1,
                        "head_sha": target_sha,
                        "head_branch": "feature",
                        "event": "pull_request",
                        "path": ".github/workflows/ci.yml",
                        "status": "completed",
                        "conclusion": "success",
                        "created_at": "2026-12-08T01:00:00Z",
                    }
                ],
            }
        ],
        ci_jobs_by_key={"300:1": [{"jobs": _all_passing_ci_jobs()}]},
        extra_env={"RELEASE_SHA": target_sha},
    )
    res = subprocess.run(
        ["/bin/bash", "-c", step_script("release.yml", "Verify main CI checks succeeded")],
        cwd=work_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert res.returncode == 1
    assert "no ci.yml push workflow run on main" in res.stdout


@pytest.mark.parametrize(
    ("asset_scenario", "expect_precheck_ok", "expect_inspect_ok"),
    [
        ("complete", True, True),
        ("missing_all", False, False),
        ("missing_sbom", False, False),
        ("modified_bundle", True, False),
        ("modified_sbom", True, False),
    ],
)
def test_ci_prepare_to_publish_verifies_published_release_at_head_across_asset_states(
    tmp_path: Path,
    asset_scenario: str,
    expect_precheck_ok: bool,
    expect_inspect_ok: bool,
):
    ci_workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    publish_job_if = ci_workflow["jobs"]["publish-release"]["if"]
    assert "needs.prepare-release.outputs.should_publish == 'true'" in publish_job_if

    repo, _origin, sha_121 = _create_prepare_release_repo(
        tmp_path,
        "1.2.1",
        changelog_sections=[("1.2.1", "2026-12-08", "Verify published release at HEAD.")],
    )
    _copy_publish_tools(repo)
    _git_cmd(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@engramai.co",
        "-c",
        "tag.gpgSign=false",
        "tag",
        "-a",
        "v1.2.1",
        sha_121,
        "-m",
        "Release v1.2.1",
    )
    _git_cmd(repo, "push", "--quiet", "origin", "refs/tags/v1.2.1")

    (tmp_path / "published-original").mkdir()
    published_artifacts = _write_synthetic_release_artifacts(
        tmp_path / "published-original",
        "v1.2.1",
        sbom_created="2026-12-08T01:00:00Z",
        sbom_namespace="https://anchore.com/syft/dir/.-original",
    )
    _write_synthetic_release_artifacts(
        repo,
        "v1.2.1",
        sbom_created="2026-12-08T02:45:00Z",
        sbom_namespace="https://anchore.com/syft/dir/.-rerun",
    )

    stored_assets = {
        ("v1.2.1", published_artifacts["bundle"].name): published_artifacts["bundle"].read_bytes(),
        ("v1.2.1", published_artifacts["checksum"].name): published_artifacts[
            "checksum"
        ].read_bytes(),
        ("v1.2.1", published_artifacts["sbom"].name): published_artifacts["sbom"].read_bytes(),
    }
    if asset_scenario == "missing_all":
        stored_assets = {}
    elif asset_scenario == "missing_sbom":
        del stored_assets[("v1.2.1", published_artifacts["sbom"].name)]
    elif asset_scenario == "modified_bundle":
        stored_assets[("v1.2.1", published_artifacts["bundle"].name)] = b"tampered-bundle-bytes"
    elif asset_scenario == "modified_sbom":
        tampered_dir = tmp_path / "tampered"
        tampered_dir.mkdir()
        tampered = _write_synthetic_release_artifacts(
            tampered_dir,
            "v1.2.1",
            sbom_packages=[{"name": "mutated-pkg", "SPDXID": "SPDXRef-bad", "versionInfo": "9.0"}],
        )
        stored_assets[("v1.2.1", published_artifacts["sbom"].name)] = tampered["sbom"].read_bytes()

    remote_assets = [
        _asset_record(asset_id, name, stored_assets[("v1.2.1", name)])
        for asset_id, name in (
            (101, published_artifacts["bundle"].name),
            (102, published_artifacts["checksum"].name),
            (103, published_artifacts["sbom"].name),
        )
        if ("v1.2.1", name) in stored_assets
    ]

    env, _state_file, _assets_dir, write_log = _setup_stateful_gh_env(
        tmp_path,
        releases=[
            {
                "id": 1,
                "tag_name": "v1.2.0",
                "draft": False,
                "prerelease": False,
                "assets": [],
            },
            {
                "id": 2,
                "tag_name": "v1.2.1",
                "draft": False,
                "prerelease": False,
                "assets": remote_assets,
            },
        ],
        stored_assets=stored_assets,
    )

    prepare_output = tmp_path / "prepare-output.txt"
    prepare_output.touch()
    prep_res = subprocess.run(
        ["/bin/bash", "-c", step_script("ci.yml", "Decide release and create tag")],
        cwd=repo,
        env={
            **env,
            "RELEASE_SHA": sha_121,
            "GITHUB_OUTPUT": str(prepare_output),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert prep_res.returncode == 0, prep_res.stdout + prep_res.stderr
    prep_out = dict(
        line.split("=", maxsplit=1)
        for line in prepare_output.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert prep_out == {
        "should_publish": "true",
        "action": "verify",
        "tag": "v1.2.1",
        "sha": sha_121,
    }
    publish_job_should_run = prep_out["should_publish"] == "true"
    assert publish_job_should_run is True
    publish_mode = "publish" if prep_out["action"] in ("tag", "resume") else prep_out["action"]
    assert publish_mode == "verify"

    pre_res, _ = _run_publish_step(
        repo,
        "Pre-check release state and SemVer monotonicity",
        prep_out["tag"],
        env,
        mode=publish_mode,
    )
    assert pre_res.returncode == (0 if expect_precheck_ok else 1), pre_res.stdout + pre_res.stderr

    insp_res, insp_out = _run_publish_step(
        repo,
        "Inspect GitHub release state",
        prep_out["tag"],
        env,
        mode=publish_mode,
    )
    assert insp_res.returncode == (0 if expect_inspect_ok else 1), insp_res.stdout + insp_res.stderr
    if expect_inspect_ok:
        assert insp_out == {"should_publish": "false", "state": "published"}
        assert insp_out["should_publish"] != "true"
    else:
        assert insp_out == {}
    assert _read_write_log(write_log) == []

    (repo / "README.md").write_text("# Docs commit after v1.2.1\n", encoding="utf-8")
    sha_followup = _commit_and_push_main(repo, "docs commit after v1.2.1")
    followup_output = tmp_path / "followup-output.txt"
    followup_output.touch()
    followup_res = subprocess.run(
        ["/bin/bash", "-c", step_script("ci.yml", "Decide release and create tag")],
        cwd=repo,
        env={
            **env,
            "RELEASE_SHA": sha_followup,
            "GITHUB_OUTPUT": str(followup_output),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert followup_res.returncode == 0, followup_res.stdout + followup_res.stderr
    followup_out = dict(
        line.split("=", maxsplit=1)
        for line in followup_output.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert followup_out == {
        "should_publish": "false",
        "action": "skip",
        "tag": "v1.2.1",
        "sha": sha_followup,
    }


def test_publish_release_recovers_from_interrupted_starter_upload_and_publishes(tmp_path: Path):
    work_dir = tmp_path / "starter-recovery"
    work_dir.mkdir()
    _copy_publish_tools(work_dir)
    artifacts = _write_synthetic_release_artifacts(work_dir, "v1.2.1")

    env_first, state_file, assets_dir, write_log = _setup_stateful_gh_env(
        work_dir,
        releases=[
            {
                "id": 1,
                "tag_name": "v1.2.0",
                "draft": False,
                "prerelease": False,
                "assets": [],
            }
        ],
        extra_env={"FAKE_GH_STARTER_UPLOAD_ON": artifacts["checksum"].name},
    )

    first_res, _ = _run_publish_step(work_dir, "Publish GitHub release", "v1.2.1", env_first)
    assert first_res.returncode == 1
    assert "starter" in first_res.stdout or "502" in first_res.stdout

    mid_state = json.loads(state_file.read_text(encoding="utf-8"))
    rel_mid = next(r for r in mid_state["releases"] if r["tag_name"] == "v1.2.1")
    assert rel_mid["draft"] is True
    mid_assets = {a["name"]: a for a in rel_mid["assets"]}
    assert mid_assets[artifacts["bundle"].name]["state"] == "uploaded"
    assert mid_assets[artifacts["checksum"].name]["state"] == "starter"
    starter_id = mid_assets[artifacts["checksum"].name]["id"]
    assert isinstance(starter_id, int) and starter_id > 0
    assert artifacts["sbom"].name not in mid_assets
    assert not any("--draft=false" in entry for entry in _read_write_log(write_log))

    env_retry = {k: v for k, v in env_first.items() if k != "FAKE_GH_STARTER_UPLOAD_ON"}
    writes_before_retry = len(_read_write_log(write_log))

    insp_res, insp_out = _run_publish_step(
        work_dir,
        "Inspect GitHub release state",
        "v1.2.1",
        env_retry,
    )
    assert insp_res.returncode == 0, insp_res.stdout + insp_res.stderr
    assert insp_out == {"should_publish": "true", "state": "draft"}

    retry_res, _ = _run_publish_step(work_dir, "Publish GitHub release", "v1.2.1", env_retry)
    assert retry_res.returncode == 0, retry_res.stdout + retry_res.stderr

    retry_writes = _read_write_log(write_log)[writes_before_retry:]
    assert retry_writes[0][:2] == ["release", "edit"]
    assert "--draft=true" in retry_writes[0]
    assert [
        "api",
        "--method",
        "DELETE",
        f"repos/engramai-co/trading-max/releases/assets/{starter_id}",
    ] in retry_writes
    assert not any(entry[:2] == ["release", "delete-asset"] for entry in retry_writes)
    upload_call = next(entry for entry in retry_writes if entry[:2] == ["release", "upload"])
    assert "--clobber" not in upload_call
    assert artifacts["bundle"].name not in " ".join(upload_call)
    assert artifacts["checksum"].name in " ".join(upload_call)
    assert artifacts["sbom"].name in " ".join(upload_call)
    assert retry_writes[-1][:2] == ["release", "edit"]
    assert "--draft=false" in retry_writes[-1]

    final_state = json.loads(state_file.read_text(encoding="utf-8"))
    rel_final = next(r for r in final_state["releases"] if r["tag_name"] == "v1.2.1")
    assert rel_final["draft"] is False
    assert {a["name"] for a in rel_final["assets"]} == {
        artifacts["bundle"].name,
        artifacts["checksum"].name,
        artifacts["sbom"].name,
    }
    assert all(a["state"] == "uploaded" for a in rel_final["assets"])
    for key in ("bundle", "checksum", "sbom"):
        assert (assets_dir / "v1.2.1" / artifacts[key].name).read_bytes() == artifacts[
            key
        ].read_bytes()


def test_publish_release_draft_fails_on_ordinary_download_outage_for_uploaded_asset(tmp_path: Path):
    work_dir = tmp_path / "download-outage"
    work_dir.mkdir()
    _copy_publish_tools(work_dir)
    artifacts = _write_synthetic_release_artifacts(work_dir, "v1.2.1")

    env, state_file, _assets_dir, write_log = _setup_stateful_gh_env(
        work_dir,
        releases=[
            {
                "id": 1,
                "tag_name": "v1.2.0",
                "draft": False,
                "prerelease": False,
                "assets": [],
            },
            {
                "id": 2,
                "tag_name": "v1.2.1",
                "draft": True,
                "prerelease": False,
                "assets": [
                    {
                        "id": 201,
                        "name": artifacts["bundle"].name,
                        "size": artifacts["bundle"].stat().st_size,
                        "state": "uploaded",
                    }
                ],
            },
        ],
        stored_assets={
            ("v1.2.1", artifacts["bundle"].name): artifacts["bundle"].read_bytes(),
        },
        extra_env={"FAKE_GH_FAIL_DOWNLOAD_ON": artifacts["bundle"].name},
    )

    res, _ = _run_publish_step(work_dir, "Publish GitHub release", "v1.2.1", env)
    assert res.returncode == 1
    assert "synthetic download failure" in res.stdout

    writes = _read_write_log(write_log)
    assert not any(entry[:2] == ["api", "--method"] and "DELETE" in entry for entry in writes)
    assert not any(entry[:2] == ["release", "delete-asset"] for entry in writes)
    assert not any(entry[:2] == ["release", "upload"] for entry in writes)
    assert not any("--draft=false" in entry for entry in writes)

    state = json.loads(state_file.read_text(encoding="utf-8"))
    rel_121 = next(r for r in state["releases"] if r["tag_name"] == "v1.2.1")
    assert rel_121["draft"] is True


@pytest.mark.parametrize(
    ("mutation", "mutate_after_precheck", "expected_reason"),
    [
        ("withdrawn_to_draft", False, "draft"),
        ("deleted", False, "missing"),
        ("changed_to_prerelease", False, "published prerelease"),
        ("withdrawn_to_draft", True, "draft"),
        ("deleted", True, "missing"),
    ],
)
def test_ci_prepare_to_publish_verify_mode_fails_with_zero_writes_when_release_changes_state(
    tmp_path: Path,
    mutation: str,
    mutate_after_precheck: bool,
    expected_reason: str,
):
    repo, _origin, sha_121 = _create_prepare_release_repo(
        tmp_path,
        "1.2.1",
        changelog_sections=[("1.2.1", "2026-12-08", "Read-only verify mode guard.")],
    )
    _copy_publish_tools(repo)
    _git_cmd(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@engramai.co",
        "-c",
        "tag.gpgSign=false",
        "tag",
        "-a",
        "v1.2.1",
        sha_121,
        "-m",
        "Release v1.2.1",
    )
    _git_cmd(repo, "push", "--quiet", "origin", "refs/tags/v1.2.1")

    artifacts = _write_synthetic_release_artifacts(repo, "v1.2.1")
    bundle_bytes = artifacts["bundle"].read_bytes()
    checksum_bytes = artifacts["checksum"].read_bytes()
    sbom_bytes = artifacts["sbom"].read_bytes()
    env, state_file, _assets_dir, write_log = _setup_stateful_gh_env(
        tmp_path,
        releases=[
            {
                "id": 1,
                "tag_name": "v1.2.0",
                "draft": False,
                "prerelease": False,
                "assets": [],
            },
            {
                "id": 2,
                "tag_name": "v1.2.1",
                "draft": False,
                "prerelease": False,
                "assets": [
                    _asset_record(101, artifacts["bundle"].name, bundle_bytes),
                    _asset_record(102, artifacts["checksum"].name, checksum_bytes),
                    _asset_record(103, artifacts["sbom"].name, sbom_bytes),
                ],
            },
        ],
        stored_assets={
            ("v1.2.1", artifacts["bundle"].name): bundle_bytes,
            ("v1.2.1", artifacts["checksum"].name): checksum_bytes,
            ("v1.2.1", artifacts["sbom"].name): sbom_bytes,
        },
    )

    prepare_output = tmp_path / "prepare-output.txt"
    prepare_output.touch()
    prep_res = subprocess.run(
        ["/bin/bash", "-c", step_script("ci.yml", "Decide release and create tag")],
        cwd=repo,
        env={
            **env,
            "RELEASE_SHA": sha_121,
            "GITHUB_OUTPUT": str(prepare_output),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert prep_res.returncode == 0, prep_res.stdout + prep_res.stderr
    prep_out = dict(
        line.split("=", maxsplit=1)
        for line in prepare_output.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert prep_out == {
        "should_publish": "true",
        "action": "verify",
        "tag": "v1.2.1",
        "sha": sha_121,
    }

    publish_mode = "publish" if prep_out["action"] in ("tag", "resume") else prep_out["action"]
    validate_res, validate_out = _run_publish_step(
        repo,
        "Validate release inputs",
        prep_out["tag"],
        env,
        extra_env={
            "REPOSITORY_FORK": "false",
            "REQUESTED_SHA": prep_out["sha"],
            "REQUESTED_TAG": prep_out["tag"],
            "REQUESTED_MODE": publish_mode,
        },
        output_file=tmp_path / "validate-output.txt",
    )
    assert validate_res.returncode == 0, validate_res.stdout + validate_res.stderr
    assert validate_out == {"sha": sha_121, "tag": "v1.2.1", "mode": "verify"}

    def apply_mutation() -> None:
        state = json.loads(state_file.read_text(encoding="utf-8"))
        if mutation == "deleted":
            state["releases"] = [r for r in state["releases"] if r["tag_name"] != "v1.2.1"]
        else:
            rel = next(r for r in state["releases"] if r["tag_name"] == "v1.2.1")
            if mutation == "withdrawn_to_draft":
                rel["draft"] = True
                rel["prerelease"] = False
            elif mutation == "changed_to_prerelease":
                rel["draft"] = False
                rel["prerelease"] = True
        state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")

    if not mutate_after_precheck:
        apply_mutation()

    pre_res, _ = _run_publish_step(
        repo,
        "Pre-check release state and SemVer monotonicity",
        validate_out["tag"],
        env,
        mode=validate_out["mode"],
    )
    if mutate_after_precheck:
        assert pre_res.returncode == 0, pre_res.stdout + pre_res.stderr
        apply_mutation()
    else:
        assert pre_res.returncode == 1
        assert expected_reason in pre_res.stdout

    insp_res, insp_out = _run_publish_step(
        repo,
        "Inspect GitHub release state",
        validate_out["tag"],
        env,
        mode=validate_out["mode"],
    )
    assert insp_res.returncode == 1
    assert expected_reason in insp_res.stdout
    assert insp_out == {}

    pub_res, _ = _run_publish_step(
        repo,
        "Publish GitHub release",
        validate_out["tag"],
        env,
        mode=validate_out["mode"],
    )
    assert pub_res.returncode == 1
    assert "read-only verification mode" in pub_res.stdout
    assert _read_write_log(write_log) == []

    final_state = json.loads(state_file.read_text(encoding="utf-8"))
    matching = [r for r in final_state["releases"] if r["tag_name"] == "v1.2.1"]
    if mutation == "deleted":
        assert matching == []
    elif mutation == "withdrawn_to_draft":
        assert len(matching) == 1
        assert matching[0]["draft"] is True
        assert matching[0]["prerelease"] is False
    elif mutation == "changed_to_prerelease":
        assert len(matching) == 1
        assert matching[0]["draft"] is False
        assert matching[0]["prerelease"] is True


@pytest.mark.parametrize("mode", ["verify", "publish"])
def test_verify_mode_fails_with_zero_writes_when_release_turns_prerelease_and_replaces_asset_before_download(
    tmp_path: Path,
    mode: str,
):
    work_dir = tmp_path / f"toctou-before-download-{mode}"
    work_dir.mkdir()
    _copy_publish_tools(work_dir)
    artifacts = _write_synthetic_release_artifacts(work_dir, "v1.2.1")
    good_bundle_bytes = artifacts["bundle"].read_bytes()
    wrong_bundle_bytes = b"wrong-initial-bundle-bytes"
    checksum_bytes = artifacts["checksum"].read_bytes()
    sbom_bytes = artifacts["sbom"].read_bytes()

    replacement_assets = [
        _asset_record(104, artifacts["bundle"].name, good_bundle_bytes),
        _asset_record(102, artifacts["checksum"].name, checksum_bytes),
        _asset_record(103, artifacts["sbom"].name, sbom_bytes),
    ]
    env, state_file, _assets_dir, write_log = _setup_stateful_gh_env(
        work_dir,
        releases=[
            {
                "id": 1,
                "tag_name": "v1.2.0",
                "draft": False,
                "prerelease": False,
                "assets": [],
            },
            {
                "id": 2,
                "tag_name": "v1.2.1",
                "draft": False,
                "prerelease": False,
                "assets": [
                    _asset_record(101, artifacts["bundle"].name, wrong_bundle_bytes),
                    _asset_record(102, artifacts["checksum"].name, checksum_bytes),
                    _asset_record(103, artifacts["sbom"].name, sbom_bytes),
                ],
            },
        ],
        stored_assets_by_id={
            101: wrong_bundle_bytes,
            102: checksum_bytes,
            103: sbom_bytes,
        },
        hooks=[
            {
                "trigger": "before_asset_download",
                "call_index": 1,
                "release_id": 2,
                "set_release_fields": {"draft": False, "prerelease": True},
                "replace_assets": replacement_assets,
                "remove_asset_ids": [101],
                "copy_assets_by_id": {"104": str(artifacts["bundle"])},
            }
        ],
    )

    insp_res, insp_out = _run_publish_step(
        work_dir,
        "Inspect GitHub release state",
        "v1.2.1",
        env,
        mode=mode,
    )
    assert insp_res.returncode == 1
    assert insp_out == {}
    assert _read_write_log(write_log) == []

    calls = _read_call_log(env)
    assert not any(call[:2] == ["release", "download"] for call in calls)
    assert [
        "api",
        "-H",
        "Accept: application/octet-stream",
        "repos/engramai-co/trading-max/releases/assets/101",
    ] in calls
    assert [
        "api",
        "-H",
        "Accept: application/octet-stream",
        "repos/engramai-co/trading-max/releases/assets/104",
    ] not in calls

    final_state = json.loads(state_file.read_text(encoding="utf-8"))
    assert final_state["hooks"][0]["fired"] is True
    rel_121 = next(r for r in final_state["releases"] if r["id"] == 2)
    assert rel_121["prerelease"] is True
    assert [a["id"] for a in rel_121["assets"]] == [104, 102, 103]


@pytest.mark.parametrize(
    ("mutation", "expected_fragment"),
    [
        ("prerelease_and_replaced_asset_id", "changed state during verification re-check"),
        ("withdrawn_to_draft", "changed state during verification re-check"),
        ("deleted_release", "HTTP 404"),
        ("replaced_asset_id_only", "id 101 -> 104"),
        ("changed_asset_state", "incomplete assets"),
        ("changed_asset_size", "size "),
        ("changed_asset_digest", "digest "),
    ],
)
def test_verify_mode_rechecks_same_release_id_after_downloads_and_fails_on_any_change(
    tmp_path: Path,
    mutation: str,
    expected_fragment: str,
):
    work_dir = tmp_path / f"recheck-{mutation}"
    work_dir.mkdir()
    _copy_publish_tools(work_dir)
    artifacts = _write_synthetic_release_artifacts(work_dir, "v1.2.1")
    bundle_bytes = artifacts["bundle"].read_bytes()
    checksum_bytes = artifacts["checksum"].read_bytes()
    sbom_bytes = artifacts["sbom"].read_bytes()

    initial_assets = [
        _asset_record(101, artifacts["bundle"].name, bundle_bytes),
        _asset_record(102, artifacts["checksum"].name, checksum_bytes),
        _asset_record(103, artifacts["sbom"].name, sbom_bytes),
    ]
    hook: dict[str, object] = {
        "trigger": "before_release_get",
        "call_index": 1,
        "release_id": 2,
    }
    if mutation == "prerelease_and_replaced_asset_id":
        hook["set_release_fields"] = {"draft": False, "prerelease": True}
        hook["replace_assets"] = [
            _asset_record(104, artifacts["bundle"].name, bundle_bytes),
            initial_assets[1],
            initial_assets[2],
        ]
    elif mutation == "withdrawn_to_draft":
        hook["set_release_fields"] = {"draft": True, "prerelease": False}
    elif mutation == "deleted_release":
        hook["delete_release"] = True
    elif mutation == "replaced_asset_id_only":
        hook["replace_assets"] = [
            _asset_record(104, artifacts["bundle"].name, bundle_bytes),
            initial_assets[1],
            initial_assets[2],
        ]
    elif mutation == "changed_asset_state":
        hook["replace_assets"] = [
            _asset_record(101, artifacts["bundle"].name, bundle_bytes, state="starter"),
            initial_assets[1],
            initial_assets[2],
        ]
    elif mutation == "changed_asset_size":
        mutated_bundle = dict(initial_assets[0])
        mutated_bundle["size"] = len(bundle_bytes) + 1
        hook["replace_assets"] = [mutated_bundle, initial_assets[1], initial_assets[2]]
    elif mutation == "changed_asset_digest":
        mutated_bundle = dict(initial_assets[0])
        mutated_bundle["digest"] = "sha256:" + "0" * 64
        hook["replace_assets"] = [mutated_bundle, initial_assets[1], initial_assets[2]]

    env, state_file, _assets_dir, write_log = _setup_stateful_gh_env(
        work_dir,
        releases=[
            {
                "id": 1,
                "tag_name": "v1.2.0",
                "draft": False,
                "prerelease": False,
                "assets": [],
            },
            {
                "id": 2,
                "tag_name": "v1.2.1",
                "draft": False,
                "prerelease": False,
                "assets": initial_assets,
            },
        ],
        stored_assets_by_id={
            101: bundle_bytes,
            102: checksum_bytes,
            103: sbom_bytes,
        },
        hooks=[hook],
    )

    insp_res, insp_out = _run_publish_step(
        work_dir,
        "Inspect GitHub release state",
        "v1.2.1",
        env,
        mode="verify",
    )
    assert insp_res.returncode == 1
    assert expected_fragment in insp_res.stdout
    assert insp_out == {}
    assert _read_write_log(write_log) == []

    calls = _read_call_log(env)
    for asset_id in (101, 102, 103):
        assert [
            "api",
            "-H",
            "Accept: application/octet-stream",
            f"repos/engramai-co/trading-max/releases/assets/{asset_id}",
        ] in calls
    assert ["api", "repos/engramai-co/trading-max/releases/2"] in calls
    assert not any(call[:2] == ["release", "download"] for call in calls)

    final_state = json.loads(state_file.read_text(encoding="utf-8"))
    assert final_state["hooks"][0]["fired"] is True


@pytest.mark.parametrize("mutation", ["replaced_asset_id", "changed_to_prerelease"])
def test_publish_release_prepublish_verification_rechecks_draft_release_id_before_publishing(
    tmp_path: Path,
    mutation: str,
):
    work_dir = tmp_path / f"prepublish-{mutation}"
    work_dir.mkdir()
    _copy_publish_tools(work_dir)
    artifacts = _write_synthetic_release_artifacts(work_dir, "v1.2.1")
    bundle_bytes = artifacts["bundle"].read_bytes()
    checksum_bytes = artifacts["checksum"].read_bytes()
    sbom_bytes = artifacts["sbom"].read_bytes()

    hook: dict[str, object] = {
        "trigger": "before_release_get",
        "call_index": 1,
        "release_id": 2,
    }
    if mutation == "replaced_asset_id":
        hook["replace_assets"] = [
            _asset_record(9999, artifacts["bundle"].name, bundle_bytes),
            _asset_record(1001, artifacts["checksum"].name, checksum_bytes),
            _asset_record(1002, artifacts["sbom"].name, sbom_bytes),
        ]
    else:
        hook["set_release_fields"] = {"draft": False, "prerelease": True}

    env, state_file, _assets_dir, write_log = _setup_stateful_gh_env(
        work_dir,
        releases=[
            {
                "id": 1,
                "tag_name": "v1.2.0",
                "draft": False,
                "prerelease": False,
                "assets": [],
            }
        ],
        hooks=[hook],
    )

    pub_res, _ = _run_publish_step(work_dir, "Publish GitHub release", "v1.2.1", env)
    assert pub_res.returncode == 1

    writes = _read_write_log(write_log)
    assert writes[0][:2] == ["release", "create"]
    assert writes[1][:2] == ["release", "upload"]
    assert not any("--draft=false" in entry for entry in writes)

    calls = _read_call_log(env)
    for asset_id in (1000, 1001, 1002):
        assert [
            "api",
            "-H",
            "Accept: application/octet-stream",
            f"repos/engramai-co/trading-max/releases/assets/{asset_id}",
        ] in calls
    assert ["api", "repos/engramai-co/trading-max/releases/2"] in calls
    assert not any(call[:2] == ["release", "download"] for call in calls)

    final_state = json.loads(state_file.read_text(encoding="utf-8"))
    assert final_state["hooks"][0]["fired"] is True


def test_daily_advisories_collect_partial_results_without_pr_write_access(tmp_path: Path):
    from tools.audit_advisories import advisory_ids

    security = yaml.safe_load((ROOT / ".github/workflows/security.yml").read_text())
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    assert security[True]["schedule"] == [{"cron": "17 3 * * *"}]
    assert "report-advisories" not in ci["jobs"]
    assert security["jobs"]["report-advisories"]["permissions"] == {"issues": "write"}
    assert advisory_ids(tmp_path) == []
    vuln = {"id": "GHSA-abcd-efgh-ijkl"}
    (tmp_path / "admin-python-audit.json").write_text(
        json.dumps({"dependencies": [{"vulns": [vuln, {"id": "CVE-2026-1234"}]}]})
    )
    (tmp_path / "web-audit.json").write_text(
        json.dumps(
            {
                "vulnerabilities": {
                    "package": {
                        "via": [
                            "indirect",
                            {"url": "https://github.com/advisories/GHSA-abcd-efgh-ijkl"},
                            {"url": "GHSA-unsafe\noutput=bad"},
                        ]
                    }
                }
            }
        )
    )
    assert advisory_ids(tmp_path) == ["CVE-2026-1234", "GHSA-abcd-efgh-ijkl"]


def test_audit_distinguishes_the_unindexed_wheel_from_a_clean_scan(tmp_path, capsys):
    from tools.audit_advisories import advisory_ids

    package = {
        "name": "max-connector",
        "skip_reason": "Dependency not found on PyPI and could not be audited: max-connector (0.2.0)",
    }
    report = tmp_path / "python-audit.json"
    finding = {"id": "GHSA-abcd-efgh-ijkl"}
    report.write_text(json.dumps({"dependencies": [package, {"vulns": [finding]}]}))
    assert advisory_ids(tmp_path) == [finding["id"]]
    assert package["skip_reason"] in capsys.readouterr().err
    report.write_text(json.dumps({"dependencies": [package | {"vulns": [finding]}]}))
    assert advisory_ids(tmp_path) == [finding["id"]]
    assert not capsys.readouterr().err
    for unexpected in ({"name": "other"}, {"skip_reason": "network failure"}, {"skip_reason": ""}):
        report.write_text(json.dumps({"dependencies": [package | unexpected]}))
        with pytest.raises(KeyError, match="vulns"):
            advisory_ids(tmp_path)


@pytest.mark.parametrize("workflow", ["ci.yml", "release.yml", "publish-release.yml"])
def test_web_install_disables_dependency_scripts(workflow):
    source = (ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8")
    installs = [line for line in source.splitlines() if "npm ci" in line]
    assert installs and all(
        "npm ci --ignore-scripts --no-audit --no-fund" in line for line in installs
    )
