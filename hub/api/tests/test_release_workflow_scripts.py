"""Run release workflow shell decisions with synthetic GitHub responses."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
import yaml

from tools import run_ci_pytest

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


@pytest.mark.parametrize(
    ("sha", "tag", "expected_ok"),
    [
        ("a" * 40, "v1.2.3", True),
        ("A" * 40, "v1.2.3", False),
        ("a" * 39, "v1.2.3", False),
        ("a" * 40 + "$(touch injected)", "v1.2.3", False),
        ("a" * 40, "main", False),
        ("a" * 40, "v01.2.3", False),
        ("a" * 40, "v1.2.3$(touch injected)", False),
    ],
)
def test_publish_release_inputs_are_validated_as_data_before_checkout(
    tmp_path: Path,
    sha: str,
    tag: str,
    expected_ok: bool,
):
    output = tmp_path / "output"
    result = subprocess.run(
        ["/bin/bash", "-c", step_script("publish-release.yml", "Validate release inputs")],
        cwd=tmp_path,
        env={
            **os.environ,
            "REQUESTED_SHA": sha,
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
        assert output.read_text() == f"sha={sha}\ntag={tag}\n"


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

    assert ci_workflow["jobs"]["secret-scan"] == security_workflow["jobs"]["secret-scan"]
    assert ci_workflow["jobs"]["dependency-audit"] == security_workflow["jobs"]["dependency-audit"]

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
    assert (
        ci_workflow["concurrency"]["group"]
        == "ci-${{ github.event_name == 'pull_request' && github.ref || github.sha }}"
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
        "group": "publish-release-${{ inputs.tag }}",
        "cancel-in-progress": False,
    }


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
        assert "if" not in jobs[job_id]
        assert "strategy" not in jobs[job_id]

    checks_job = jobs["backend-checks"]
    assert checks_job["name"] == "Backend checks"
    checks_runs = [step.get("run", "") for step in checks_job["steps"]]
    checks_text = "\n".join(checks_runs)
    for required_fragment in (
        "npm run oauth:install",
        "npm run test:llm",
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

    core_job = jobs["backend-tests-core"]
    assert core_job["name"] == "Backend tests (core)"
    core_text = "\n".join(step.get("run", "") for step in core_job["steps"])
    assert "tools/run_ci_pytest.py" in core_text
    assert "--durations=25" in core_text
    assert "hub/api/tests" in core_text
    assert "--ignore=hub/api/tests/test_assistant_chat_eval_gate.py" in core_text
    assert "--ignore=hub/api/tests/test_local_upgrade.py" in core_text
    assert " -n " not in f" {core_text} "

    eval_job = jobs["backend-tests-eval"]
    assert eval_job["name"] == "Backend tests (eval)"
    assert any(
        str(step.get("uses", "")).startswith("actions/setup-node@") for step in eval_job["steps"]
    )
    eval_text = "\n".join(step.get("run", "") for step in eval_job["steps"])
    assert "tools/run_ci_pytest.py" in eval_text
    assert "--durations=25" in eval_text
    assert "hub/api/tests/test_assistant_chat_eval_gate.py" in eval_text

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
        assert "hub/api/tests/test_local_upgrade.py" in upgrade_text

    aggregator = jobs["backend"]
    assert aggregator["name"] == "Backend (pytest)"
    assert aggregator["if"] == "always()"
    assert aggregator["needs"] == expected_backend_jobs
    verify_step = aggregator["steps"][0]
    assert verify_step["env"] == {
        "CHECKS_RESULT": "${{ needs.backend-checks.result }}",
        "CORE_RESULT": "${{ needs.backend-tests-core.result }}",
        "EVAL_RESULT": "${{ needs.backend-tests-eval.result }}",
        "UPGRADE_1_RESULT": "${{ needs.backend-tests-upgrade-1.result }}",
        "UPGRADE_2_RESULT": "${{ needs.backend-tests-upgrade-2.result }}",
        "UPGRADE_3_RESULT": "${{ needs.backend-tests-upgrade-3.result }}",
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
        "@pytest.mark.parametrize('n', range(6))\n"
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
    assert len(all_ids) == 7
    assert not (tmp_path / "collect-summary.md").exists()

    shard_lists = [
        collect_nodeids("--shard-index", str(idx), "--shard-count", "3") for idx in (1, 2, 3)
    ]
    assert [len(items) for items in shard_lists] == [3, 2, 2]
    combined = [nodeid for items in shard_lists for nodeid in items]
    assert len(combined) == len(all_ids)
    assert set(combined) == set(all_ids)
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
    assert "Shard 1/3 (3/7 tests)" in summary_text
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
    assert "github.event_name == 'push' && github.ref == 'refs/heads/main'" in operations_if

    prepare_job = ci_workflow["jobs"]["prepare-release"]
    assert prepare_job["needs"] == [
        "backend",
        "frontend",
        "admin",
        "operations",
        "secret-scan",
        "dependency-audit",
    ]
    assert prepare_job["permissions"] == {"contents": "write"}
    for guard in (
        "github.event_name == 'push'",
        "github.ref == 'refs/heads/main'",
        "!github.event.repository.fork",
        "github.repository == 'engramai-co/trading-max'",
    ):
        assert guard in prepare_job["if"]
    assert "always()" not in prepare_job["if"]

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
    }
    for guard in (
        "github.event_name == 'push'",
        "github.ref == 'refs/heads/main'",
        "!github.event.repository.fork",
        "github.repository == 'engramai-co/trading-max'",
        "needs.prepare-release.outputs.should_publish == 'true'",
    ):
        assert guard in ci_publish_job["if"]

    publish_triggers = publish_workflow[True]
    assert set(publish_triggers.keys()) == {"workflow_call"}
    publish_inputs = publish_triggers["workflow_call"]["inputs"]
    assert set(publish_inputs.keys()) == {"sha", "tag"}
    assert publish_inputs["sha"]["required"] is True
    assert publish_inputs["tag"]["required"] is True

    publish_job = publish_workflow["jobs"]["publish"]
    assert publish_job["permissions"] == {
        "contents": "write",
        "id-token": "write",
        "attestations": "write",
    }
    publish_steps_text = "\n".join(step.get("run", "") for step in publish_job["steps"])
    publish_uses = [str(step.get("uses", "")) for step in publish_job["steps"] if step.get("uses")]
    assert "pytest" not in publish_steps_text
    assert "npm run build" not in publish_steps_text
    assert "uv sync" not in publish_steps_text
    for expected_fragment in (
        "tools/check_release_version.py",
        "tools/check_changelog_entry.py",
        "tools/extract_release_notes.py",
        "tools/check_release_readiness.py --public",
        "tools/check_public_history.py",
        "git archive --format=tar.gz",
        "sha256sum",
        "gh release create",
        "gh release edit",
        "gh release upload",
    ):
        assert expected_fragment in publish_steps_text
    assert any(ref.startswith("anchore/sbom-action@") for ref in publish_uses)
    assert any(ref.startswith("actions/attest-build-provenance@") for ref in publish_uses)

    release_triggers = release_workflow[True]
    assert set(release_triggers.keys()) == {"workflow_dispatch"}
    validate_text = "\n".join(
        step.get("run", "") for step in release_workflow["jobs"]["validate"]["steps"]
    )
    assert "uv run pytest hub/api/tests hub/backend/tests" in validate_text
    assert "npm run build" in validate_text
    release_publish_job = release_workflow["jobs"]["publish"]
    assert release_publish_job["needs"] == "validate"
    assert release_publish_job["uses"] == "./.github/workflows/publish-release.yml"
    assert release_publish_job["permissions"] == {
        "contents": "write",
        "id-token": "write",
        "attestations": "write",
    }
    assert release_publish_job["with"] == {
        "sha": "${{ needs.validate.outputs.sha }}",
        "tag": "${{ needs.validate.outputs.tag }}",
    }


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
            "false",
            "skip",
        ),
    ],
)
def test_ci_prepare_release_resumes_or_skips_when_tag_already_points_to_head(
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
