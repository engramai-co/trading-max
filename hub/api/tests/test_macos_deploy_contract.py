from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DEPLOY_SCRIPT = ROOT / "deploy" / "macos" / "deploy.sh"
PRODUCTION_SMOKE_SCRIPT = ROOT / "deploy" / "macos" / "production-smoke.sh"
GIT = shutil.which("git")
if GIT is None:  # pragma: no cover - Git is a repository test prerequisite.
    raise RuntimeError("git executable is required")


_ISOLATED_GIT_CONFIG_ARGS: tuple[str, ...] = (
    "-c",
    "init.templateDir=",
    "-c",
    "gc.auto=0",
    "-c",
    "maintenance.auto=false",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "tag.gpgsign=false",
    "-c",
    f"core.excludesFile={os.devnull}",
    "-c",
    f"core.attributesFile={os.devnull}",
)


def _isolated_git_env(base_env: dict[str, str] | os._Environ[str] | None = None) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    env = {k: v for k, v in source.items() if not k.startswith("GIT_")}
    env.pop("XDG_CONFIG_HOME", None)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_ATTR_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(*arguments: str, cwd: Path) -> str:
    result = subprocess.run(
        [GIT, *_ISOLATED_GIT_CONFIG_ARGS, *arguments],
        cwd=cwd,
        env=_isolated_git_env(),
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(arguments)} failed in {cwd} with exit code {result.returncode}:\n"
            f"{result.stdout}{result.stderr}"
        )
    return result.stdout.strip()


def _configure_isolated_repo(repo: Path) -> None:
    git_dir = repo / ".git" if (repo / ".git").is_dir() else repo
    info_dir = git_dir / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    exclude = info_dir / "exclude"
    if not exclude.exists():
        exclude.write_text("", encoding="utf-8")
    for key, value in (
        ("user.email", "ci@example.invalid"),
        ("user.name", "CI"),
        ("gc.auto", "0"),
        ("maintenance.auto", "false"),
        ("core.fsmonitor", "false"),
        ("commit.gpgsign", "false"),
        ("tag.gpgsign", "false"),
        ("core.excludesFile", os.devnull),
        ("core.attributesFile", os.devnull),
    ):
        _git("config", key, value, cwd=repo)


@pytest.fixture
def deployment_checkout(tmp_path: Path) -> tuple[Path, str, str]:
    remote = tmp_path / "remote.git"
    source = tmp_path / "source"
    checkout = tmp_path / "service" / "app"
    remote.mkdir()
    source.mkdir()
    _git("init", "--template=", "--bare", cwd=remote)
    (remote / "info").mkdir(parents=True, exist_ok=True)
    (remote / "info" / "exclude").write_text("", encoding="utf-8")
    _git("init", "--template=", "-b", "main", cwd=source)
    _configure_isolated_repo(source)
    (source / "README.md").write_text("trusted\n", encoding="utf-8")
    _git("add", "README.md", cwd=source)
    _git("commit", "-m", "trusted", cwd=source)
    _git("remote", "add", "origin", str(remote), cwd=source)
    _git("push", "-u", "origin", "main", cwd=source)
    _git("clone", "--branch", "main", str(remote), str(checkout), cwd=tmp_path)
    _configure_isolated_repo(checkout)
    (checkout / "UNREVIEWED.md").write_text("untrusted\n", encoding="utf-8")
    _git("add", "UNREVIEWED.md", cwd=checkout)
    _git("commit", "-m", "untrusted", cwd=checkout)
    untrusted = _git("rev-parse", "HEAD", cwd=checkout)
    (source / "README.md").write_text("trusted\nupdated\n", encoding="utf-8")
    _git("add", "README.md", cwd=source)
    _git("commit", "-m", "trusted update", cwd=source)
    trusted = _git("rev-parse", "HEAD", cwd=source)
    _git("push", "origin", "main", cwd=source)
    return checkout, trusted, untrusted


def _run_deploy_validation(checkout: Path, target: str) -> subprocess.CompletedProcess[str]:
    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("zsh is required to exercise the macOS deploy contract")
    environment = {
        **_isolated_git_env(),
        "TRADING_MAX_APP_ROOT": str(checkout),
        "TRADING_MAX_DEPLOY_VALIDATE_ONLY": "true",
    }
    return subprocess.run(
        [zsh, str(DEPLOY_SCRIPT), target],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def test_deploy_rejects_non_sha_target(tmp_path: Path) -> None:
    checkout = tmp_path / "app"
    checkout.mkdir()
    result = _run_deploy_validation(checkout, "main")
    assert result.returncode == 64
    assert "full lowercase 40-character commit SHA" in result.stderr


def test_deploy_accepts_only_commits_reachable_from_main(
    deployment_checkout: tuple[Path, str, str],
) -> None:
    checkout, trusted, untrusted = deployment_checkout

    accepted = _run_deploy_validation(checkout, trusted)
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert "validation-only deployment contract passed" in accepted.stdout

    rejected = _run_deploy_validation(checkout, untrusted)
    assert rejected.returncode == 65
    assert "is not reachable from origin/main" in rejected.stdout


def test_production_smoke_checks_dynamic_web_routes() -> None:
    script = PRODUCTION_SMOKE_SCRIPT.read_text(encoding="utf-8")

    assert 'for route in "/" "/health" "/analytics"' in script
    assert '"/health"' in script
    assert '"/analytics"' in script


def test_cold_dashboard_has_its_own_deadline_and_failure_is_fatal() -> None:
    script = PRODUCTION_SMOKE_SCRIPT.read_text().split('health="$(fetch_json')[0]
    calls = """
curl() {
    echo "$*" >&2
    case "$*" in
        */v1/dashboard) return 28 ;;
    esac
}
fetch_json "$API_BASE/ready"
"""
    dashboard = next(
        line
        for line in PRODUCTION_SMOKE_SCRIPT.read_text().splitlines()
        if line.startswith('fetch_json "$API_BASE/v1/dashboard"')
    )
    result = subprocess.run(
        [
            shutil.which("zsh") or "/bin/bash",
            "-c",
            script + calls + dashboard + "\necho unexpected",
        ],
        capture_output=True,
        text=True,
        env={"PATH": os.defpath},
        check=False,
    )
    assert result.returncode == 28
    assert "--max-time 15 http://127.0.0.1:8421/ready" in result.stderr
    assert "--max-time 30 http://127.0.0.1:8421/v1/dashboard" in result.stderr
    assert "Smoke failed on /v1/dashboard" in result.stderr
    assert "unexpected" not in result.stdout
