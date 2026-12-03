from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DEPLOY_SCRIPT = ROOT / "deploy" / "macos" / "deploy.sh"
PRODUCTION_SMOKE_SCRIPT = ROOT / "deploy" / "macos" / "production-smoke.sh"
GIT = shutil.which("git")
if GIT is None:  # pragma: no cover - Git is a repository test prerequisite.
    raise RuntimeError("git executable is required")


def _git(*arguments: str, cwd: Path) -> str:
    return subprocess.run(
        [GIT, *arguments],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def deployment_checkout(tmp_path: Path) -> tuple[Path, str, str]:
    remote = tmp_path / "remote.git"
    source = tmp_path / "source"
    checkout = tmp_path / "service" / "app"
    remote.mkdir()
    source.mkdir()
    _git("init", "--bare", cwd=remote)
    _git("init", "-b", "main", cwd=source)
    _git("config", "user.email", "ci@example.invalid", cwd=source)
    _git("config", "user.name", "CI", cwd=source)
    (source / "README.md").write_text("trusted\n", encoding="utf-8")
    _git("add", "README.md", cwd=source)
    _git("commit", "-m", "trusted", cwd=source)
    _git("remote", "add", "origin", str(remote), cwd=source)
    _git("push", "-u", "origin", "main", cwd=source)
    _git("clone", "--branch", "main", str(remote), str(checkout), cwd=tmp_path)
    _git("config", "user.email", "ci@example.invalid", cwd=checkout)
    _git("config", "user.name", "CI", cwd=checkout)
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
        **os.environ,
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


@pytest.mark.parametrize("retain", ["0", "-1", "invalid"])
def test_backup_rejects_invalid_retention_before_creating_archive(tmp_path: Path, retain: str):
    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("zsh is required to exercise the macOS backup contract")
    destination = tmp_path / "backups"
    result = subprocess.run(
        [zsh, str(ROOT / "deploy/macos/backup.sh"), str(destination)],
        env={
            **os.environ,
            "TRADING_MAX_BACKUP_RETAIN": retain,
            "TRADING_MAX_STATE_ROOT": str(tmp_path / "state"),
            "TRADING_MAX_SERVICE_ROOT": str(tmp_path / "service"),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 64
    assert "positive integer" in result.stderr
    assert not destination.exists()


def test_backup_rejects_destination_inside_state_root(tmp_path: Path):
    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("zsh is required to exercise the macOS backup contract")
    service = tmp_path / "service"
    binary = service / "app/.venv/bin/python"
    binary.parent.mkdir(parents=True)
    binary.symlink_to(sys.executable)
    state = tmp_path / "state"
    state.mkdir()
    destination = state / "backups"
    result = subprocess.run(
        [zsh, str(ROOT / "deploy/macos/backup.sh"), str(destination)],
        env={
            **os.environ,
            "TRADING_MAX_STATE_ROOT": str(state),
            "TRADING_MAX_SERVICE_ROOT": str(service),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "outside the state root" in result.stderr
    assert not destination.exists()


@pytest.mark.parametrize("packed", [False, True])
def test_macos_backup_excludes_environment_variants_and_is_private(tmp_path: Path, packed):
    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("zsh is required to exercise the macOS backup contract")
    service = tmp_path / "service"
    binary = service / "app/.venv/bin/python"
    binary.parent.mkdir(parents=True)
    # Preserve the real virtualenv prefix; a relocated interpreter symlink
    # would run the base interpreter without installed project dependencies.
    import shlex

    binary.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
    binary.chmod(0o755)
    validator = service / "app/tools/verify_backup_archive.py"
    validator.parent.mkdir()
    shutil.copy2(ROOT / "tools/verify_backup_archive.py", validator)
    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE fixture (value TEXT)")
    (state / "watchlist.json").write_text("{}")
    if packed:
        from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore

        store = ContentAddressedArtifactStore(state / "artifacts")
        item = store.put_json(key="fixture.json", payload={"v": 1})
        SnapshotStore(state, artifacts=store).publish(
            scope="accounts", source="fixture", artifacts=[item]
        )
        aid = item.ref.artifact_id
        original = store.content_bytes(aid)
        store.packs.add({"artifact/" + aid: original})
        store.path_for(aid).unlink()
    for name in (".env.local", ".env.bak", "bootstrap.env.bak"):
        (state / name).write_text("SYNTHETIC_SECRET=exclude-me")
    destination = tmp_path / "backups"
    result = subprocess.run(
        [zsh, str(ROOT / "deploy/macos/backup.sh"), str(destination)],
        env={
            **os.environ,
            "TRADING_MAX_STATE_ROOT": str(state),
            "TRADING_MAX_SERVICE_ROOT": str(service),
            "TRADING_MAX_BACKUP_RETAIN": "14",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    (archive,) = destination.glob("trading_max-*.tar.gz")
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    with tarfile.open(archive, "r:gz") as handle:
        names = handle.getnames()
    assert "state/./watchlist.json" in names or "state/watchlist.json" in names
    assert not any(".env" in name for name in names)
    if packed:
        with tarfile.open(archive, "r:gz") as handle:
            assert handle.extractfile("state/artifacts/sha256/" + aid).read() == original
        assert not any("object-packs" in name for name in names)


def test_macos_backup_repository_mode_execs_cli_with_baseline_signals(tmp_path: Path):
    import json
    import shlex
    import signal

    from trading_max.backup_repository import BackupRepository

    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("zsh is required to exercise the macOS backup contract")

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE fixture (value TEXT)")

    def run_repo(service: Path, *, extra_env: dict[str, str] | None = None):
        env = {
            **os.environ,
            "TRADING_MAX_BACKUP_FORMAT": "repository",
            "TRADING_MAX_STATE_ROOT": str(state),
            "TRADING_MAX_SERVICE_ROOT": str(service),
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [zsh, str(ROOT / "deploy/macos/backup.sh")],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    # 1. Pre-Python / startup failures emit no shell fallback JSON and log to stderr only.
    missing_cli_service = tmp_path / "missing-cli-service"
    missing_py = missing_cli_service / "app/.venv/bin/python"
    missing_py.parent.mkdir(parents=True)
    missing_py.symlink_to(sys.executable)
    missing_res = run_repo(missing_cli_service)
    assert missing_res.returncode == 2
    assert missing_res.stdout == ""
    assert "manage_backups.py" in missing_res.stderr

    # 2. Relocated base Python failing to import trading_max inside manage_backups.py
    #    emits one failed JSON record with runId and ModuleNotFoundError.
    broken_pkg_service = tmp_path / "broken-pkg-service"
    broken_py = broken_pkg_service / "app/.venv/bin/python"
    broken_py.parent.mkdir(parents=True)
    broken_py.write_text(
        "#!/bin/sh\nexec " + shlex.quote(str(Path(sys.executable).resolve())) + ' "$@"\n'
    )
    broken_py.chmod(0o755)
    broken_cli = broken_pkg_service / "app/tools/manage_backups.py"
    broken_cli.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "tools/manage_backups.py", broken_cli)
    broken_env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "VIRTUAL_ENV"}}
    broken_env.update(
        {
            "PYTHONNOUSERSITE": "1",
            "TRADING_MAX_BACKUP_FORMAT": "repository",
            "TRADING_MAX_STATE_ROOT": str(state),
            "TRADING_MAX_SERVICE_ROOT": str(broken_pkg_service),
        }
    )
    broken_res = subprocess.run(
        [zsh, str(ROOT / "deploy/macos/backup.sh")],
        env=broken_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert broken_res.returncode != 0
    broken_lines = broken_res.stdout.splitlines()
    assert len(broken_lines) == 1
    broken_payload = json.loads(broken_lines[0])
    assert broken_payload["status"] == "failed"
    assert broken_payload["runId"]
    assert "ModuleNotFoundError" in broken_payload["error"]

    # 3. Repository construction failure and healthy run via exec each emit one JSON line.
    service = tmp_path / "service"
    python_bin = service / "app/.venv/bin/python"
    python_bin.parent.mkdir(parents=True)
    python_bin.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
    python_bin.chmod(0o755)
    cli_path = service / "app/tools/manage_backups.py"
    cli_path.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "tools/manage_backups.py", cli_path)

    repo_root = service / "backups/repository"
    repo_root.mkdir(parents=True)
    (repo_root / "blobs").symlink_to(tmp_path / "nowhere")
    bad_repo_res = run_repo(service)
    assert bad_repo_res.returncode == 1
    bad_repo_lines = bad_repo_res.stdout.splitlines()
    assert len(bad_repo_lines) == 1
    bad_repo_payload = json.loads(bad_repo_lines[0])
    assert bad_repo_payload["status"] == "failed"
    assert bad_repo_payload["runId"]
    assert "ValueError" in bad_repo_payload["error"]
    (repo_root / "blobs").unlink()

    ok_res = run_repo(service)
    assert ok_res.returncode == 0, ok_res.stdout + ok_res.stderr
    ok_lines = ok_res.stdout.splitlines()
    assert len(ok_lines) == 1
    ok_payload = json.loads(ok_lines[0])
    assert ok_payload["status"] == "succeeded"
    assert ok_payload["runId"]

    # 4. SIGINT sent either to the process group or directly to the exec'd PID during
    #    checkpoint-copy cancels cleanly with -SIGINT, deferred/interrupted, and 0 new manifests.
    for index in range(1200):
        (state / f"item-{index:04d}.txt").write_text(f"synthetic-{index}\n", encoding="utf-8")

    sig_service = tmp_path / "sig-service"
    sig_py = sig_service / "app/.venv/bin/python"
    sig_py.parent.mkdir(parents=True)
    sig_py.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
    sig_py.chmod(0o755)
    sig_cli = sig_service / "app/tools/manage_backups.py"
    sig_cli.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "tools/manage_backups.py", sig_cli)
    sig_env = {
        **os.environ,
        "TRADING_MAX_BACKUP_FORMAT": "repository",
        "TRADING_MAX_STATE_ROOT": str(state),
        "TRADING_MAX_SERVICE_ROOT": str(sig_service),
        "TRADING_MAX_BACKUP_STDERR_PROGRESS": "true",
    }

    for send_to_group in (True, False):
        proc = subprocess.Popen(
            [zsh, str(ROOT / "deploy/macos/backup.sh")],
            env=sig_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        saw_copy = False
        stderr_lines: list[str] = []
        try:
            assert proc.stderr is not None
            for line in proc.stderr:
                stderr_lines.append(line)
                if "checkpoint-copy" in line:
                    saw_copy = True
                    if send_to_group:
                        os.killpg(proc.pid, signal.SIGINT)
                    else:
                        proc.send_signal(signal.SIGINT)
                    break
            stdout, rest_err = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
        stderr_lines.append(rest_err)
        assert saw_copy, "".join(stderr_lines)
        assert proc.returncode == -signal.SIGINT, "".join(stderr_lines)
        out_lines = stdout.splitlines()
        assert len(out_lines) == 1, stdout
        payload = json.loads(out_lines[0])
        assert payload["status"] == "deferred"
        assert payload["reason"] == "interrupted"
        assert "KeyboardInterrupt" in payload["error"]
        assert payload["runId"]
        assert list(BackupRepository(sig_service / "backups/repository").snapshots.iterdir()) == []
