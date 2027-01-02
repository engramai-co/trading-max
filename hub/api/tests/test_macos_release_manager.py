"""Exercise cutover failures using real retained directories and state files."""

from __future__ import annotations

import errno
import hashlib
import importlib.util
import io
import json
import os
import plistlib
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from trading_max.infrastructure import SqliteDatabase

from tools import publish_release, runtime_manifest

SCRIPT = Path(__file__).resolve().parents[3] / "deploy/macos/release-manager.py"
spec = importlib.util.spec_from_file_location("release_manager", SCRIPT)
assert spec and spec.loader
manager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manager)


def test_model_rollback_preserves_business_writes_and_broker_settings(tmp_path):
    migrations = SCRIPT.parents[2] / "hub/backend/migrations"
    previous_migrations = tmp_path / "old-migrations"
    previous_migrations.mkdir()
    for source in migrations.glob("*.sql"):
        if source.name < "0019":
            shutil.copyfile(source, previous_migrations / source.name)
    database = tmp_path / "trading_max.db"
    SqliteDatabase(database, previous_migrations).close()
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE llm_route_policy SET default_route='deepseek/deepseek-v4-flash'")
        for provider in ("deepseek", "trading212"):
            connection.execute(
                "INSERT INTO integration_settings (integration_id,provider,enabled,updated_at) "
                "VALUES (?,?,1,'before')",
                (provider + ":default", provider),
            )
        connection.execute("CREATE TABLE synthetic_account_records (value INTEGER)")
        connection.execute("INSERT INTO synthetic_account_records VALUES (100)")
    snapshot = tmp_path / "previous-models.json"
    manager.capture_llm_settings(database, snapshot)
    assert snapshot.stat().st_mode & 0o777 == 0o600
    assert "trading212" not in snapshot.read_text()
    SqliteDatabase(database, migrations).close()
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE llm_route_policy SET default_route='openai-codex/gpt-5.6-luna'")
        connection.execute(
            "INSERT INTO integration_settings (integration_id,provider,enabled,updated_at) "
            "VALUES ('openai-codex:default','openai-codex',1,'after')"
        )
        connection.execute("UPDATE integration_settings SET revision=2 WHERE provider='trading212'")
        connection.execute("INSERT INTO synthetic_account_records VALUES (200)")
    manager.restore_llm_settings(database, snapshot)
    old = SqliteDatabase(database, previous_migrations)
    with old.read() as connection:
        assert (
            connection.execute("SELECT default_route FROM llm_route_policy").fetchone()[0]
            == "deepseek/deepseek-v4-flash"
        )
        assert (
            connection.execute(
                "SELECT enabled FROM integration_settings WHERE provider='deepseek'"
            ).fetchone()[0]
            == 1
        )
        assert (
            connection.execute(
                "SELECT count(*) FROM integration_settings WHERE provider='openai-codex'"
            ).fetchone()[0]
            == 0
        )
        assert (
            connection.execute(
                "SELECT revision FROM integration_settings WHERE provider='trading212'"
            ).fetchone()[0]
            == 2
        )
        assert (
            connection.execute("SELECT sum(value) FROM synthetic_account_records").fetchone()[0]
            == 300
        )
    old.close()


def test_invalid_model_restore_is_transactional(tmp_path):
    database = tmp_path / "trading_max.db"
    SqliteDatabase(database).close()
    with sqlite3.connect(database) as connection:
        before = connection.execute("SELECT * FROM llm_route_policy").fetchall()
    snapshot = tmp_path / "invalid.json"
    snapshot.write_text(json.dumps({"integrations": [], "routes": [{"unknown": "invalid"}]}))
    with pytest.raises(RuntimeError, match="incompatible"):
        manager.restore_llm_settings(database, snapshot)
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT * FROM llm_route_policy").fetchall() == before


def test_shared_node_is_immutable_independent_of_source_and_survives_retired_release(tmp_path):
    source = tmp_path / "source-node"
    source.write_text("#!/bin/sh\nprintf 'v22.22.2\\n'\n")
    source.chmod(0o755)
    shared = tmp_path / "toolchains/node-blobs"
    releases = [tmp_path / name for name in ("one", "two")]
    for release in releases:
        release.mkdir()
    first, second = [
        manager.pin_node_runtime(release, str(source), shared=shared) for release in releases
    ]
    assert first.stat().st_ino == second.stat().st_ino
    assert first.stat().st_ino != source.stat().st_ino
    assert not first.stat().st_mode & 0o222
    original = first.read_bytes()
    source.write_text("external source changed")
    first.unlink()
    assert second.read_bytes() == original
    assert next(shared.iterdir()).stat().st_nlink == 2


def test_shared_node_rejects_tampering_before_reuse(tmp_path):
    source = tmp_path / "source-node"
    source.write_text("#!/bin/sh\nprintf 'v22.22.2\\n'\n")
    source.chmod(0o755)
    shared = tmp_path / "toolchains/node-blobs"
    first = tmp_path / "first"
    first.mkdir()
    manager.pin_node_runtime(first, str(source), shared=shared)
    blob = next(shared.iterdir())
    blob.chmod(0o755)
    blob.write_text("tampered")
    second = tmp_path / "second"
    second.mkdir()
    with pytest.raises(RuntimeError, match="corrupt or writable"):
        manager.pin_node_runtime(second, str(source), shared=shared)
    assert not (second / ".node-runtime/node").exists()


class SimulatedHost(manager.Deployment):
    def __init__(self, directory: Path, failure: str | None = None):
        service = directory / "service"
        app = service / "app"
        app.mkdir(parents=True)
        (app / "build").write_text("old installed runtime")
        state = directory / "state"
        (state / "secrets").mkdir(parents=True)
        (state / "secrets/trading_max.env").write_text("SYNTHETIC_SETTING=before\n")
        (state / "trading_max.db").write_text("existing data\n")
        super().__init__("a" * 40, service, app, state)
        self.agents = directory / "LaunchAgents"
        self.log_dir = directory / "logs"
        self.agents.mkdir(parents=True, exist_ok=True)
        for svc in manager.SERVICES:
            label = f"com.engram.trading-max-{svc}"
            (self.agents / f"{label}.plist").write_bytes(
                plistlib.dumps(
                    {
                        "Label": label,
                        "StandardOutPath": str(self.log_dir / f"{svc}.log"),
                        "StandardErrorPath": str(self.log_dir / f"{svc}.error.log"),
                    }
                )
            )
        self.failure = failure
        self.events: list[str] = []
        self.running = True

    def check(self, event: str) -> None:
        self.events.append(event)
        if event == self.failure:
            self.failure = None
            raise RuntimeError("simulated " + event)

    def build(self) -> None:
        assert (self.app / "build").read_text() == "old installed runtime"
        assert self.running
        (self.candidate / "build").write_text("new installed runtime")
        self.check("build")

    def capture_configuration(self) -> None:
        self.private.mkdir(parents=True)
        (self.private / "previous.env").write_bytes(self.env_file.read_bytes())
        self.started_services = list(manager.SERVICES)
        self.check("capture")

    def stop(self) -> None:
        self.running = False
        self.check("stop")

    def prepare_log_rotation(self) -> None:
        super().prepare_log_rotation()
        self.check("prepare-log-rotation")

    def rotate_logs(self) -> None:
        super().rotate_logs()
        self.check("rotate-logs")

    def capture_models(self) -> None:
        assert not self.running
        self.check("capture-models")

    def activate(self) -> None:
        super().activate()
        self.check("activate")

    def configure(self) -> None:
        self.env_file.write_text("SYNTHETIC_SETTING=after\n")
        self.check("configure")

    def migrate(self) -> None:
        with (self.state / "trading_max.db").open("a") as stream:
            stream.write("compatible migration\n")
        self.check("migrate")

    def start(self, *, restore=False) -> None:
        self.running = True
        self.check("restore-services" if restore else "start")

    def health(self) -> None:
        assert self.running
        self.check("health")

    def smoke(self) -> None:
        self.check("smoke")


@pytest.fixture
def runtime_package(tmp_path, monkeypatch):
    host = SimulatedHost(tmp_path, failure="smoke")
    tag = "v1.2.3"
    (host.candidate / "VERSION").write_text(tag[1:] + "\n")
    with monkeypatch.context() as patch:
        patch.setattr(host, "run", lambda *args, **kwargs: SimpleNamespace(stdout=host.target))
        host._stamp_build_info()
    package = tmp_path / "package"
    package.mkdir()
    stem = f"trading-max-{tag}-macos-arm64"
    runtime = package / f"{stem}.tar.gz"
    inventory = package / f"{stem}.spdx.json"
    inventory.write_bytes(b'{"spdxVersion":"SPDX-2.3","packages":[{"name":"synthetic"}]}')
    for name in (".node-runtime/node", ".venv/bin/python", "apps/web/.next/standalone/server.js"):
        entry = host.candidate / name
        entry.parent.mkdir(parents=True)
        entry.write_bytes(b"synthetic runtime")
    with tarfile.open(runtime, "w:gz") as archive:
        archive.add(host.candidate, arcname=".")
    release = {
        "id": 42,
        "tag_name": tag,
        "draft": False,
        "prerelease": False,
        "immutable": True,
        "html_url": f"https://github.com/engramai-co/trading-max/releases/tag/{tag}",
        "assets": [
            {
                "name": name,
                "id": index,
                "size": len(name),
                "state": "uploaded",
                "digest": "sha256:" + hashlib.sha256(name.encode()).hexdigest(),
            }
            for index, name in enumerate(publish_release.expected_asset_names(tag), 1)
        ],
    }
    return host, tag, release, runtime, inventory


@pytest.mark.parametrize("fault", ["runtime", "inventory", "release", "smoke"])
def test_runtime_manifest_rehearses_rejection_and_rollback(
    runtime_package, tmp_path, monkeypatch, fault
):
    builder, tag, release, runtime, inventory = runtime_package
    approved = runtime_manifest.candidate_manifest(runtime.parent, tag, builder.target, release)
    host = SimulatedHost(tmp_path / "Receiving Mac", failure="smoke")
    database = host.state / "trading_max.db"
    original = database.stat()
    checked = []
    if fault == "release":
        release["id"] += 1
    elif fault in {"runtime", "inventory"}:
        with (runtime if fault == "runtime" else inventory).open("ab") as stream:
            stream.write(b" ")

    def checked_build():
        runtime_manifest.candidate_manifest(
            runtime.parent, tag, host.target, release, expected=approved
        )
        with tarfile.open(runtime, "r:gz") as archive:
            archive.extractall(host.candidate, filter="data")
        host.check("unpack")

    def checked_smoke():
        checked.append(host.app.resolve(strict=True))
        assert os.path.samestat(original, database.stat())
        if checked[-1] == host.candidate:
            assert json.loads((host.app / ".build-info.json").read_bytes()) == builder.build_info
            assert (host.app / ".venv/bin/python").read_bytes() == b"synthetic runtime"
        SimulatedHost.smoke(host)

    monkeypatch.setattr(host, "build", checked_build)
    monkeypatch.setattr(host, "smoke", checked_smoke)
    if fault == "smoke":
        with pytest.raises(RuntimeError, match="simulated smoke"):
            host.execute()
        assert checked == [host.candidate, host.previous]
        assert host.app.resolve() == host.previous
        assert host.events.count("unpack") == 1
        assert json.loads(host.record.read_text())["phase"] == "rolled-back"
    else:
        with pytest.raises(ValueError, match="manifest mismatch"):
            host.execute()
        assert not host.events
        assert not any(host.candidate.iterdir())
        assert json.loads(host.record.read_text())["phase"] == "failed-before-cutover"
    assert host.running
    assert (host.app / "build").read_text() == "old installed runtime"


def test_runtime_manifest_requires_matching_build_and_immutable_source(runtime_package):
    host, tag, release, runtime, _ = runtime_package
    with pytest.raises(ValueError, match="Build stamp"):
        runtime_manifest.candidate_manifest(runtime.parent, tag, "b" * 40, release)
    release["immutable"] = False
    with pytest.raises(ValueError, match="immutable"):
        runtime_manifest.candidate_manifest(runtime.parent, tag, host.target, release)
    release["immutable"] = True
    release["assets"][0]["state"] = "starter"
    with pytest.raises(ValueError, match="incomplete"):
        runtime_manifest.candidate_manifest(runtime.parent, tag, host.target, release)


@pytest.mark.parametrize("filename", ["VERSION", ".venv/bin/python", ".build-info.json"])
def test_runtime_manifest_rejects_invalid_archive_identity(runtime_package, filename):
    host, tag, release, runtime, _ = runtime_package
    entry = host.candidate / filename
    if filename == "VERSION":
        entry.write_text("2.0.0")
    elif filename == ".venv/bin/python":
        entry.unlink()
    with tarfile.open(runtime, "w:gz") as archive:
        archive.add(host.candidate, arcname=".")
        if filename == ".build-info.json":
            archive.add(entry, arcname=filename)
    with pytest.raises(ValueError, match=r"Incorrect VERSION|Missing runtime files|duplicate"):
        runtime_manifest.candidate_manifest(runtime.parent, tag, host.target, release)


def test_runtime_manifest_cli_requires_independent_evidence(
    runtime_package, tmp_path, capsysbinary
):
    host, tag, release, runtime, _ = runtime_package
    snapshot = tmp_path / "release.json"
    snapshot.write_text(json.dumps(release))
    args = [str(runtime.parent), "--tag", tag, "--commit", host.target, "--release", str(snapshot)]
    runtime_manifest.main(args)
    manifest = tmp_path / "manifest.json"
    manifest.write_bytes(capsysbinary.readouterr().out)
    runtime_manifest.main([*args, "--check", str(manifest)])
    inside = manifest.rename(runtime.parent / manifest.name)
    with pytest.raises(SystemExit) as failure:
        runtime_manifest.main([*args, "--check", str(inside)])
    assert failure.value.code == 1
    assert b"separately" in capsysbinary.readouterr().err


@pytest.mark.parametrize(
    "failure",
    [
        "build",
        "capture",
        "stop",
        "capture-models",
        "activate",
        "configure",
        "migrate",
        "start",
        "health",
        "smoke",
    ],
)
def test_failed_upgrade_restores_complete_runtime_without_rebuilding(tmp_path: Path, failure: str):
    host = SimulatedHost(tmp_path, failure)
    with pytest.raises(RuntimeError, match="simulated"):
        host.execute()
    assert host.running
    assert (host.app / "build").read_text() == "old installed runtime"
    assert host.env_file.read_text() == "SYNTHETIC_SETTING=before\n"
    assert host.events.count("build") == 1
    record = json.loads(host.record.read_text())
    assert record["phase"] == (
        "failed-before-cutover" if failure in {"build", "capture"} else "rolled-back"
    )
    if failure in {"migrate", "start", "health", "smoke"}:
        assert "compatible migration" in (host.state / "trading_max.db").read_text()


@pytest.mark.parametrize("failure", ["build", "health", "smoke", "rollback"])
def test_deploy_exit_distinguishes_completed_automatic_rollback(tmp_path, monkeypatch, failure):
    host = SimulatedHost(tmp_path, failure)
    monkeypatch.setattr(manager, "Deployment", lambda *_: host)
    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(host.service))
    monkeypatch.setenv("TRADING_MAX_APP_ROOT", str(host.app))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(host.state))
    monkeypatch.setattr(sys, "argv", ["release-manager.py", host.target])

    def smoke():
        if failure == "rollback" or host.phase == "checking":
            raise subprocess.CalledProcessError(42, "smoke")

    if failure in {"rollback", "smoke"}:
        monkeypatch.setattr(host, "smoke", smoke)
    if failure == "rollback":
        with pytest.raises(RuntimeError, match="rollback failed"):
            manager.main()
    elif failure == "build":
        with pytest.raises(RuntimeError, match="simulated build"):
            manager.main()
    else:
        assert manager.main() == 80
        assert host.running and host.app.resolve() == host.previous
        assert json.loads(host.record.read_text())["phase"] == "rolled-back"


def test_final_protected_main_smoke_fails_inside_cutover(tmp_path: Path, monkeypatch):
    host = SimulatedHost(tmp_path)
    monkeypatch.setattr(manager, "__file__", str(tmp_path / "release-manager.py"))
    monkeypatch.setattr(SimulatedHost, "smoke", manager.Deployment.smoke)
    for root, name in ((host.app, "old"), (host.candidate, "new")):
        script = root / "deploy/macos/production-smoke.sh"
        script.parent.mkdir(parents=True)
        script.write_text(f"#!/bin/sh\necho {name} >> ../smokes\n")
        script.chmod(0o700)
    final = tmp_path / "production-smoke.sh"
    final.write_text("#!/bin/sh\necho final >> ../smokes\nexit 42\n")
    final.chmod(0o700)

    with pytest.raises(subprocess.CalledProcessError) as failure:
        host.execute()
    assert failure.value.returncode == 42
    assert (host.candidate.parent / "smokes").read_text().splitlines() == ["new", "final", "old"]
    assert host.running and host.app.resolve() == host.previous
    assert host.env_file.read_text() == "SYNTHETIC_SETTING=before\n"
    assert json.loads(host.record.read_text())["phase"] == "rolled-back"


@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize(
    ("phase", "operation"),
    [
        ("stopping", None),
        ("activating", None),
        ("configuring", None),
        ("migrating", None),
        ("starting", None),
        ("checking", None),
        ("healthy", None),
        ("rolling-back", None),
        ("rollback-failed", None),
        ("rolled-back", None),
        ("stopping", "capture-models"),
        ("activating", "activate"),
        ("configuring", "configure"),
        ("migrating", "migrate"),
        ("starting", "start"),
        ("checking", "health"),
        ("rolling-back", "restore-services"),
        ("configuring", "replace"),
    ],
)
def test_persistent_enospc_keeps_previous_runtime_or_recovers_after_freeing_space(
    tmp_path: Path, monkeypatch, phase: str, operation: str | None, managed: bool
):
    rollback = phase in {"rolling-back", "rollback-failed", "rolled-back"}
    host = SimulatedHost(tmp_path, failure="smoke" if rollback else None)
    if managed:
        host.previous = host.active = host.releases / "bbbbbbbbbbbb-oldbuild"
        host.app.rename(host.previous)
        host.app.symlink_to(host.previous)

    full = False
    atomic_write = manager.atomic_write

    def refuse_write(*args, **kwargs):
        raise OSError(errno.ENOSPC, "no space")

    def fill_disk():
        nonlocal full
        full = True
        disk.setattr(manager, "atomic_write", refuse_write)
        disk.setattr(manager, "_atomic_write_in_dir", refuse_write)
        disk.setattr(Path, "symlink_to", refuse_write)
        if operation == "replace":
            disk.setattr(Path, "replace", refuse_write)
        refuse_write()

    def journal(path, content, *args, **kwargs):
        if operation is None and path == host.record and json.loads(content)["phase"] == phase:
            fill_disk()
        atomic_write(path, content, *args, **kwargs)

    def check(event):
        SimulatedHost.check(host, event)
        if event == operation or (operation == "replace" and event == "configure"):
            fill_disk()

    with monkeypatch.context() as disk:
        disk.setattr(host, "check", check)
        disk.setattr(manager, "atomic_write", journal)
        if phase == "rollback-failed":

            def fail_restore(*, restore=False):
                if restore:
                    raise RuntimeError("simulated bootstrap failure")
                SimulatedHost.start(host)

            disk.setattr(host, "start", fail_restore)
        with pytest.raises(RuntimeError, match=f"ENOSPC during {phase}") as error:
            host.execute()

    assert full
    assert not list(host.service.glob(".app-*"))
    assert (host.candidate / "build").read_text() == "new installed runtime"
    if phase == "healthy":
        assert host.running and host.app.resolve() == host.candidate
        assert host.events[-2:] == ["health", "smoke"]
        assert json.loads(host.record.read_text())["phase"] == "checking"
        return
    if operation == "replace":
        assert not host.app.exists() and not host.app.is_symlink()
        assert (host.previous / "build").read_text() == "old installed runtime"
    else:
        assert (host.app / "build").read_text() == "old installed runtime"
    if phase == "stopping" and operation is None:
        assert host.running and "stop" not in host.events
        return
    assert str(host.record) in str(error.value)
    assert json.loads(host.record.read_text())["phase"] in manager._IN_PROGRESS_PHASES
    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(host.service))
    monkeypatch.setenv("TRADING_MAX_APP_ROOT", str(host.app))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(host.state))
    monkeypatch.setattr(manager.Deployment, "stop", lambda self: host.stop())
    monkeypatch.setattr(
        manager.Deployment, "start", lambda self, *, restore: host.start(restore=restore)
    )
    monkeypatch.setattr(manager.Deployment, "health", lambda self: host.health())
    monkeypatch.setattr(manager.Deployment, "smoke", lambda self: host.smoke())
    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(host.record)])
    assert manager.main() == 0
    assert host.running and (host.app / "build").read_text() == "old installed runtime"
    assert host.env_file.read_text() == "SYNTHETIC_SETTING=before\n"
    assert json.loads(host.record.read_text())["phase"] == "rolled-back"


def test_success_retains_old_build_and_recovery_uses_it(tmp_path: Path):
    host = SimulatedHost(tmp_path)
    host.execute()
    assert host.app.is_symlink()
    assert host.app.resolve() == host.candidate
    assert (host.previous / "build").read_text() == "old installed runtime"
    assert json.loads(host.record.read_text())["phase"] == "healthy"
    host.rollback()
    assert host.app.resolve() == host.previous
    assert host.events.count("build") == 1
    assert "compatible migration" in (host.state / "trading_max.db").read_text()


def test_stop_unloads_only_current_services(tmp_path: Path):
    host = SimulatedHost(tmp_path)
    calls = []

    def launchctl(*args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="")

    host.run = launchctl
    manager.Deployment.stop(host)
    assert calls == [
        ("launchctl", action, f"gui/{host.uid}/com.engram.trading-max-{service}")
        for service in ("worker", "web", "api")
        for action in ("print", "bootout")
    ]


def test_rejects_retired_backup_service_before_stop(tmp_path, monkeypatch, capsys):
    host = SimulatedHost(tmp_path)
    host.started_services = [*manager.SERVICES, "backup"]
    host.save_record("backing-up")
    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(host.service))
    monkeypatch.setenv("TRADING_MAX_APP_ROOT", str(host.app))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(host.state))
    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(host.record)])
    monkeypatch.setattr(manager.Deployment, "rollback", lambda self: pytest.fail("rollback"))
    with pytest.raises(SystemExit) as exc:
        manager.main()
    assert exc.value.code == 2
    assert "unknown services" in capsys.readouterr().err


def test_pointer_switch_does_not_relocate_previous_symlink_target(tmp_path: Path):
    old = tmp_path / "releases/old"
    new = tmp_path / "releases/new"
    old.mkdir(parents=True)
    new.mkdir()
    (old / "build").write_text("old")
    app = tmp_path / "app"
    app.symlink_to(old)
    manager.point_app(app, new)
    assert app.resolve() == new
    assert (old / "build").read_text() == "old"
    manager.point_app(app, old)
    assert (app / "build").read_text() == "old"


def test_missing_rollback_build_does_not_remove_active_pointer(tmp_path: Path):
    current = tmp_path / "current"
    current.mkdir()
    app = tmp_path / "app"
    app.symlink_to(current)
    with pytest.raises(FileNotFoundError):
        manager.point_app(app, tmp_path / "missing")
    assert app.resolve() == current


def test_interrupted_first_directory_conversion_recovers_missing_app_path(tmp_path: Path):
    host = SimulatedHost(tmp_path)

    def interrupted_activation():
        host.app.rename(host.previous)
        raise KeyboardInterrupt("interrupted before symlink")

    host.activate = interrupted_activation
    with pytest.raises(KeyboardInterrupt):
        host.execute()
    assert (host.app / "build").read_text() == "old installed runtime"
    assert host.running


def test_concurrent_deployment_is_rejected_before_building(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(manager, "DEPLOYMENT_LOCK_TIMEOUT", 0)
    service = tmp_path / "service"
    service.mkdir()
    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(service))
    monkeypatch.setenv("TRADING_MAX_APP_ROOT", str(service / "app"))
    monkeypatch.setattr(sys, "argv", ["release-manager.py", "a" * 40])
    with (service / ".deployment.lock").open("a") as lock:
        manager.fcntl.flock(lock, manager.fcntl.LOCK_EX | manager.fcntl.LOCK_NB)
        with pytest.raises(SystemExit, match="another deployment"):
            manager.main()
    assert not (service / "releases").exists()


def test_deployment_prefers_retained_node_over_changed_host_path(tmp_path: Path, monkeypatch):
    retained = tmp_path / "active/.node-runtime/node"
    retained.parent.mkdir(parents=True)
    retained.write_text('#!/bin/sh\nprintf "v22.22.2\\n"\n')
    retained.chmod(0o700)
    host = tmp_path / "host-node"
    host.write_text('#!/bin/sh\nprintf "v25.8.2\\n"\n')
    host.chmod(0o700)
    monkeypatch.setattr(manager.shutil, "which", lambda _: str(host))
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    pinned = manager.pin_node_runtime(candidate, manager.node_source(tmp_path / "active"))
    assert "v22.22.2" in pinned.read_text()
    assert manager.node_source(tmp_path / "active", str(host)) == str(host)
    with pytest.raises(RuntimeError, match=r"Node\.js 22"):
        manager.pin_node_runtime(tmp_path, manager.node_source(tmp_path / "active", str(host)))


def test_node_runtime_is_retained_and_does_not_follow_host_replacement(tmp_path: Path):
    source = tmp_path / "host-node"
    source.write_text('#!/bin/sh\nprintf "v22.22.2\\n"\n')
    source.chmod(0o700)
    release = tmp_path / "release"
    release.mkdir()
    retained = manager.pin_node_runtime(release, str(source))
    source.write_text('#!/bin/sh\nprintf "v25.8.2\\n"\n')
    assert "v22.22.2" in retained.read_text()
    assert retained.stat().st_mode & 0o100
    with pytest.raises(RuntimeError, match=r"Node\.js 22 is required"):
        manager.pin_node_runtime(tmp_path, str(source))


def test_plist_path_expansion_preserves_xml_characters(tmp_path: Path):
    import plistlib

    original = {
        "ProgramArguments": ["__TRADING_MAX_HOME__/Services/trading-max/app/run.sh"],
        "KeepAlive": True,
    }
    service = tmp_path / "A & B"
    expanded = manager.expand_plist_paths(original, service, tmp_path)
    restored = plistlib.loads(plistlib.dumps(expanded))
    assert restored["ProgramArguments"] == [str(service / "app/run.sh")]
    assert restored["KeepAlive"] is True


def test_deployment_does_not_inherit_another_python_environment(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", "/synthetic/unrelated-venv")
    monkeypatch.setenv("PYTHONPATH", "/synthetic/unrelated-code")
    host = SimulatedHost(tmp_path)
    assert "VIRTUAL_ENV" not in host.environment
    assert "PYTHONPATH" not in host.environment


@pytest.mark.parametrize("eventually_ready", [False, True])
def test_health_waits_for_ready_json_even_when_http_status_is_200(
    tmp_path: Path, monkeypatch, eventually_ready: bool
):
    host = SimulatedHost(tmp_path)
    urls = []
    sleeps = []

    class Response(io.BytesIO):
        status = 200

    def response(url: str, *, timeout: int):
        urls.append(url)
        ready = eventually_ready and len(urls) > 1
        return Response(json.dumps({"status": "ready" if ready else "not_ready"}).encode())

    monkeypatch.setattr(manager, "urlopen", response)
    monkeypatch.setattr(manager.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        host, "run", lambda *args, **kwargs: SimpleNamespace(stdout="state = running")
    )
    if eventually_ready:
        manager.Deployment.health(host)
        assert urls == [
            "http://127.0.0.1:8421/ready",
            "http://127.0.0.1:8421/ready",
            "http://127.0.0.1:3413/",
        ]
        assert sleeps == [2]
    else:
        with pytest.raises(RuntimeError, match="readiness failed"):
            manager.Deployment.health(host)
        assert urls == ["http://127.0.0.1:8421/ready"] * 30
        assert len(sleeps) == 30


def standalone_fixture(tmp_path):
    web = tmp_path / "apps/web"
    standalone = web / ".next/standalone"
    for name in (
        "server.js",
        "node_modules/next/package.json",
        ".next/BUILD_ID",
        ".next/static/a.js",
        "public/logo.svg",
    ):
        path = standalone / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic runtime")
    for name in ("node_modules/build-only/data", ".next/cache/compiler", ".next/BUILD_ID"):
        path = web / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic build")
    return web, standalone


def test_trim_retains_complete_standalone_and_build_identity(tmp_path):
    web, standalone = standalone_fixture(tmp_path)
    expected = {
        p.relative_to(standalone): p.read_bytes() for p in standalone.rglob("*") if p.is_file()
    }
    manager.trim_build_dependencies(tmp_path)
    assert not (web / "node_modules").exists()
    assert not (web / ".next/cache").exists()
    assert (web / ".next/BUILD_ID").is_file()
    assert {
        p.relative_to(standalone): p.read_bytes() for p in standalone.rglob("*") if p.is_file()
    } == expected


@pytest.mark.parametrize("failure", ["missing", "external-link"])
def test_trim_refuses_incomplete_or_external_runtime_before_removing_anything(tmp_path, failure):
    web, standalone = standalone_fixture(tmp_path)
    if failure == "missing":
        (standalone / "server.js").unlink()
    else:
        (standalone / "build-link").symlink_to(web / "node_modules", target_is_directory=True)
    with pytest.raises(RuntimeError, match="standalone"):
        manager.trim_build_dependencies(tmp_path)
    assert (web / "node_modules/build-only/data").is_file()
    assert (web / ".next/cache/compiler").is_file()


def test_deployment_request_is_removed_after_lock_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "DEPLOYMENT_LOCK_TIMEOUT", 0)
    with (tmp_path / ".deployment.lock").open("a") as held:
        manager.fcntl.flock(held, manager.fcntl.LOCK_EX | manager.fcntl.LOCK_NB)
        with pytest.raises(SystemExit), manager.deployment_lock(tmp_path):
            pytest.fail("must not enter while locked")
    assert not list(tmp_path.glob(".deployment-request-*.json"))


def test_web_npm_install_disables_scripts_and_logs_empty_allowlist(tmp_path, caplog):
    calls: list[tuple[tuple[object, ...], Path | None]] = []

    def fake_run(*args, cwd=None):
        calls.append((args, cwd))

    with caplog.at_level("INFO"):
        manager.install_web_dependencies(fake_run, tmp_path)

    assert calls == [(("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"), tmp_path)]
    assert "npm ci --ignore-scripts" in caplog.text
    assert "npm rebuild allowlist is empty" in caplog.text


def test_allowlisted_packages_rebuild_explicitly_and_log_visibly(tmp_path, caplog):
    calls: list[tuple[tuple[object, ...], Path | None]] = []

    def fake_run(*args, cwd=None):
        calls.append((args, cwd))

    with caplog.at_level("INFO"):
        manager.rebuild_allowlisted_packages(
            fake_run, tmp_path, ("fsevents", "unrs-resolver"), label="apps/web"
        )

    assert calls == [
        (("npm", "rebuild", "--foreground-scripts", "fsevents", "unrs-resolver"), tmp_path)
    ]
    assert "rebuilding allowlisted npm packages: fsevents, unrs-resolver" in caplog.text


def test_deployment_build_uses_ignore_scripts_and_skips_unlisted_rebuilds(
    tmp_path, monkeypatch, caplog
):
    host = SimulatedHost(tmp_path)
    (host.active / "apps/web/.next").mkdir(parents=True)
    (host.active / "apps/web/.next/BUILD_ID").write_text("old-build")
    calls: list[tuple[tuple[object, ...], Path | None]] = []

    def fake_run(*args, cwd=None, capture=False, **_kwargs):
        calls.append((args, cwd))
        if args == ("git", "status", "--porcelain"):
            return SimpleNamespace(stdout="")
        if args[:3] == ("git", "remote", "get-url"):
            return SimpleNamespace(stdout="https://example.invalid/repo.git\n")
        if args[:2] == (str(host.candidate / ".venv/bin/python"), "-I"):
            return SimpleNamespace(
                stdout='{"version":"3.53.1","source_id":"2026-04-09 00:00:00 synthetic-3531"}\n'
            )
        if args == ("npm", "run", "build"):
            (host.candidate / "apps/web/.next").mkdir(parents=True, exist_ok=True)
            (host.candidate / "apps/web/.next/BUILD_ID").write_text("new-build")
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(host, "run", fake_run)
    monkeypatch.setattr(
        manager, "pin_node_runtime", lambda release, *_args, **_kwargs: release / ".node/node"
    )
    monkeypatch.setattr(manager, "trim_build_dependencies", lambda _release: None)

    with caplog.at_level("INFO"):
        manager.Deployment.build(host)

    npm_calls = [args for args, _ in calls if args[0] == "npm"]
    assert npm_calls == [
        ("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"),
        ("npm", "run", "build"),
    ]
    assert "npm ci --ignore-scripts" in caplog.text
    assert "npm rebuild allowlist is empty" in caplog.text
    assert host.sqlite_runtime["version"] == "3.53.1"
    assert host.sqlite_runtime["allowed"] is True


@pytest.mark.parametrize(
    ("case", "probe_stdout", "backports", "expected_allowed", "expected_match"),
    [
        (
            "pass",
            '{"version":"3.51.3","source_id":"2026-03-13 10:38:09 synthetic-3513"}',
            {},
            True,
            None,
        ),
        (
            "fail-affected",
            '{"version":"3.50.4","source_id":"2025-07-30 19:33:53 synthetic-3504"}',
            {},
            False,
            "3.50.4",
        ),
        (
            "backport-3446-default",
            '{"version":"3.44.6","source_id":"2026-03-05 01:38:19 863c171b76cd36e0c71662d4a50d84da531cc7fbead893d02459577febdf6396"}',
            None,
            True,
            None,
        ),
        (
            "backport-3507-default",
            '{"version":"3.50.7","source_id":"2026-03-05 01:44:06 c7facf7ac58d2cdac619a2da838c5fd5c5270f52b3458c7881b5a4fca1ca4791"}',
            None,
            True,
            None,
        ),
        (
            "unknown-backport-3507",
            '{"version":"3.50.7","source_id":"2026-03-05 01:44:06 unknown-backport-id"}',
            None,
            False,
            "3.50.7",
        ),
        (
            "unparsable-version",
            '{"version":"not-a-version","source_id":"2026-03-05 01:44:06 c7facf7ac58d2cdac619a2da838c5fd5c5270f52b3458c7881b5a4fca1ca4791"}',
            None,
            False,
            "unparsable",
        ),
        (
            "unparsable-json",
            "corrupt-output",
            None,
            False,
            "invalid JSON",
        ),
    ],
)
def test_deployment_sqlite_gate_covers_pass_fail_backport_and_unparsable(
    tmp_path: Path,
    monkeypatch,
    case: str,
    probe_stdout: str,
    backports: dict[str, str] | None,
    expected_allowed: bool,
    expected_match: str | None,
) -> None:
    from trading_max.infrastructure import sqlite_version

    if backports is not None:
        monkeypatch.setattr(sqlite_version, "FIXED_BACKPORT_SOURCE_IDS", backports)
    host = SimulatedHost(tmp_path)

    def build_with_sqlite_gate() -> None:
        host.run = lambda *_a, **_kw: SimpleNamespace(stdout=probe_stdout)
        manager.Deployment.validate_sqlite_runtime(host)
        (host.candidate / "build").write_text("new installed runtime")
        host.check("build")

    host.build = build_with_sqlite_gate
    if expected_allowed:
        host.execute()
        record = json.loads(host.record.read_text())
        assert record["phase"] == "healthy"
        assert record["sqlite"]["allowed"] is True
        assert host.app.resolve() == host.candidate
    else:
        with pytest.raises(RuntimeError, match=expected_match):
            host.execute()
        assert host.running is True
        assert (host.app / "build").read_text() == "old installed runtime"
        assert "stop" not in host.events
        assert "activate" not in host.events
        record = json.loads(host.record.read_text())
        assert record["phase"] == "failed-before-cutover"


def test_release_manager_main_logs_single_line_on_sqlite_gate_failure(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    service = tmp_path / "service"
    app = service / "app"
    app.mkdir(parents=True)
    state = tmp_path / "state"
    state.mkdir()

    def failing_build(self):
        self.run = lambda *_a, **_kw: SimpleNamespace(
            stdout='{"version":"3.50.4","source_id":"2025-07-30 19:33:53 synthetic-3504"}\n'
        )
        manager.Deployment.validate_sqlite_runtime(self)

    monkeypatch.setattr(manager.Deployment, "build", failing_build)
    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(service))
    monkeypatch.setenv("TRADING_MAX_APP_ROOT", str(app))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(state))
    monkeypatch.setattr(sys, "argv", ["release-manager.py", "a" * 40])

    with caplog.at_level("ERROR"):
        exit_code = manager.main()
    assert exit_code == 1
    assert any("3.50.4" in rec.message and "\n" not in rec.message for rec in caplog.records)


def test_deployment_validate_sqlite_runtime_executes_real_interpreter_probe(tmp_path: Path) -> None:
    from trading_max.infrastructure import sqlite_version

    host = SimulatedHost(tmp_path)
    venv_bin = host.candidate / ".venv/bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").symlink_to(sys.executable)

    actual = sqlite_version.get_sqlite_runtime_info()
    if actual.allowed:
        manager.Deployment.validate_sqlite_runtime(host)
        assert host.sqlite_runtime == actual.to_dict()
    else:
        with pytest.raises(RuntimeError) as exc_info:
            manager.Deployment.validate_sqlite_runtime(host)
        assert type(exc_info.value).__name__ == "SqliteGateError"
        message = str(exc_info.value)
        assert actual.version in message
        assert actual.source_id in message
        assert "sqlite_source_id" not in message
        assert "\n" not in message


def _assistant_preferences_bytes(database: Path) -> bytes:
    """Capture a canonical byte-level representation of the assistant_preferences table."""
    with sqlite3.connect(database) as connection:
        ddl = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'assistant_preferences'"
        ).fetchone()[0]
        table_info = connection.execute("PRAGMA table_info(assistant_preferences)").fetchall()
        columns = [col[1] for col in table_info]
        exprs = ", ".join(
            f'typeof("{col}"), CASE WHEN "{col}" IS NULL THEN NULL ELSE CAST("{col}" AS BLOB) END'
            for col in columns
        )
        rows = connection.execute(
            f"SELECT rowid, {exprs} FROM assistant_preferences ORDER BY rowid"  # noqa: S608
        ).fetchall()
    canonical_rows = [
        {
            "rowid": row[0],
            "cells": [
                {
                    "type": row[1 + idx * 2],
                    "bytes": None if row[2 + idx * 2] is None else bytes(row[2 + idx * 2]).hex(),
                }
                for idx in range(len(columns))
            ],
        }
        for row in rows
    ]
    return json.dumps(
        {
            "ddl": ddl,
            "tableInfo": [list(col) for col in table_info],
            "rows": canonical_rows,
        },
        sort_keys=True,
    ).encode("utf-8")


def test_deploy_and_rollback_leave_assistant_settings_table_byte_identical(tmp_path: Path) -> None:
    migrations = SCRIPT.parents[2] / "hub/backend/migrations"

    class RealDbSimulatedHost(SimulatedHost):
        def __init__(self, directory: Path, failure: str | None = None) -> None:
            super().__init__(directory, failure=failure)
            db_path = self.state / "trading_max.db"
            db_path.unlink()
            SqliteDatabase(db_path, migrations).close()

        def capture_models(self) -> None:
            assert not self.running
            manager.Deployment.capture_models(self)
            self.check("capture-models")

        def migrate(self) -> None:
            SqliteDatabase(self.state / "trading_max.db", migrations).close()
            self.check("migrate")

    failed_host = RealDbSimulatedHost(tmp_path / "failed_deploy", failure="smoke")
    db_failed = failed_host.state / "trading_max.db"
    with sqlite3.connect(db_failed) as connection:
        connection.execute(
            """UPDATE assistant_preferences
               SET enabled = 1,
                   route = 'openai-codex/gpt-5.6-luna',
                   complex_route = 'openai-codex/gpt-5.6-sol',
                   reasoning = 'minimal',
                   background_briefs_enabled = 1,
                   share_valuation_assumptions = 1,
                   accepted_consent_revision = 2,
                   accepted_at = '2026-11-01T00:00:00Z',
                   accepted_destination = 'https://chatgpt.com/backend-api',
                   revision = 2"""
        )
    before_failed = _assistant_preferences_bytes(db_failed)
    with pytest.raises(RuntimeError, match="simulated smoke"):
        failed_host.execute()
    assert json.loads(failed_host.record.read_text())["phase"] == "rolled-back"
    snapshot_payload = json.loads((failed_host.private / "previous-models.json").read_text())
    assert "assistantPreferences" not in snapshot_payload
    assert _assistant_preferences_bytes(db_failed) == before_failed

    post_deploy_cases = (
        (
            "revoked_codex_to_ollama",
            (
                1,
                "openai-codex/gpt-5.6-luna",
                "openai-codex/gpt-5.6-sol",
                "minimal",
                1,
                1,
                2,
                "2026-11-01T00:00:00Z",
                "https://chatgpt.com/backend-api",
                2,
            ),
            (
                1,
                "ollama/chosen-local",
                "ollama/chosen-local",
                "low",
                1,
                0,
                2,
                "2026-12-03T00:00:00Z",
                "http://127.0.0.1:11434/v1",
                4,
            ),
        ),
        (
            "ollama_complex_override",
            (
                1,
                "ollama/base-local",
                None,
                "minimal",
                1,
                1,
                2,
                "2026-11-01T00:00:00Z",
                "http://127.0.0.1:11434/v1",
                2,
            ),
            (
                1,
                "ollama/base-local",
                "ollama/chosen-local",
                "minimal",
                1,
                1,
                2,
                "2026-11-01T00:00:00Z",
                "http://127.0.0.1:11434/v1",
                3,
            ),
        ),
        (
            "explicit_6x_selection",
            (
                1,
                "openai-codex/gpt-5.6-luna",
                "openai-codex/gpt-5.6-sol",
                "minimal",
                1,
                1,
                2,
                "2026-11-01T00:00:00Z",
                "https://chatgpt.com/backend-api",
                2,
            ),
            (
                0,
                "openai-codex/gpt-6-luna",
                "openai-codex/gpt-6.2-astra",
                "low",
                0,
                0,
                None,
                None,
                None,
                4,
            ),
        ),
    )

    update_sql = """UPDATE assistant_preferences
                    SET enabled = ?,
                        route = ?,
                        complex_route = ?,
                        reasoning = ?,
                        background_briefs_enabled = ?,
                        share_valuation_assumptions = ?,
                        accepted_consent_revision = ?,
                        accepted_at = ?,
                        accepted_destination = ?,
                        revision = ?"""
    for case_name, initial_values, updated_values in post_deploy_cases:
        host = RealDbSimulatedHost(tmp_path / case_name)
        db = host.state / "trading_max.db"
        with sqlite3.connect(db) as connection:
            connection.execute(update_sql, initial_values)
        before_deploy = _assistant_preferences_bytes(db)
        host.execute()
        assert json.loads(host.record.read_text())["phase"] == "healthy"
        assert _assistant_preferences_bytes(db) == before_deploy
        assert "assistantPreferences" not in json.loads(
            (host.private / "previous-models.json").read_text()
        )
        with sqlite3.connect(db) as connection:
            connection.execute(update_sql, updated_values)
        before_rollback = _assistant_preferences_bytes(db)
        host.rollback()
        assert json.loads(host.record.read_text())["phase"] == "rolled-back"
        assert _assistant_preferences_bytes(db) == before_rollback


@pytest.mark.parametrize("log_name", manager.KNOWN_LAUNCHD_LOGS)
def test_rotate_launchd_logs_shifts_and_retains_n_generations_for_every_known_name(
    tmp_path: Path, log_name: str
) -> None:
    assert manager.DEFAULT_LOG_ROTATE_BYTES == 16 * 1024 * 1024
    assert manager.DEFAULT_LOG_ROTATE_KEEP == 3
    assert manager.MAX_LOG_ROTATE_KEEP == 10

    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    generations = [f"gen-{idx}-".encode() + b"L" * 120 for idx in range(4)]
    for idx, payload in enumerate(generations):
        active = log_dir / log_name
        active.write_bytes(payload)
        active.chmod(0o600)
        original_inode = active.stat().st_ino

        summary = manager.rotate_launchd_logs(log_dir, threshold_bytes=100)
        assert summary["rotated"] == [log_name]
        assert summary["errors"] == []
        assert active.is_file()
        assert not active.is_symlink()
        assert active.read_bytes() == b""
        assert stat.S_IMODE(active.stat().st_mode) == 0o600
        assert active.stat().st_ino != original_inode
        assert (log_dir / f"{log_name}.1").stat().st_ino == original_inode
        assert stat.S_IMODE((log_dir / f"{log_name}.1").stat().st_mode) == 0o600

        if idx == 0:
            assert (log_dir / f"{log_name}.1").read_bytes() == generations[0]
            assert not (log_dir / f"{log_name}.2").exists()
        elif idx == 1:
            assert (log_dir / f"{log_name}.1").read_bytes() == generations[1]
            assert (log_dir / f"{log_name}.2").read_bytes() == generations[0]
            assert not (log_dir / f"{log_name}.3").exists()
        elif idx == 2:
            assert (log_dir / f"{log_name}.1").read_bytes() == generations[2]
            assert (log_dir / f"{log_name}.2").read_bytes() == generations[1]
            assert (log_dir / f"{log_name}.3").read_bytes() == generations[0]
        else:
            assert (log_dir / f"{log_name}.1").read_bytes() == generations[3]
            assert (log_dir / f"{log_name}.2").read_bytes() == generations[2]
            assert (log_dir / f"{log_name}.3").read_bytes() == generations[1]
            assert not (log_dir / f"{log_name}.4").exists()


def test_rotate_launchd_logs_leaves_below_and_equal_threshold_untouched(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    exact = log_dir / "api.log"
    exact_payload = b"E" * 100
    exact.write_bytes(exact_payload)
    exact_inode = exact.stat().st_ino

    below = log_dir / "api.error.log"
    below_payload = b"B" * 99
    below.write_bytes(below_payload)

    existing_1 = log_dir / "api.log.1"
    existing_1.write_bytes(b"old-1\n")
    existing_2 = log_dir / "api.log.2"
    existing_2.write_bytes(b"old-2\n")

    over = log_dir / "worker.log"
    over_payload = b"O" * 101
    over.write_bytes(over_payload)
    over_inode = over.stat().st_ino

    summary = manager.rotate_launchd_logs(log_dir, threshold_bytes=100)
    assert summary["rotated"] == ["worker.log"]
    assert exact.read_bytes() == exact_payload
    assert exact.stat().st_ino == exact_inode
    assert below.read_bytes() == below_payload
    assert existing_1.read_bytes() == b"old-1\n"
    assert existing_2.read_bytes() == b"old-2\n"
    assert not (log_dir / "api.log.3").exists()
    assert not (log_dir / "api.error.log.1").exists()
    assert over.read_bytes() == b""
    assert over.stat().st_ino != over_inode
    assert (log_dir / "worker.log.1").read_bytes() == over_payload
    assert (log_dir / "worker.log.1").stat().st_ino == over_inode


def test_rotate_launchd_logs_skips_fifo_symlink_non_regular_without_opening_or_blocking(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    import builtins
    import time

    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    fifo = log_dir / "api.log"
    os.mkfifo(fifo)

    external = tmp_path / "external.log"
    external_bytes = b"external-do-not-touch\n" * 40
    external.write_bytes(external_bytes)
    external.chmod(0o644)
    symlink_log = log_dir / "api.error.log"
    symlink_log.symlink_to(external)

    dir_log = log_dir / "web.log"
    dir_log.mkdir()

    worker_err = log_dir / "worker.error.log"
    worker_bytes = b"worker-error-line\n" * 20
    worker_err.write_bytes(worker_bytes)
    worker_err.chmod(0o600)
    worker_err_inode = worker_err.stat().st_ino

    opened_dir_calls: list[tuple[str, int]] = []
    opened_file_calls: list[tuple[str, int, int | None]] = []
    builtin_opened: list[str] = []
    real_os_open = os.open
    real_builtin_open = builtins.open

    def spy_os_open(path, flags, *args, **kwargs):
        dir_fd_arg = kwargs.get("dir_fd")
        if dir_fd_arg is not None:
            opened_file_calls.append((str(path), flags, dir_fd_arg))
        elif str(log_dir) in str(path):
            opened_dir_calls.append((str(path), flags))
        return real_os_open(path, flags, *args, **kwargs)

    def spy_builtin_open(file, *args, **kwargs):
        if str(log_dir) in str(file):
            builtin_opened.append(str(file))
        return real_builtin_open(file, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy_os_open)
    monkeypatch.setattr(builtins, "open", spy_builtin_open)

    started = time.monotonic()
    with caplog.at_level("WARNING"):
        summary = manager.rotate_launchd_logs(log_dir, threshold_bytes=100, keep=3)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert builtin_opened == []
    assert len(opened_dir_calls) == 1
    assert opened_dir_calls[0][0] == str(log_dir)
    assert (opened_dir_calls[0][1] & (os.O_DIRECTORY | os.O_NOFOLLOW)) == (
        os.O_DIRECTORY | os.O_NOFOLLOW
    )
    assert len(opened_file_calls) == 1
    assert opened_file_calls[0][0].startswith(".tm-logrotate-")
    assert (opened_file_calls[0][1] & (os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW)) == (
        os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    )
    assert opened_file_calls[0][2] is not None
    assert summary["rotated"] == ["worker.error.log"]
    assert "api.log: fifo" in summary["skipped"]
    assert "api.error.log: symlink" in summary["skipped"]
    assert "web.log: directory" in summary["skipped"]
    assert "fifo" in caplog.text
    assert "symlink" in caplog.text
    assert "directory" in caplog.text
    assert fifo.is_fifo()
    assert symlink_log.is_symlink()
    assert external.read_bytes() == external_bytes
    assert stat.S_IMODE(external.stat().st_mode) == 0o644
    assert dir_log.is_dir()
    assert worker_err.read_bytes() == b""
    assert stat.S_IMODE(worker_err.stat().st_mode) == 0o600
    assert worker_err.stat().st_ino != worker_err_inode
    assert (log_dir / "worker.error.log.1").read_bytes() == worker_bytes
    assert (log_dir / "worker.error.log.1").stat().st_ino == worker_err_inode

    opened_dir_calls.clear()
    opened_file_calls.clear()
    summary_second = manager.rotate_launchd_logs(log_dir, threshold_bytes=100, keep=3)
    assert summary_second["rotated"] == []
    assert len(opened_dir_calls) == 1
    assert opened_file_calls == []

    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    outside_log = outside_dir / "api.log"
    outside_log.write_bytes(b"outside\n" * 50)
    symlinked_dir = tmp_path / "symlinked-logs"
    symlinked_dir.symlink_to(outside_dir)

    caplog.clear()
    with caplog.at_level("WARNING"):
        dir_summary = manager.rotate_launchd_logs(symlinked_dir, threshold_bytes=100)
    assert dir_summary["rotated"] == []
    assert dir_summary["skipped"] == ["log_dir: symlink"]
    assert "skipping symlinked log directory" in caplog.text
    assert outside_log.read_bytes() == b"outside\n" * 50


def test_rotate_launchd_logs_skips_foreign_owner_and_preserves_unknown_files(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    import hashlib

    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    foreign_log = log_dir / "api.error.log"
    foreign_bytes = b"foreign-owner-log\n" * 30
    foreign_log.write_bytes(foreign_bytes)

    unknown_files = {
        "trading-max-api.jsonl": b'{"message":"jsonl"}\n' * 30,
        "trading-max-worker.jsonl": b'{"message":"worker"}\n' * 30,
        "custom.log": b"custom-service-log\n" * 30,
        "api.error.log.4": b"manual-extra-archive\n" * 30,
        "worker.log.4": b"beyond-keep-window\n" * 30,
        "worker.log.20261203.gz": b"legacy-gzip-archive\n" * 30,
        "api.log.1.gz": b"other-gzip\n" * 30,
    }
    expected_hashes: dict[str, str] = {}
    for name, data in unknown_files.items():
        target = log_dir / name
        target.write_bytes(data)
        expected_hashes[name] = hashlib.sha256(data).hexdigest()

    real_stat = os.stat
    foreign_uid = os.geteuid() + 1

    def fake_stat(path, *args, **kwargs):
        st = real_stat(path, *args, **kwargs)
        if kwargs.get("dir_fd") is not None and path == foreign_log.name:
            values = list(st)
            values[4] = foreign_uid
            return os.stat_result(values)
        return st

    monkeypatch.setattr(os, "stat", fake_stat)

    with caplog.at_level("WARNING"):
        for round_idx in range(4):
            (log_dir / "worker.log").write_bytes(f"worker-round-{round_idx}-".encode() + b"W" * 120)
            summary = manager.rotate_launchd_logs(log_dir, threshold_bytes=100, keep=3)
            assert summary["rotated"] == ["worker.log"]
            assert "api.error.log: owner mismatch" in summary["skipped"]

    assert "owner mismatch" in caplog.text
    assert foreign_log.read_bytes() == foreign_bytes
    assert not (log_dir / "api.error.log.1").exists()
    assert (log_dir / "worker.log.1").read_bytes().startswith(b"worker-round-3-")
    assert (log_dir / "worker.log.2").read_bytes().startswith(b"worker-round-2-")
    assert (log_dir / "worker.log.3").read_bytes().startswith(b"worker-round-1-")

    for name, digest in expected_hashes.items():
        assert hashlib.sha256((log_dir / name).read_bytes()).hexdigest() == digest

    monkeypatch.undo()
    caplog.clear()
    with caplog.at_level("WARNING"):
        dir_owner_summary = manager.rotate_launchd_logs(
            log_dir, threshold_bytes=100, uid=os.geteuid() + 1
        )
    assert dir_owner_summary["rotated"] == []
    assert dir_owner_summary["skipped"] == ["log_dir: owner mismatch"]
    assert "owner mismatch" in caplog.text


def test_rotate_launchd_logs_keeps_open_writer_stream_lossless_and_fresh_launchd_file(
    tmp_path: Path,
) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    web_error_log = log_dir / "web.error.log"

    writer_fd = os.open(web_error_log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.fchmod(writer_fd, 0o600)
        before_bytes = b"web-error-before-rotate\n" * 20
        os.write(writer_fd, before_bytes)
        original_inode = web_error_log.stat().st_ino

        summary = manager.rotate_launchd_logs(log_dir, threshold_bytes=100, keep=3)
        assert summary["rotated"] == ["web.error.log"]
        assert web_error_log.exists()
        assert web_error_log.read_bytes() == b""
        assert stat.S_IMODE(web_error_log.stat().st_mode) == 0o600
        recreated_inode = web_error_log.stat().st_ino
        assert recreated_inode != original_inode

        rotated = log_dir / "web.error.log.1"
        assert rotated.stat().st_ino == original_inode
        assert stat.S_IMODE(rotated.stat().st_mode) == 0o600

        during_bytes = b"web-error-still-open-after-rename\n" * 5
        os.write(writer_fd, during_bytes)
    finally:
        os.close(writer_fd)

    launchd_fd = os.open(web_error_log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        fresh_bytes = b"fresh-launchd-start\n"
        os.write(launchd_fd, fresh_bytes)
    finally:
        os.close(launchd_fd)

    assert rotated.read_bytes() == before_bytes + during_bytes
    assert b"\x00" not in rotated.read_bytes()
    assert web_error_log.read_bytes() == fresh_bytes
    assert web_error_log.stat().st_ino == recreated_inode
    assert stat.S_IMODE(web_error_log.stat().st_mode) == 0o600


def test_rotate_launchd_logs_errors_never_fail_deploy_or_block_other_logs(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    import errno

    host = SimulatedHost(tmp_path / "host")
    log_dir = host.log_dir
    log_dir.mkdir()
    api_log = log_dir / "api.log"
    api_bytes = b"api-line\n" * 30
    api_log.write_bytes(api_bytes)

    api_err = log_dir / "api.error.log"
    api_err_bytes = b"api-err-line\n" * 30
    api_err.write_bytes(api_err_bytes)
    api_err.chmod(0o600)
    (log_dir / "api.error.log.1").write_bytes(b"err-gen-1\n")
    (log_dir / "api.error.log.2").write_bytes(b"err-gen-2\n")
    api_err_3 = log_dir / "api.error.log.3"
    api_err_3.write_bytes(b"oldest-archive\n")

    worker_log = log_dir / "worker.log"
    worker_bytes = b"worker-line\n" * 30
    worker_log.write_bytes(worker_bytes)

    real_swap = manager._atomic_swap_in_dir
    real_unlink = os.unlink

    def fail_api_swap(dir_fd: int, first_name: str, second_name: str) -> None:
        if first_name == api_log.name:
            raise PermissionError(errno.EACCES, "synthetic swap denied")
        real_swap(dir_fd, first_name, second_name)

    def fail_api_err_unlink(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None and path == api_err_3.name:
            raise OSError(errno.EIO, "synthetic unlink I/O error")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(manager, "_atomic_swap_in_dir", fail_api_swap)
    monkeypatch.setattr(os, "unlink", fail_api_err_unlink)
    monkeypatch.setenv("TRADING_MAX_LOG_ROTATE_BYTES", "100")

    with caplog.at_level("WARNING"):
        host.execute()

    assert host.running is True
    assert json.loads(host.record.read_text())["phase"] == "healthy"
    assert api_log.read_bytes() == api_bytes
    assert not (log_dir / "api.log.1").exists()
    assert not list(log_dir.glob(".tm-logrotate-api.log.*"))
    assert api_err.read_bytes() == b""
    assert stat.S_IMODE(api_err.stat().st_mode) == 0o600
    assert api_err_3.read_bytes() == b"oldest-archive\n"
    leftover_err_temps = list(log_dir.glob(".tm-logrotate-api.error.log.*"))
    assert len(leftover_err_temps) == 1
    assert leftover_err_temps[0].read_bytes() == api_err_bytes
    assert worker_log.read_bytes() == b""
    assert (log_dir / "worker.log.1").read_bytes() == worker_bytes
    assert "synthetic swap denied" in caplog.text
    assert "synthetic unlink I/O error" in caplog.text

    monkeypatch.setattr(os, "unlink", real_unlink)
    host.rotate_logs()
    assert not list(log_dir.glob(".tm-logrotate-*"))
    assert (log_dir / "api.error.log.1").read_bytes() == api_err_bytes
    assert (log_dir / "api.error.log.2").read_bytes() == b"err-gen-1\n"
    assert (log_dir / "api.error.log.3").read_bytes() == b"err-gen-2\n"

    monkeypatch.undo()
    caplog.clear()
    host_unexpected = SimulatedHost(tmp_path / "host-unexpected")
    host_unexpected.log_dir.mkdir()
    (host_unexpected.log_dir / "web.log").write_bytes(b"web-below-16mib\n" * 10)
    monkeypatch.setenv("TRADING_MAX_LOG_ROTATE_BYTES", "not-an-int")
    monkeypatch.setenv("TRADING_MAX_LOG_ROTATE_KEEP", "0")
    monkeypatch.setattr(
        manager,
        "rotate_launchd_logs",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("unexpected rotation bug")),
    )
    with caplog.at_level("WARNING"):
        host_unexpected.execute()
    assert host_unexpected.running is True
    assert json.loads(host_unexpected.record.read_text())["phase"] == "healthy"
    assert "unexpected rotation bug" in caplog.text


def test_deploy_rotates_between_stop_and_start_and_rollback_never_rotates_logs(
    tmp_path: Path, monkeypatch
) -> None:
    host = SimulatedHost(tmp_path / "host")
    log_dir = host.log_dir
    log_dir.mkdir()
    api_err = log_dir / "api.error.log"
    api_payload = b"oversized-api-error-line\n" * 200
    api_err.write_bytes(api_payload)
    api_err.chmod(0o600)

    monkeypatch.setenv("TRADING_MAX_LOG_ROTATE_BYTES", "100")

    host.execute()

    assert (
        host.events.index("prepare-log-rotation")
        < host.events.index("stop")
        < host.events.index("rotate-logs")
        < host.events.index("start")
    )
    assert api_err.read_bytes() == b""
    assert stat.S_IMODE(api_err.stat().st_mode) == 0o600
    assert (log_dir / "api.error.log.1").read_bytes() == api_payload

    worker_err = log_dir / "worker.error.log"
    worker_payload = b"oversized-worker-error-line\n" * 200
    worker_err.write_bytes(worker_payload)
    api_err.write_bytes(b"new-api-error\n" * 50)
    host.events.clear()
    host.rollback()

    assert "rotate-logs" not in host.events
    assert worker_err.read_bytes() == worker_payload
    assert not (log_dir / "worker.error.log.1").exists()
    assert api_err.read_bytes() == b"new-api-error\n" * 50
    assert (log_dir / "api.error.log.1").read_bytes() == api_payload

    fail_host = SimulatedHost(tmp_path / "fail-host", failure="smoke")
    fail_logs = fail_host.log_dir
    fail_logs.mkdir()
    fail_api = fail_logs / "api.log"
    fail_api_bytes = b"fail-api\n" * 50
    fail_api.write_bytes(fail_api_bytes)
    fail_worker = fail_logs / "worker.log"
    fail_worker_bytes = b"started-before-smoke-failed\n" * 50

    original_start = fail_host.start

    def start_writing_worker_log(*, restore=False):
        original_start(restore=restore)
        if not restore:
            fail_worker.write_bytes(fail_worker_bytes)

    fail_host.start = start_writing_worker_log
    with pytest.raises(RuntimeError, match="simulated smoke"):
        fail_host.execute()

    assert fail_host.events.count("rotate-logs") == 1
    assert (
        fail_host.events.index("prepare-log-rotation")
        < fail_host.events.index("stop")
        < fail_host.events.index("rotate-logs")
        < fail_host.events.index("start")
    )
    rb_stop_idx = len(fail_host.events) - 1 - fail_host.events[::-1].index("stop")
    rb_start_idx = fail_host.events.index("restore-services")
    assert rb_stop_idx < rb_start_idx
    assert all(
        not (rb_stop_idx <= idx <= rb_start_idx)
        for idx, event in enumerate(fail_host.events)
        if event == "rotate-logs"
    )
    assert (fail_logs / "api.log.1").read_bytes() == fail_api_bytes
    assert fail_worker.read_bytes() == fail_worker_bytes
    assert not (fail_logs / "worker.log.1").exists()


def test_deploy_rotates_exact_installed_plist_paths_independent_of_jsonl_log_dir(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    import hashlib

    from trading_max_api.logging_setup import configure_logging, default_log_directory

    host = SimulatedHost(tmp_path / "host")
    plist_dir = tmp_path / "plist-custom-logs"
    plist_dir.mkdir()
    alt_worker_dir = tmp_path / "worker-custom-logs"
    alt_worker_dir.mkdir()

    (host.agents / "com.engram.trading-max-api.plist").write_bytes(
        plistlib.dumps(
            {
                "Label": "com.engram.trading-max-api",
                "StandardOutPath": str(plist_dir / "api.log"),
                "StandardErrorPath": str(plist_dir / "api.error.log"),
            }
        )
    )
    (host.agents / "com.engram.trading-max-worker.plist").write_bytes(
        plistlib.dumps(
            {
                "Label": "com.engram.trading-max-worker",
                "StandardOutPath": str(alt_worker_dir / "worker.log"),
                "StandardErrorPath": "relative/worker.error.log",
            }
        )
    )
    (host.agents / "com.engram.trading-max-web.plist").write_bytes(
        plistlib.dumps(
            {
                "Label": "com.engram.wrong-label",
                "StandardOutPath": str(plist_dir / "web.log"),
                "StandardErrorPath": str(plist_dir / "web.error.log"),
            }
        )
    )
    api_payload = b"plist-api-stdout\n" * 30
    (plist_dir / "api.log").write_bytes(api_payload)
    (plist_dir / "api.log").chmod(0o600)
    worker_payload = b"plist-worker-stdout\n" * 30
    (alt_worker_dir / "worker.log").write_bytes(worker_payload)
    web_payload = b"wrong-label-web\n" * 30
    (plist_dir / "web.log").write_bytes(web_payload)

    jsonl_dir = tmp_path / "jsonl-override"
    jsonl_dir.mkdir()
    decoy_api = jsonl_dir / "api.log"
    decoy_bytes = b"decoy-jsonl-dir-api-log\n" * 40
    decoy_api.write_bytes(decoy_bytes)
    decoy_inode = decoy_api.stat().st_ino
    decoy_digest = hashlib.sha256(decoy_bytes).hexdigest()

    monkeypatch.setenv("TRADING_MAX_LOG_DIR", str(jsonl_dir))
    monkeypatch.setenv("TRADING_MAX_LOG_ROTATE_BYTES", "100")

    assert default_log_directory() == jsonl_dir
    logger = configure_logging(level="INFO")
    logger.info("jsonl-still-uses-override")
    for handler in logger.manager.root.handlers:
        handler.flush()
    assert (jsonl_dir / "trading-max-api.jsonl").is_file()

    real_plist_loads = plistlib.loads
    plist_loads_during_stop: list[bool] = []

    def guarded_plist_loads(data: bytes):
        if "stop" in host.events and "start" not in host.events:
            plist_loads_during_stop.append(True)
            raise AssertionError("plistlib.loads must not run in stop->start window")
        return real_plist_loads(data)

    monkeypatch.setattr(plistlib, "loads", guarded_plist_loads)

    with caplog.at_level("WARNING"):
        host.execute()

    assert plist_loads_during_stop == []
    assert (plist_dir / "api.log.1").read_bytes() == api_payload
    assert (plist_dir / "api.log").read_bytes() == b""
    assert stat.S_IMODE((plist_dir / "api.log").stat().st_mode) == 0o600
    assert (alt_worker_dir / "worker.log.1").read_bytes() == worker_payload
    assert (alt_worker_dir / "worker.log").read_bytes() == b""
    assert (plist_dir / "web.log").read_bytes() == web_payload
    assert not (plist_dir / "web.log.1").exists()

    assert decoy_api.stat().st_ino == decoy_inode
    assert hashlib.sha256(decoy_api.read_bytes()).hexdigest() == decoy_digest
    assert not (jsonl_dir / "api.log.1").exists()
    assert "label mismatch" in caplog.text
    assert "must be absolute file" in caplog.text

    caplog.clear()
    sym_logs = tmp_path / "sym-parent"
    sym_logs.symlink_to(plist_dir)
    agents_extra = tmp_path / "extra-agents"
    agents_extra.mkdir()
    (agents_extra / "com.engram.trading-max-api.plist").write_bytes(
        plistlib.dumps(
            {
                "Label": "com.engram.trading-max-api",
                "StandardOutPath": str(host.state / "secrets" / "api.log"),
                "StandardErrorPath": str(plist_dir / "trading-max-api.jsonl"),
            }
        )
    )
    (agents_extra / "com.engram.trading-max-web.plist").write_bytes(
        plistlib.dumps(
            {
                "Label": "com.engram.trading-max-web",
                "StandardOutPath": str(sym_logs / "web.log"),
                "StandardErrorPath": str(plist_dir / "web.error.log"),
            }
        )
    )
    (agents_extra / "com.engram.trading-max-worker.plist").write_bytes(
        plistlib.dumps(
            {
                "Label": "com.engram.trading-max-worker",
                "StandardOutPath": str(plist_dir / "../escaped/worker.log"),
                "StandardErrorPath": "__TRADING_MAX_HOME__/Library/Logs/Trading Max/worker.error.log",
            }
        )
    )
    with caplog.at_level("WARNING"):
        resolved_extra = manager.resolve_installed_plist_log_paths(
            agents_extra,
            services=("api", "web", "worker"),
            uid=os.getuid(),
            state_dir=host.state,
        )
    assert resolved_extra == (plist_dir / "web.error.log",)
    assert "enters secrets directory" in caplog.text
    assert "unsupported log filename" in caplog.text
    assert "symlinked log directory" in caplog.text
    assert "relative traversal segment" in caplog.text
    assert "unexpanded path" in caplog.text


def test_rotate_launchd_logs_checks_all_numbered_slots_before_touching_any_generation(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    outside = tmp_path / "outside-target.log"
    outside_bytes = b"outside-preserve\n" * 10
    outside.write_bytes(outside_bytes)

    api_log = log_dir / "api.log"
    api_bytes = b"active-api\n" * 30
    api_log.write_bytes(api_bytes)
    (log_dir / "api.log.1").write_bytes(b"slot-1\n")
    (log_dir / "api.log.2").write_bytes(b"slot-2\n")
    (log_dir / "api.log.3").symlink_to(outside)

    web_log = log_dir / "web.log"
    web_bytes = b"active-web\n" * 30
    web_log.write_bytes(web_bytes)
    (log_dir / "web.log.1").write_bytes(b"web-slot-1\n")
    os.mkfifo(log_dir / "web.log.2")
    (log_dir / "web.log.3").write_bytes(b"web-slot-3\n")

    worker_log = log_dir / "worker.log"
    worker_bytes = b"active-worker\n" * 30
    worker_log.write_bytes(worker_bytes)
    worker_slot_2 = log_dir / "worker.log.2"
    worker_slot_2.write_bytes(b"foreign-slot-2\n")
    (log_dir / "worker.log.3").write_bytes(b"worker-slot-3\n")

    err_log = log_dir / "api.error.log"
    err_bytes = b"active-api-error\n" * 30
    err_log.write_bytes(err_bytes)
    (log_dir / "api.error.log.1").symlink_to(tmp_path / "nonexistent-target")
    (log_dir / "api.error.log.2").write_bytes(b"err-slot-2\n")

    worker_error_log = log_dir / "worker.error.log"
    worker_error_bytes = b"healthy-worker-error\n" * 30
    worker_error_log.write_bytes(worker_error_bytes)
    worker_error_log.chmod(0o640)

    real_stat = os.stat
    foreign_uid = os.geteuid() + 1

    def fake_stat(path, *args, **kwargs):
        st = real_stat(path, *args, **kwargs)
        if kwargs.get("dir_fd") is not None and path == worker_slot_2.name:
            attrs = list(st)
            attrs[4] = foreign_uid
            return os.stat_result(attrs)
        return st

    monkeypatch.setattr(os, "stat", fake_stat)

    prev_umask = os.umask(0o022)
    try:
        with caplog.at_level("WARNING"):
            summary = manager.rotate_launchd_logs(log_dir, threshold_bytes=100, keep=3)
    finally:
        os.umask(prev_umask)

    assert summary["rotated"] == ["worker.error.log"]
    assert "api.log: slot .3 symlink" in summary["skipped"]
    assert "api.error.log: slot .1 symlink" in summary["skipped"]
    assert "web.log: slot .2 fifo" in summary["skipped"]
    assert "worker.log: slot .2 owner mismatch" in summary["skipped"]
    assert api_log.read_bytes() == api_bytes
    assert (log_dir / "api.log.1").read_bytes() == b"slot-1\n"
    assert (log_dir / "api.log.2").read_bytes() == b"slot-2\n"
    assert (log_dir / "api.log.3").is_symlink()
    assert outside.read_bytes() == outside_bytes

    assert err_log.read_bytes() == err_bytes
    assert (log_dir / "api.error.log.1").is_symlink()
    assert (log_dir / "api.error.log.2").read_bytes() == b"err-slot-2\n"

    assert web_log.read_bytes() == web_bytes
    assert (log_dir / "web.log.1").read_bytes() == b"web-slot-1\n"
    assert stat.S_ISFIFO((log_dir / "web.log.2").lstat().st_mode)
    assert (log_dir / "web.log.3").read_bytes() == b"web-slot-3\n"

    assert worker_log.read_bytes() == worker_bytes
    assert worker_slot_2.read_bytes() == b"foreign-slot-2\n"
    assert (log_dir / "worker.log.3").read_bytes() == b"worker-slot-3\n"

    assert worker_error_log.read_bytes() == b""
    assert stat.S_IMODE(worker_error_log.stat().st_mode) == 0o640
    assert (log_dir / "worker.error.log.1").read_bytes() == worker_error_bytes
    assert stat.S_IMODE((log_dir / "worker.error.log.1").stat().st_mode) == 0o640
    assert "non-regular archive slot" in caplog.text
    assert "owner mismatch" in caplog.text


def test_rotate_launchd_logs_recreate_failure_logs_and_continues(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    import errno

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    api_log = log_dir / "api.log"
    api_bytes = b"api-rotate-then-recreate-fail\n" * 20
    api_log.write_bytes(api_bytes)
    api_log.chmod(0o600)
    api_inode = api_log.stat().st_ino

    web_log = log_dir / "web.log"
    web_bytes = b"web-still-rotates\n" * 20
    web_log.write_bytes(web_bytes)
    web_log.chmod(0o600)

    real_open = os.open
    failed_once = False

    def fail_api_recreate(path, flags, *args, **kwargs):
        nonlocal failed_once
        if not failed_once and kwargs.get("dir_fd") is not None and (flags & os.O_EXCL):
            failed_once = True
            raise OSError(errno.ENOSPC, "synthetic no space on recreate")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", fail_api_recreate)

    with caplog.at_level("WARNING"):
        summary = manager.rotate_launchd_logs(log_dir, threshold_bytes=100, keep=3)

    assert summary["rotated"] == ["web.log"]
    assert any("api.log: recreate failed" in item for item in summary["errors"])
    assert api_log.exists()
    assert api_log.stat().st_ino == api_inode
    assert stat.S_IMODE(api_log.stat().st_mode) == 0o600
    assert api_log.read_bytes() == api_bytes
    assert not (log_dir / "api.log.1").exists()
    assert not list(log_dir.glob(".tm-logrotate-*"))
    assert (log_dir / "web.log.1").read_bytes() == web_bytes
    assert web_log.read_bytes() == b""
    assert stat.S_IMODE(web_log.stat().st_mode) == 0o600
    assert "failed to create empty replacement for log" in caplog.text


def test_rotate_launchd_logs_caps_keep_to_documented_maximum_with_constant_stop_ops(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    log_dir = tmp_path / "direct"
    log_dir.mkdir()
    (log_dir / "api.log").write_bytes(b"x" * 200)

    rename_calls: list[tuple[str, str]] = []
    swap_calls: list[tuple[str, str]] = []
    real_rename = os.rename
    real_swap = manager._atomic_swap_in_dir

    def spy_rename(src, dst, *args, **kwargs):
        if kwargs.get("src_dir_fd") is not None:
            rename_calls.append((str(src), str(dst)))
        return real_rename(src, dst, *args, **kwargs)

    def spy_swap(dir_fd: int, first_name: str, second_name: str) -> None:
        swap_calls.append((first_name, second_name))
        real_swap(dir_fd, first_name, second_name)

    monkeypatch.setattr(os, "rename", spy_rename)
    monkeypatch.setattr(manager, "_atomic_swap_in_dir", spy_swap)
    with caplog.at_level("WARNING"):
        summary = manager.rotate_launchd_logs(log_dir, threshold_bytes=10, keep=5000)

    assert summary["rotated"] == ["api.log"]
    assert len(rename_calls) == 1
    assert len(swap_calls) == 1
    assert swap_calls[0][0] == "api.log"
    assert swap_calls[0][1].startswith(".tm-logrotate-api.log.")
    assert f"exceeds maximum {manager.MAX_LOG_ROTATE_KEEP}" in caplog.text
    assert f"using default {manager.DEFAULT_LOG_ROTATE_KEEP}" in caplog.text

    caplog.clear()
    rename_calls.clear()
    swap_calls.clear()
    host = SimulatedHost(tmp_path / "host")
    host.log_dir.mkdir()
    (host.log_dir / "api.log").write_bytes(b"y" * 200)
    monkeypatch.setenv("TRADING_MAX_LOG_ROTATE_BYTES", "10")
    monkeypatch.setenv("TRADING_MAX_LOG_ROTATE_KEEP", "5000")

    stat_during_stop = 0
    listdir_during_stop = 0
    real_stat = os.stat
    real_listdir = os.listdir

    def spy_stat(path, *args, **kwargs):
        nonlocal stat_during_stop
        if (
            "stop" in host.events
            and "start" not in host.events
            and kwargs.get("dir_fd") is not None
        ):
            stat_during_stop += 1
        return real_stat(path, *args, **kwargs)

    def spy_listdir(path="."):
        nonlocal listdir_during_stop
        if "stop" in host.events and "start" not in host.events:
            listdir_during_stop += 1
        return real_listdir(path)

    monkeypatch.setattr(os, "stat", spy_stat)
    monkeypatch.setattr(os, "listdir", spy_listdir)
    with caplog.at_level("WARNING"):
        host.execute()

    assert host.events.index("prepare-log-rotation") < host.events.index("stop")
    assert len(rename_calls) == 1
    assert len(swap_calls) == 1
    assert swap_calls[0][0] == "api.log"
    assert swap_calls[0][1].startswith(".tm-logrotate-api.log.")
    assert listdir_during_stop == 0
    assert stat_during_stop <= len(manager.KNOWN_LAUNCHD_LOGS) * (
        2 + manager.DEFAULT_LOG_ROTATE_KEEP
    )
    assert "TRADING_MAX_LOG_ROTATE_KEEP=5000 exceeds maximum 10; using default 3" in caplog.text
    assert (host.log_dir / "api.log.1").read_bytes() == b"y" * 200
    assert (host.log_dir / "api.log").read_bytes() == b""

    monkeypatch.undo()
    bounded_dir = tmp_path / "keep-five"
    bounded_dir.mkdir()
    for round_idx in range(6):
        (bounded_dir / "api.log").write_bytes(f"gen-{round_idx}-".encode() + b"Z" * 50)
        manager.rotate_launchd_logs(bounded_dir, threshold_bytes=10, keep=5)
    for slot in range(1, 6):
        assert (bounded_dir / f"api.log.{slot}").is_file()
    assert not (bounded_dir / "api.log.6").exists()


def _run_launchd_reopen_scenario(
    tmp_path: Path,
    *,
    inject_mode: str = "normal",
) -> None:
    import time

    if sys.platform != "darwin":
        pytest.skip("real launchd verification requires macOS")
    launchctl = Path("/bin/launchctl")
    if not launchctl.is_file():
        pytest.skip("/bin/launchctl unavailable")
    domain = f"gui/{os.getuid()}"
    probe = subprocess.run([str(launchctl), "print", domain], capture_output=True, text=True)
    if probe.returncode != 0:
        pytest.skip("launchd GUI domain unavailable in this session")

    log_path = tmp_path / "backup.log"
    err_path = tmp_path / "backup.error.log"
    for stream_path in (log_path, err_path):
        stream_path.touch(mode=0o600)
        stream_path.chmod(0o600)

    writer_script = tmp_path / "launchd_writer.py"
    writer_script.write_text(
        """
from pathlib import Path
import fcntl
import json
import os
import sys
import time

root = Path(sys.argv[1])
phase = sys.argv[2]
flags = [fcntl.fcntl(fd, fcntl.F_GETFL) for fd in (1, 2)]
for fd in (1, 2):
    os.write(fd, f"{phase}:start\\n".encode() * 20)
(root / f"{phase}-flags.json").write_text(json.dumps(flags), encoding="utf-8")
if phase == "old":
    deadline = time.monotonic() + 10.0
    while not (root / "append-after-rotate").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    for fd in (1, 2):
        os.write(fd, b"old:after\\n")
    (root / "old-done").touch()
""",
        encoding="utf-8",
    )

    def wait_until(predicate, timeout: float = 12.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.025)
        raise AssertionError("synthetic launchd job timed out")

    labels: list[str] = []

    def launch_job(phase: str) -> None:
        label = f"org.synthetic.tm-host1b-test.{os.getpid()}.{uuid.uuid4().hex[:8]}.{phase}"
        labels.append(label)
        plist = tmp_path / f"{label}.plist"
        plist.write_bytes(
            plistlib.dumps(
                {
                    "Label": label,
                    "ProgramArguments": [sys.executable, str(writer_script), str(tmp_path), phase],
                    "RunAtLoad": True,
                    "KeepAlive": False,
                    "WorkingDirectory": str(tmp_path),
                    "StandardOutPath": str(log_path),
                    "StandardErrorPath": str(err_path),
                }
            )
        )
        subprocess.run([str(launchctl), "bootstrap", domain, str(plist)], check=True)

    try:
        launch_job("old")
        wait_until(lambda: (tmp_path / "old-flags.json").exists())
        initial = {
            p.name: (p.stat().st_ino, stat.S_IMODE(p.stat().st_mode)) for p in (log_path, err_path)
        }
        assert initial["backup.log"][1] == 0o600
        assert initial["backup.error.log"][1] == 0o600

        if inject_mode == "normal":
            summary = manager.rotate_launchd_logs(
                log_paths=[log_path, err_path],
                threshold_bytes=20,
                keep=3,
            )
            assert summary["rotated"] == [str(log_path), str(err_path)]
            assert summary["errors"] == []
            recreated = {}
            for p in (log_path, err_path):
                assert p.exists()
                assert p.read_bytes() == b""
                assert stat.S_IMODE(p.stat().st_mode) == 0o600
                recreated[p.name] = p.stat().st_ino
                assert recreated[p.name] != initial[p.name][0]
        elif inject_mode == "one-shot-enospc":
            import errno
            from unittest.mock import patch

            real_open = os.open

            def fail_stage_open(path, flags, *args, **kwargs):
                if kwargs.get("dir_fd") is not None and (flags & os.O_EXCL):
                    raise OSError(errno.ENOSPC, "injected one-shot recreate ENOSPC")
                return real_open(path, flags, *args, **kwargs)

            with patch.object(os, "open", fail_stage_open):
                summary = manager.rotate_launchd_logs(
                    log_paths=[log_path, err_path],
                    threshold_bytes=20,
                    keep=3,
                )
            assert summary["rotated"] == []
            assert len(summary["errors"]) == 2
            for p in (log_path, err_path):
                assert p.exists()
                assert (p.stat().st_ino, stat.S_IMODE(p.stat().st_mode)) == initial[p.name]
                assert not p.with_name(p.name + ".1").exists()
        elif inject_mode == "one-off-swap-error":
            import errno
            from unittest.mock import patch

            def fail_swap(dir_fd: int, first_name: str, second_name: str) -> None:
                raise OSError(errno.EACCES, "injected one-off swap EACCES")

            with patch.object(manager, "_atomic_swap_in_dir", fail_swap):
                summary = manager.rotate_launchd_logs(
                    log_paths=[log_path, err_path],
                    threshold_bytes=20,
                    keep=3,
                )
            assert summary["rotated"] == []
            assert len(summary["errors"]) == 2
            for p in (log_path, err_path):
                assert p.exists()
                assert (p.stat().st_ino, stat.S_IMODE(p.stat().st_mode)) == initial[p.name]
                assert not p.with_name(p.name + ".1").exists()
                assert not list(tmp_path.glob(".tm-logrotate-*"))
        elif inject_mode == "persistent-io-error":
            import errno
            from unittest.mock import patch

            real_unlink = os.unlink

            def fail_swap_persistent(dir_fd: int, first_name: str, second_name: str) -> None:
                raise OSError(errno.EIO, "injected persistent swap EIO")

            def fail_slot_cleanup(path, *args, **kwargs):
                if kwargs.get("dir_fd") is not None and str(path).startswith(".tm-logrotate-"):
                    raise OSError(errno.EIO, "injected persistent cleanup EIO")
                return real_unlink(path, *args, **kwargs)

            with (
                patch.object(manager, "_atomic_swap_in_dir", fail_swap_persistent),
                patch.object(os, "unlink", fail_slot_cleanup),
            ):
                summary = manager.rotate_launchd_logs(
                    log_paths=[log_path, err_path],
                    threshold_bytes=20,
                    keep=3,
                )
            assert summary["rotated"] == []
            assert len(summary["errors"]) == 2
            for p in (log_path, err_path):
                assert p.exists()
                assert (p.stat().st_ino, stat.S_IMODE(p.stat().st_mode)) == initial[p.name]
        elif inject_mode == "hard-exit-before-swap":
            shim = """
import importlib.util, os, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("rm_crash", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
real_swap = mod._atomic_swap_in_dir
def crash_before_swap(dir_fd, first_name, second_name):
    os._exit(96)
mod._atomic_swap_in_dir = crash_before_swap
mod.rotate_launchd_logs(
    log_paths=[Path(sys.argv[2]), Path(sys.argv[3])], threshold_bytes=20, keep=3
)
"""
            crash_result = subprocess.run(
                [sys.executable, "-c", shim, str(SCRIPT), str(log_path), str(err_path)]
            )
            assert crash_result.returncode == 96
            assert (log_path.stat().st_ino, stat.S_IMODE(log_path.stat().st_mode)) == initial[
                "backup.log"
            ]
        elif inject_mode == "hard-exit-after-swap":
            shim = """
import importlib.util, os, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("rm_crash", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
real_swap = mod._atomic_swap_in_dir
def crash_after_swap(dir_fd, first_name, second_name):
    real_swap(dir_fd, first_name, second_name)
    if first_name == "backup.error.log":
        os._exit(96)
mod._atomic_swap_in_dir = crash_after_swap
mod.rotate_launchd_logs(
    log_paths=[Path(sys.argv[2]), Path(sys.argv[3])], threshold_bytes=20, keep=3
)
"""
            crash_result = subprocess.run(
                [sys.executable, "-c", shim, str(SCRIPT), str(log_path), str(err_path)]
            )
            assert crash_result.returncode == 96
            recreated = {}
            for p in (log_path, err_path):
                assert p.exists()
                assert p.read_bytes() == b""
                assert stat.S_IMODE(p.stat().st_mode) == 0o600
                recreated[p.name] = p.stat().st_ino
                assert recreated[p.name] != initial[p.name][0]
            assert (tmp_path / "backup.log.1").stat().st_ino == initial["backup.log"][0]
            leftover_err = list(tmp_path.glob(".tm-logrotate-backup.error.log.*"))
            assert len(leftover_err) == 1
            assert leftover_err[0].stat().st_ino == initial["backup.error.log"][0]
        elif inject_mode == "sigterm-after-swap":
            shim = """
import importlib.util, os, signal, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("rm_term", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
def interrupted(_signum, _frame):
    raise KeyboardInterrupt("deployment interrupted")
signal.signal(signal.SIGTERM, interrupted)
real_swap = mod._atomic_swap_in_dir
def term_after_swap(dir_fd, first_name, second_name):
    real_swap(dir_fd, first_name, second_name)
    if first_name == "backup.error.log":
        os.kill(os.getpid(), signal.SIGTERM)
mod._atomic_swap_in_dir = term_after_swap
try:
    mod.rotate_launchd_logs(
        log_paths=[Path(sys.argv[2]), Path(sys.argv[3])], threshold_bytes=20, keep=3
    )
except KeyboardInterrupt:
    sys.exit(75)
sys.exit(0)
"""
            term_result = subprocess.run(
                [sys.executable, "-c", shim, str(SCRIPT), str(log_path), str(err_path)]
            )
            assert term_result.returncode == 75
            assert not list(tmp_path.glob(".tm-logrotate-*"))
            recreated = {}
            for p in (log_path, err_path):
                assert p.exists()
                assert p.read_bytes() == b""
                assert stat.S_IMODE(p.stat().st_mode) == 0o600
                recreated[p.name] = p.stat().st_ino
                assert recreated[p.name] != initial[p.name][0]
                assert p.with_name(p.name + ".1").stat().st_ino == initial[p.name][0]
        else:
            raise AssertionError(f"unknown inject_mode: {inject_mode}")

        launch_job("new")
        wait_until(lambda: (tmp_path / "new-flags.json").exists())
        (tmp_path / "append-after-rotate").touch()
        wait_until(lambda: (tmp_path / "old-done").exists())

        old_flags = json.loads((tmp_path / "old-flags.json").read_text(encoding="utf-8"))
        new_flags = json.loads((tmp_path / "new-flags.json").read_text(encoding="utf-8"))
        assert all(flag & os.O_APPEND for flag in old_flags)
        assert all(flag & os.O_APPEND for flag in new_flags)

        if inject_mode == "hard-exit-after-swap":
            converge_summary = manager.rotate_launchd_logs(
                log_paths=[log_path, err_path],
                threshold_bytes=10000,
                keep=3,
            )
            assert converge_summary["errors"] == []
            assert str(err_path) in converge_summary["rotated"]
            assert not list(tmp_path.glob(".tm-logrotate-*"))

        for p in (log_path, err_path):
            active_st = p.stat()
            assert stat.S_IMODE(active_st.st_mode) == 0o600
            if inject_mode in {"normal", "hard-exit-after-swap", "sigterm-after-swap"}:
                archived = p.with_name(p.name + ".1")
                archived_st = archived.stat()
                assert (archived_st.st_ino, stat.S_IMODE(archived_st.st_mode)) == initial[p.name]
                assert archived.read_bytes() == b"old:start\n" * 20 + b"old:after\n"
                assert active_st.st_ino == recreated[p.name]
                assert p.read_bytes() == b"new:start\n" * 20
            else:
                assert active_st.st_ino == initial[p.name][0]
                content = p.read_bytes()
                assert b"old:start\n" * 20 in content
                assert b"new:start\n" * 20 in content
                assert b"old:after\n" in content
    finally:
        for label in labels:
            subprocess.run(
                [str(launchctl), "bootout", f"{domain}/{label}"],
                capture_output=True,
                check=False,
            )


def test_real_launchd_reopen_preserves_0600_mode_and_old_fd_writes_to_rotated_inode(
    tmp_path: Path,
) -> None:
    _run_launchd_reopen_scenario(tmp_path, inject_mode="normal")


@pytest.mark.parametrize(
    "inject_mode",
    [
        "one-shot-enospc",
        "one-off-swap-error",
        "persistent-io-error",
        "hard-exit-before-swap",
        "hard-exit-after-swap",
        "sigterm-after-swap",
    ],
)
def test_real_launchd_reopen_preserves_0600_after_replacement_failure(
    tmp_path: Path, inject_mode: str
) -> None:
    _run_launchd_reopen_scenario(tmp_path, inject_mode=inject_mode)


def test_plist_and_rotation_reject_active_path_colliding_with_numbered_slot(
    tmp_path: Path, caplog
) -> None:
    for slot_suffix in (".1", ".3"):
        case_dir = tmp_path / f"slot-{slot_suffix.strip('.')}"
        log_dir = case_dir / "logs"
        log_dir.mkdir(parents=True)
        agents = case_dir / "agents"
        agents.mkdir()

        active = log_dir / "service.log"
        active_bytes = b"service-active\n" * 30
        active.write_bytes(active_bytes)
        other = log_dir / f"service.log{slot_suffix}"
        other.write_bytes(b"current-stderr\n")

        unrelated = log_dir / "worker.log"
        unrelated_bytes = b"unrelated-healthy\n" * 30
        unrelated.write_bytes(unrelated_bytes)

        for svc in manager.SERVICES:
            label = f"com.engram.trading-max-{svc}"
            if svc == "api":
                out_path, err_path = active, other
            else:
                out_path, err_path = log_dir / f"{svc}.log", log_dir / f"{svc}.error.log"
            (agents / f"{label}.plist").write_bytes(
                plistlib.dumps(
                    {
                        "Label": label,
                        "StandardOutPath": str(out_path),
                        "StandardErrorPath": str(err_path),
                    }
                )
            )

        caplog.clear()
        with caplog.at_level("WARNING"):
            planned = manager.resolve_installed_plist_log_plan(agents, keep=3)
        planned_paths = [item.path for item in planned]
        assert active not in planned_paths
        assert other not in planned_paths
        assert unrelated in planned_paths
        assert str(active) in caplog.text
        assert str(other) in caplog.text
        assert "colliding paths" in caplog.text

        caplog.clear()
        before_ino = other.stat().st_ino
        with other.open("ab") as writer, caplog.at_level("WARNING"):
            summary = manager.rotate_launchd_logs(
                log_paths=(active, other, unrelated),
                threshold_bytes=16,
                keep=3,
            )
            writer.write(b"stderr-continues\n")
            writer.flush()
            assert os.fstat(writer.fileno()).st_ino == before_ino
            assert os.fstat(writer.fileno()).st_nlink == 1
        assert summary["rotated"] == [str(unrelated)]
        assert any("slot collision" in item for item in summary["skipped"])
        assert active.read_bytes() == active_bytes
        assert other.read_bytes() == b"current-stderr\nstderr-continues\n"
        assert (log_dir / "worker.log.1").read_bytes() == unrelated_bytes

    cross_dir = tmp_path / "cross-service"
    cross_logs = cross_dir / "logs"
    cross_logs.mkdir(parents=True)
    cross_agents = cross_dir / "agents"
    cross_agents.mkdir()
    shared = cross_logs / "shared.log"
    shared.write_bytes(b"shared-out\n" * 20)
    shared_slot_2 = cross_logs / "shared.log.2"
    shared_slot_2.write_bytes(b"worker-stream\n" * 20)
    (cross_agents / "com.engram.trading-max-api.plist").write_bytes(
        plistlib.dumps(
            {
                "Label": "com.engram.trading-max-api",
                "StandardOutPath": str(shared),
                "StandardErrorPath": str(cross_logs / "api.error.log"),
            }
        )
    )
    (cross_agents / "com.engram.trading-max-worker.plist").write_bytes(
        plistlib.dumps(
            {
                "Label": "com.engram.trading-max-worker",
                "StandardOutPath": str(shared_slot_2),
                "StandardErrorPath": str(cross_logs / "worker.error.log"),
            }
        )
    )
    caplog.clear()
    with caplog.at_level("WARNING"):
        cross_paths = manager.resolve_installed_plist_log_paths(
            cross_agents, services=("api", "worker"), keep=3
        )
    assert shared not in cross_paths
    assert shared_slot_2 not in cross_paths
    assert "colliding paths" in caplog.text

    alias_probe = cross_dir / "LOGS"
    if alias_probe.exists() and alias_probe.samefile(cross_logs):
        caplog.clear()
        aliased_slot = alias_probe / "SHARED.LOG.3"
        aliased_slot.write_bytes(b"case-aliased-active\n")
        with caplog.at_level("WARNING"):
            alias_summary = manager.rotate_launchd_logs(
                log_paths=(shared, aliased_slot), threshold_bytes=16, keep=3
            )
        assert alias_summary["rotated"] == []
        assert len(alias_summary["skipped"]) == 2
        assert shared.read_bytes() == b"shared-out\n" * 20
        assert aliased_slot.read_bytes() == b"case-aliased-active\n"

    hardlink_dir = tmp_path / "hardlink-slot"
    hardlink_dir.mkdir()
    hl_active = hardlink_dir / "api.log"
    hl_active.write_bytes(b"hardlink-active\n" * 20)
    hl_slot = hardlink_dir / "api.log.1"
    os.link(hl_active, hl_slot)
    caplog.clear()
    with caplog.at_level("WARNING"):
        hl_summary = manager.rotate_launchd_logs(log_paths=(hl_active,), threshold_bytes=16, keep=3)
    assert hl_summary["rotated"] == []
    assert any("inode collision" in item for item in hl_summary["skipped"])
    assert hl_active.read_bytes() == b"hardlink-active\n" * 20

    dir_a = tmp_path / "dir-a"
    dir_b = tmp_path / "dir-b"
    dir_a.mkdir()
    dir_b.mkdir()
    log_a = dir_a / "service.log"
    log_b = dir_b / "service.log.3"
    log_a.write_bytes(b"dir-a-data\n" * 20)
    log_b.write_bytes(b"dir-b-data\n" * 20)
    sep_summary = manager.rotate_launchd_logs(log_paths=(log_a, log_b), threshold_bytes=16, keep=3)
    assert sep_summary["rotated"] == [str(log_a), str(log_b)]
    assert (dir_a / "service.log.1").read_bytes() == b"dir-a-data\n" * 20
    assert (dir_b / "service.log.3.1").read_bytes() == b"dir-b-data\n" * 20


def test_deploy_detects_preflight_dir_swap_and_rotates_relative_to_dir_fd(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    host = SimulatedHost(tmp_path / "swap-host")
    host.log_dir.mkdir()
    planned_api = host.log_dir / "api.log"
    planned_api.write_bytes(b"approved-planned-log\n" * 20)
    host.prepare_log_rotation()
    assert host._rotation_plan is not None
    expected_dir_stat = host.log_dir.stat()
    assert any(
        t.path == planned_api
        and (t.dir_dev, t.dir_ino) == (expected_dir_stat.st_dev, expected_dir_stat.st_ino)
        for t in host._rotation_plan[0]
    )

    saved_parent = tmp_path / "held-original-parent"
    host.log_dir.rename(saved_parent)
    host.log_dir.mkdir()
    replacement_bytes = b"unrelated-replacement-parent-data\n" * 20
    planned_api.write_bytes(replacement_bytes)

    with caplog.at_level("WARNING"):
        host.rotate_logs()

    assert planned_api.read_bytes() == replacement_bytes
    assert not (host.log_dir / "api.log.1").exists()
    assert (saved_parent / "api.log").read_bytes() == b"approved-planned-log\n" * 20
    assert "directory identity changed since preflight" in caplog.text

    caplog.clear()
    host_missing = SimulatedHost(tmp_path / "missing-host")
    host_missing.prepare_log_rotation()
    host_missing.log_dir.mkdir()
    late_log = host_missing.log_dir / "api.log"
    late_bytes = b"created-after-preflight\n" * 20
    late_log.write_bytes(late_bytes)
    with caplog.at_level("WARNING"):
        host_missing.rotate_logs()
    assert late_log.read_bytes() == late_bytes
    assert not (host_missing.log_dir / "api.log.1").exists()
    assert "did not exist during preflight" in caplog.text

    mid_dir = tmp_path / "mid-swap"
    mid_dir.mkdir()
    mid_log = mid_dir / "api.log"
    mid_bytes = b"original-dir-fd-target\n" * 20
    mid_log.write_bytes(mid_bytes)
    mid_saved = tmp_path / "mid-saved"
    real_stat = os.stat
    swapped = False

    def swap_after_open(path, *args, **kwargs):
        nonlocal swapped
        if not swapped and kwargs.get("dir_fd") is not None and path == "api.log":
            swapped = True
            mid_dir.rename(mid_saved)
            mid_dir.mkdir()
            (mid_dir / "api.log").write_bytes(b"post-open-decoy\n" * 20)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", swap_after_open)
    summary = manager.rotate_launchd_logs(log_paths=(mid_log,), threshold_bytes=16, keep=3)
    assert summary["rotated"] == [str(mid_log)]
    assert (mid_saved / "api.log.1").read_bytes() == mid_bytes
    assert (mid_saved / "api.log").read_bytes() == b""
    assert (mid_dir / "api.log").read_bytes() == b"post-open-decoy\n" * 20
    assert not (mid_dir / "api.log.1").exists()


def test_plist_validation_rejects_secrets_apfs_case_aliases_and_symlink_ancestors(
    tmp_path: Path, caplog
) -> None:
    state = tmp_path / "state"
    secrets = state / "secrets"
    secrets.mkdir(parents=True)
    secret_file = secrets / "private-value.json"
    secret_file.write_bytes(b"synthetic private data")

    symlink_ancestor = tmp_path / "outside-link"
    symlink_ancestor.symlink_to(secrets)
    nested_via_symlink = symlink_ancestor / "sub" / "api.log"
    (secrets / "sub").mkdir()

    valid_logs = state / "logs"
    valid_logs.mkdir()
    valid_target = valid_logs / "api.log"

    candidates_to_reject = [
        secrets / "api.log",
        secrets,
        nested_via_symlink,
    ]
    case_alias = state / "SECRETS" / "private-value.json"
    if case_alias.exists():
        candidates_to_reject.append(case_alias)
        candidates_to_reject.append(state / "SECRETS" / "nonexistent-sub" / "api.log")
        state_no_secrets = tmp_path / "state-fresh"
        state_no_secrets.mkdir()
        assert (
            manager._validate_plist_log_path(
                str(state_no_secrets / "SECRETS" / "api.log"),
                key="StandardOutPath",
                plist_name="fixture",
                expected_uid=os.geteuid(),
                state_dir=state_no_secrets,
            )
            is None
        )

    for bad_path in candidates_to_reject:
        caplog.clear()
        with caplog.at_level("WARNING"):
            result = manager._validate_plist_log_path(
                str(bad_path),
                key="StandardOutPath",
                plist_name="fixture",
                expected_uid=os.geteuid(),
                state_dir=state,
            )
        assert result is None, f"expected rejection for {bad_path}"
        assert "enters secrets directory" in caplog.text

    assert (
        manager._validate_plist_log_path(
            str(valid_target),
            key="StandardOutPath",
            plist_name="fixture",
            expected_uid=os.geteuid(),
            state_dir=state,
        )
        == valid_target
    )


def test_worst_case_6_dirs_10_generations_constant_dir_fd_ops_and_no_post_stop_plist_read(
    tmp_path: Path, monkeypatch
) -> None:
    from contextlib import ExitStack
    from unittest.mock import patch

    host = SimulatedHost(tmp_path / "bound")
    guard = tmp_path / "target"
    guard.mkdir()
    log_paths: list[Path] = []
    for idx, name in enumerate(manager.KNOWN_LAUNCHD_LOGS):
        directory = guard / f"out-{idx}"
        directory.mkdir()
        active = directory / name
        active.write_bytes(b"fresh synthetic content\n" * 4)
        active.chmod(0o640)
        log_paths.append(active)
        for gen in range(1, 11):
            active.with_name(f"{name}.{gen}").write_bytes(f"old synthetic {idx}/{gen}\n".encode())
    for idx, service in enumerate(manager.SERVICES):
        label = f"com.engram.trading-max-{service}"
        (host.agents / f"{label}.plist").write_bytes(
            plistlib.dumps(
                {
                    "Label": label,
                    "StandardOutPath": str(log_paths[idx * 2]),
                    "StandardErrorPath": str(log_paths[idx * 2 + 1]),
                }
            )
        )

    monkeypatch.setenv("TRADING_MAX_LOG_ROTATE_KEEP", "10")
    monkeypatch.setenv("TRADING_MAX_LOG_ROTATE_BYTES", "20")
    host.prepare_log_rotation()
    assert host._rotation_plan is not None
    assert [t.path for t in host._rotation_plan[0]] == log_paths
    assert host._rotation_plan[1:] == (20, 10)

    ops = (
        "stat",
        "lstat",
        "unlink",
        "rename",
        "open",
        "fstat",
        "fchmod",
        "close",
        "listdir",
        "scandir",
    )
    with ExitStack() as stack:
        spies = {op: stack.enter_context(patch.object(os, op, wraps=getattr(os, op))) for op in ops}
        swap_spy = stack.enter_context(
            patch.object(manager, "_atomic_swap_in_dir", wraps=manager._atomic_swap_in_dir)
        )
        stack.enter_context(
            patch.object(
                manager,
                "resolve_installed_plist_log_plan",
                side_effect=AssertionError("post-stop plist load"),
            )
        )
        host.rotate_logs()
        counts = {op: spies[op].call_count for op in ops}
        swap_count = swap_spy.call_count

    assert counts["listdir"] == 0
    assert counts["scandir"] == 0
    assert counts["lstat"] == 0
    assert counts["stat"] == 72
    assert counts["unlink"] == 6
    assert counts["rename"] == 60
    assert swap_count == 6
    assert counts["open"] == counts["fstat"] == counts["close"] == 12
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o640 and p.stat().st_size == 0 for p in log_paths)


def test_recreate_failure_modes_and_atomic_swap_failures_preserve_original_mode(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    import errno

    dir_fchmod = tmp_path / "fchmod-fail"
    dir_fchmod.mkdir()
    log_a = dir_fchmod / "api.log"
    log_a_bytes = b"keep-0640-on-fchmod-fail\n" * 20
    log_a.write_bytes(log_a_bytes)
    log_a.chmod(0o640)
    log_a_ino = log_a.stat().st_ino

    real_fchmod = os.fchmod

    def fail_staged_fchmod(fd: int, mode: int) -> None:
        if mode == 0o640:
            raise OSError(errno.EPERM, "synthetic fchmod denied")
        real_fchmod(fd, mode)

    prev_umask = os.umask(0o077)
    try:
        monkeypatch.setattr(os, "fchmod", fail_staged_fchmod)
        with caplog.at_level("WARNING"):
            summary_fchmod = manager.rotate_launchd_logs(dir_fchmod, threshold_bytes=20, keep=3)
    finally:
        os.umask(prev_umask)
    monkeypatch.undo()
    assert summary_fchmod["rotated"] == []
    assert any("recreate chmod failed" in e for e in summary_fchmod["errors"])
    assert log_a.stat().st_ino == log_a_ino
    assert stat.S_IMODE(log_a.stat().st_mode) == 0o640
    assert log_a.read_bytes() == log_a_bytes
    assert not (dir_fchmod / "api.log.1").exists()
    assert not list(dir_fchmod.glob(".tm-logrotate-*"))

    dir_undo = tmp_path / "undo-swap"
    dir_undo.mkdir()
    log_b = dir_undo / "backup.log"
    log_b_bytes = b"restore-on-swap-fail\n" * 20
    log_b.write_bytes(log_b_bytes)
    log_b.chmod(0o600)
    log_b_ino = log_b.stat().st_ino
    existing_slot1 = dir_undo / "backup.log.1"
    existing_slot1.write_bytes(b"existing-archive-1\n")

    def fail_swap_once(dir_fd: int, first_name: str, second_name: str) -> None:
        raise OSError(errno.EACCES, "synthetic swap denied")

    caplog.clear()
    monkeypatch.setattr(manager, "_atomic_swap_in_dir", fail_swap_once)
    with caplog.at_level("WARNING"):
        summary_undo = manager.rotate_launchd_logs(log_paths=(log_b,), threshold_bytes=20, keep=3)
    assert summary_undo["rotated"] == []
    assert any("synthetic swap denied" in e for e in summary_undo["errors"])
    assert log_b.exists()
    assert log_b.stat().st_ino == log_b_ino
    assert stat.S_IMODE(log_b.stat().st_mode) == 0o600
    assert log_b.read_bytes() == log_b_bytes
    assert existing_slot1.read_bytes() == b"existing-archive-1\n"
    assert not (dir_undo / "backup.log.2").exists()
    assert not list(dir_undo.glob(".tm-logrotate-*"))

    monkeypatch.undo()
    dir_persist = tmp_path / "persist-io"
    dir_persist.mkdir()
    log_c = dir_persist / "backup.log"
    log_c_bytes = b"persist-original-active\n" * 20
    log_c.write_bytes(log_c_bytes)
    log_c.chmod(0o600)
    log_c_ino = log_c.stat().st_ino

    real_unlink = os.unlink

    def fail_persist_swap(dir_fd: int, first_name: str, second_name: str) -> None:
        raise OSError(errno.EIO, "persistent swap I/O error")

    def fail_persist_unlink(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None:
            raise OSError(errno.EIO, "persistent unlink I/O error")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(manager, "_atomic_swap_in_dir", fail_persist_swap)
    monkeypatch.setattr(os, "unlink", fail_persist_unlink)
    summary_persist = manager.rotate_launchd_logs(log_paths=(log_c,), threshold_bytes=20, keep=3)
    assert summary_persist["rotated"] == []
    assert any("persistent swap I/O error" in e for e in summary_persist["errors"])
    assert log_c.stat().st_ino == log_c_ino
    assert stat.S_IMODE(log_c.stat().st_mode) == 0o600
    assert log_c.read_bytes() == log_c_bytes

    monkeypatch.undo()
    dir_place = tmp_path / "place-fail"
    dir_place.mkdir()
    log_d = dir_place / "worker.log"
    log_d_bytes = b"keep-on-place-fail\n" * 20
    log_d.write_bytes(log_d_bytes)
    log_d.chmod(0o600)
    log_d_ino = log_d.stat().st_ino
    slot_d1 = dir_place / "worker.log.1"
    slot_d1.write_bytes(b"slot-d1\n")

    real_rename = os.rename

    def fail_tmp_to_slot1(src, dst, *args, **kwargs):
        if kwargs.get("src_dir_fd") is not None and str(src).startswith(".tm-logrotate-"):
            raise OSError(errno.EACCES, "synthetic slot1 placement denied")
        return real_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", fail_tmp_to_slot1)
    summary_place = manager.rotate_launchd_logs(log_paths=(log_d,), threshold_bytes=20, keep=3)
    assert summary_place["rotated"] == []
    assert any("synthetic slot1 placement denied" in e for e in summary_place["errors"])
    assert log_d.read_bytes() == b""
    assert stat.S_IMODE(log_d.stat().st_mode) == 0o600
    assert (dir_place / "worker.log.2").read_bytes() == b"slot-d1\n"
    leftover_place = list(dir_place.glob(".tm-logrotate-worker.log.*"))
    assert len(leftover_place) == 1
    assert leftover_place[0].stat().st_ino == log_d_ino
    assert leftover_place[0].read_bytes() == log_d_bytes

    monkeypatch.undo()
    converge_place = manager.rotate_launchd_logs(log_paths=(log_d,), threshold_bytes=20, keep=3)
    assert converge_place["rotated"] == [str(log_d)]
    assert converge_place["errors"] == []
    assert not list(dir_place.glob(".tm-logrotate-*"))
    assert slot_d1.stat().st_ino == log_d_ino
    assert slot_d1.read_bytes() == log_d_bytes
    assert (dir_place / "worker.log.2").read_bytes() == b"slot-d1\n"


def test_rotate_launchd_logs_skips_when_filesystem_does_not_support_atomic_swap(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    import errno

    unsupported_dir = tmp_path / "unsupported-fs"
    unsupported_dir.mkdir()
    active_u = unsupported_dir / "api.log"
    active_u_bytes = b"unsupported-fs-active\n" * 20
    active_u.write_bytes(active_u_bytes)
    active_u.chmod(0o600)
    active_u_ino = active_u.stat().st_ino
    for gen in (1, 2, 3):
        (unsupported_dir / f"api.log.{gen}").write_bytes(f"gen-{gen}\n".encode())

    supported_dir = tmp_path / "supported-fs"
    supported_dir.mkdir()
    active_s = supported_dir / "worker.log"
    active_s_bytes = b"supported-fs-active\n" * 20
    active_s.write_bytes(active_s_bytes)
    active_s.chmod(0o600)

    unsupported_fd_dev = unsupported_dir.stat().st_dev
    real_supports = manager._dir_supports_atomic_swap
    real_os_open = os.open
    staged_temp_opens: list[str] = []

    def spy_open(path, flags, *args, **kwargs):
        if kwargs.get("dir_fd") is not None and str(path).startswith(".tm-logrotate-"):
            staged_temp_opens.append(str(path))
        return real_os_open(path, flags, *args, **kwargs)

    def fake_supports(dir_fd: int) -> bool:
        if os.fstat(dir_fd).st_ino == unsupported_dir.stat().st_ino and (
            os.fstat(dir_fd).st_dev == unsupported_fd_dev
        ):
            return False
        return real_supports(dir_fd)

    monkeypatch.setattr(manager, "_dir_supports_atomic_swap", fake_supports)
    monkeypatch.setattr(os, "open", spy_open)
    with caplog.at_level("WARNING"):
        summary = manager.rotate_launchd_logs(
            log_paths=(active_u, active_s), threshold_bytes=20, keep=3
        )

    assert summary["errors"] == []
    assert summary["rotated"] == [str(active_s)]
    assert f"{active_u}: atomic swap unsupported" in summary["skipped"]
    assert "does not support atomic swap" in caplog.text
    assert active_u.stat().st_ino == active_u_ino
    assert stat.S_IMODE(active_u.stat().st_mode) == 0o600
    assert active_u.read_bytes() == active_u_bytes
    for gen in (1, 2, 3):
        assert (unsupported_dir / f"api.log.{gen}").read_bytes() == f"gen-{gen}\n".encode()
    assert not list(unsupported_dir.glob(".tm-logrotate-*"))
    assert len(staged_temp_opens) == 1
    assert active_s.read_bytes() == b""
    assert (supported_dir / "worker.log.1").read_bytes() == active_s_bytes

    monkeypatch.undo()
    caplog.clear()
    enotsup_dir = tmp_path / "enotsup-call"
    enotsup_dir.mkdir()
    active_e = enotsup_dir / "api.error.log"
    active_e_bytes = b"enotsup-active\n" * 20
    active_e.write_bytes(active_e_bytes)
    active_e.chmod(0o600)
    active_e_ino = active_e.stat().st_ino
    slot_e1 = enotsup_dir / "api.error.log.1"
    slot_e1.write_bytes(b"prior-1\n")

    def raise_enotsup(dir_fd: int, first_name: str, second_name: str) -> None:
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(manager, "_atomic_swap_in_dir", raise_enotsup)
    with caplog.at_level("WARNING"):
        summary_e = manager.rotate_launchd_logs(log_paths=(active_e,), threshold_bytes=20, keep=3)

    assert summary_e["errors"] == []
    assert summary_e["rotated"] == []
    assert f"{active_e}: atomic swap unsupported" in summary_e["skipped"]
    assert "does not support atomic swap" in caplog.text
    assert active_e.stat().st_ino == active_e_ino
    assert active_e.read_bytes() == active_e_bytes
    assert slot_e1.read_bytes() == b"prior-1\n"
    assert not (enotsup_dir / "api.error.log.2").exists()
    assert not list(enotsup_dir.glob(".tm-logrotate-*"))

    if sys.platform == "darwin":
        import ctypes
        import struct

        monkeypatch.undo()
        caplog.clear()
        ctypes_dir = tmp_path / "ctypes-enotsup"
        ctypes_dir.mkdir()
        active_c = ctypes_dir / "api.log"
        active_c_bytes = b"ctypes-enotsup\n" * 20
        active_c.write_bytes(active_c_bytes)
        (ctypes_dir / "api.log.1").write_bytes(b"ctypes-slot-1\n")

        def no_cap_swap(*_args):
            raise AssertionError("should not be called when fgetattrlist reports unsupported")

        def no_cap_fgetattrlist(_fd, _attrlist, buf, _size, _opts):
            raw = struct.pack("=I4I4I", 36, 0, 0, 0, 0, 0, 0x00040000, 0, 0)
            ctypes.memmove(buf, raw, len(raw))
            return 0

        monkeypatch.setattr(
            manager,
            "_load_libc",
            lambda: SimpleNamespace(renameatx_np=no_cap_swap, fgetattrlist=no_cap_fgetattrlist),
        )
        with caplog.at_level("WARNING"):
            summary_cap = manager.rotate_launchd_logs(log_paths=(active_c,), threshold_bytes=20)
        assert summary_cap["errors"] == []
        assert f"{active_c}: atomic swap unsupported" in summary_cap["skipped"]
        assert active_c.read_bytes() == active_c_bytes
        assert (ctypes_dir / "api.log.1").read_bytes() == b"ctypes-slot-1\n"

        def yes_cap_fgetattrlist(_fd, _attrlist, buf, _size, _opts):
            raw = struct.pack("=I4I4I", 36, 0, 0x00040000, 0, 0, 0, 0x00040000, 0, 0)
            ctypes.memmove(buf, raw, len(raw))
            return 0

        def enotsup_swap(*_args):
            ctypes.set_errno(errno.ENOTSUP)
            return -1

        monkeypatch.setattr(
            manager,
            "_load_libc",
            lambda: SimpleNamespace(fgetattrlist=yes_cap_fgetattrlist, renameatx_np=enotsup_swap),
        )
        with caplog.at_level("WARNING"):
            summary_swap_enotsup = manager.rotate_launchd_logs(
                log_paths=(active_c,), threshold_bytes=20
            )
        assert summary_swap_enotsup["errors"] == []
        assert f"{active_c}: atomic swap unsupported" in summary_swap_enotsup["skipped"]
        assert active_c.read_bytes() == active_c_bytes
        assert (ctypes_dir / "api.log.1").read_bytes() == b"ctypes-slot-1\n"


@pytest.mark.parametrize("phase", ["before-swap", "after-swap"])
def test_rotate_launchd_logs_competing_writer_during_atomic_swap_never_unlinked(
    tmp_path: Path, monkeypatch, phase: str
) -> None:
    case = tmp_path / phase
    case.mkdir()
    log = case / "api.error.log"
    initial_bytes = b"old lines\n" * 30
    log.write_bytes(initial_bytes)
    log.chmod(0o600)
    old_ino = log.stat().st_ino

    inside_fd: int | None = None
    real_swap = manager._atomic_swap_in_dir

    def open_during_swap(dir_fd: int, first_name: str, second_name: str) -> None:
        nonlocal inside_fd
        if phase == "before-swap":
            inside_fd = os.open(log, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            os.write(inside_fd, b"new writer emitted line\n")
            real_swap(dir_fd, first_name, second_name)
        else:
            real_swap(dir_fd, first_name, second_name)
            inside_fd = os.open(log, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            os.write(inside_fd, b"new writer emitted line\n")

    monkeypatch.setattr(manager, "_atomic_swap_in_dir", open_during_swap)
    try:
        result = manager.rotate_launchd_logs(log_paths=(log,), threshold_bytes=16, keep=3)
        assert result["rotated"] == [str(log)]
        assert result["errors"] == []
        assert inside_fd is not None
        assert os.fstat(inside_fd).st_nlink == 1
    finally:
        monkeypatch.undo()
        if inside_fd is not None:
            os.close(inside_fd)

    archived = case / "api.error.log.1"
    assert archived.stat().st_ino == old_ino
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert stat.S_IMODE(archived.stat().st_mode) == 0o600
    if phase == "before-swap":
        assert log.read_bytes() == b""
        assert archived.read_bytes() == initial_bytes + b"new writer emitted line\n"
    else:
        assert log.read_bytes() == b"new writer emitted line\n"
        assert archived.read_bytes() == initial_bytes


def test_cutover_collects_slot_inodes_for_whole_plan_and_rejects_both_sides_on_late_hardlink(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    host = SimulatedHost(tmp_path / "late-hardlink-host")
    host.log_dir.mkdir()
    stdout_log = host.log_dir / "api.log"
    stderr_log = host.log_dir / "api.error.log"
    unrelated_log = host.log_dir / "web.log"
    stdout_bytes = b"original stdout stream\n" * 20
    stderr_bytes = b"original stderr stream\n" * 20
    unrelated_bytes = b"unrelated healthy log\n" * 20
    stdout_log.write_bytes(stdout_bytes)
    stderr_log.write_bytes(stderr_bytes)
    unrelated_log.write_bytes(unrelated_bytes)
    (host.log_dir / "api.log.1").write_bytes(b"stdout-gen-1\n")
    (host.log_dir / "api.log.2").write_bytes(b"stdout-gen-2\n")
    (host.log_dir / "api.error.log.1").write_bytes(b"stderr-gen-1\n")

    monkeypatch.setenv("TRADING_MAX_LOG_ROTATE_BYTES", "16")
    host.prepare_log_rotation()
    assert host._rotation_plan is not None
    planned_paths = [t.path for t in host._rotation_plan[0]]
    assert stdout_log in planned_paths
    assert stderr_log in planned_paths
    assert unrelated_log in planned_paths

    os.link(stderr_log, host.log_dir / "api.log.3")
    stdout_ino = stdout_log.stat().st_ino
    stderr_ino = stderr_log.stat().st_ino

    caplog.clear()
    with stderr_log.open("ab") as writer, caplog.at_level("WARNING"):
        host.rotate_logs()
        writer.write(b"stderr-still-linked\n")
        writer.flush()
        assert os.fstat(writer.fileno()).st_ino == stderr_ino
        assert os.fstat(writer.fileno()).st_nlink == 2

    assert stdout_log.stat().st_ino == stdout_ino
    assert stderr_log.stat().st_ino == stderr_ino
    assert stdout_log.read_bytes() == stdout_bytes
    assert stderr_log.read_bytes() == stderr_bytes + b"stderr-still-linked\n"
    assert (host.log_dir / "api.log.1").read_bytes() == b"stdout-gen-1\n"
    assert (host.log_dir / "api.log.2").read_bytes() == b"stdout-gen-2\n"
    assert (host.log_dir / "api.error.log.1").read_bytes() == b"stderr-gen-1\n"
    assert not (host.log_dir / "api.error.log.2").exists()
    assert unrelated_log.read_bytes() == b""
    assert (host.log_dir / "web.log.1").read_bytes() == unrelated_bytes
    assert "shares inode with active log" in caplog.text

    cross_agents = tmp_path / "cross-agents"
    cross_agents.mkdir()
    dir_a = tmp_path / "dir-a"
    dir_b = tmp_path / "dir-b"
    dir_a.mkdir()
    dir_b.mkdir()
    cross_a = dir_a / "stdout.log"
    cross_b = dir_b / "stderr.log"
    cross_a_bytes = b"cross-a\n" * 20
    cross_b_bytes = b"cross-b\n" * 20
    cross_a.write_bytes(cross_a_bytes)
    cross_b.write_bytes(cross_b_bytes)
    (cross_agents / "com.engram.trading-max-api.plist").write_bytes(
        plistlib.dumps(
            {
                "Label": "com.engram.trading-max-api",
                "StandardOutPath": str(cross_a),
                "StandardErrorPath": str(cross_b),
            }
        )
    )
    plan = manager.resolve_installed_plist_log_plan(cross_agents, services=("api",), keep=3)
    assert len(plan) == 2

    os.link(cross_b, dir_a / "stdout.log.3")
    caplog.clear()
    with caplog.at_level("WARNING"):
        summary = manager.rotate_launchd_logs(log_paths=plan, threshold_bytes=16, keep=3)
    assert summary["rotated"] == []
    assert sorted(summary["skipped"]) == [
        f"{cross_a}: slot inode collision",
        f"{cross_b}: slot inode collision",
    ]
    assert cross_a.read_bytes() == cross_a_bytes
    assert cross_b.read_bytes() == cross_b_bytes
    assert not (dir_b / "stderr.log.1").exists()

    dir_mode = tmp_path / "log-dir-hardlink"
    dir_mode.mkdir()
    api_d = dir_mode / "api.log"
    worker_d = dir_mode / "worker.log"
    web_error_d = dir_mode / "web.error.log"
    api_d.write_bytes(b"api-d\n" * 20)
    worker_d.write_bytes(b"worker-d\n" * 20)
    web_error_d.write_bytes(b"web-error-d\n" * 20)
    os.link(worker_d, dir_mode / "api.log.2")
    summary_dir = manager.rotate_launchd_logs(dir_mode, threshold_bytes=16, keep=3)
    assert summary_dir["rotated"] == ["web.error.log"]
    assert sorted(summary_dir["skipped"]) == [
        "api.log: slot inode collision",
        "worker.log: slot inode collision",
    ]
    assert api_d.read_bytes() == b"api-d\n" * 20
    assert worker_d.read_bytes() == b"worker-d\n" * 20
    assert not (dir_mode / "worker.log.1").exists()
    assert (dir_mode / "web.error.log.1").read_bytes() == b"web-error-d\n" * 20


def test_sigterm_sigint_and_interruption_after_swap_preserve_log_and_converge(
    tmp_path: Path, monkeypatch
) -> None:
    import signal

    term_dir = tmp_path / "sigterm-after-swap"
    term_dir.mkdir()
    term_log = term_dir / "api.error.log"
    term_initial = b"before-sigterm-swap\n" * 30
    term_log.write_bytes(term_initial)
    term_log.chmod(0o600)
    term_ino = term_log.stat().st_ino
    for gen in (1, 2, 3):
        (term_dir / f"api.error.log.{gen}").write_bytes(f"gen-{gen}\n".encode())

    term_script = tmp_path / "sigterm_probe.py"
    term_script.write_text(
        """
import importlib.util
import os
import signal
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("rm_term", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

def interrupted(_signum, _frame):
    raise KeyboardInterrupt("deployment interrupted")

signal.signal(signal.SIGTERM, interrupted)

log_path = Path(sys.argv[2])
writer_fd = os.open(log_path, os.O_WRONLY | os.O_APPEND)
real_swap = mod._atomic_swap_in_dir

def sigterm_after_swap(dir_fd, first_name, second_name):
    real_swap(dir_fd, first_name, second_name)
    os.kill(os.getpid(), signal.SIGTERM)

mod._atomic_swap_in_dir = sigterm_after_swap
try:
    try:
        mod.rotate_launchd_logs(log_paths=(log_path,), threshold_bytes=20, keep=3)
    except KeyboardInterrupt:
        os.write(writer_fd, b"writer-after-sigterm\\n")
        assert os.fstat(writer_fd).st_nlink == 1
        sys.exit(75)
finally:
    os.close(writer_fd)
sys.exit(0)
""",
        encoding="utf-8",
    )
    term_res = subprocess.run([sys.executable, str(term_script), str(SCRIPT), str(term_log)])
    assert term_res.returncode == 75
    assert term_log.read_bytes() == b""
    assert stat.S_IMODE(term_log.stat().st_mode) == 0o600
    assert term_log.stat().st_ino != term_ino
    assert (term_dir / "api.error.log.1").stat().st_ino == term_ino
    assert stat.S_IMODE((term_dir / "api.error.log.1").stat().st_mode) == 0o600
    assert (term_dir / "api.error.log.1").read_bytes() == term_initial + b"writer-after-sigterm\n"
    assert (term_dir / "api.error.log.2").read_bytes() == b"gen-1\n"
    assert (term_dir / "api.error.log.3").read_bytes() == b"gen-2\n"
    assert not list(term_dir.glob(".tm-logrotate-*"))

    int_dir = tmp_path / "sigint-after-swap"
    int_dir.mkdir()
    int_log = int_dir / "worker.error.log"
    int_initial = b"before-sigint-swap\n" * 30
    int_log.write_bytes(int_initial)
    int_log.chmod(0o600)
    int_ino = int_log.stat().st_ino
    (int_dir / "worker.error.log.1").write_bytes(b"int-gen-1\n")

    int_script = tmp_path / "sigint_probe.py"
    int_script.write_text(
        """
import importlib.util
import os
import signal
import sys
from pathlib import Path

signal.signal(signal.SIGINT, signal.default_int_handler)
spec = importlib.util.spec_from_file_location("rm_int", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

log_path = Path(sys.argv[2])
real_swap = mod._atomic_swap_in_dir

def sigint_after_swap(dir_fd, first_name, second_name):
    real_swap(dir_fd, first_name, second_name)
    os.kill(os.getpid(), signal.SIGINT)

mod._atomic_swap_in_dir = sigint_after_swap
try:
    mod.rotate_launchd_logs(log_paths=(log_path,), threshold_bytes=20, keep=3)
except KeyboardInterrupt:
    sys.exit(76)
sys.exit(0)
""",
        encoding="utf-8",
    )
    int_res = subprocess.run([sys.executable, str(int_script), str(SCRIPT), str(int_log)])
    assert int_res.returncode == 76
    assert int_log.read_bytes() == b""
    assert stat.S_IMODE(int_log.stat().st_mode) == 0o600
    assert (int_dir / "worker.error.log.1").stat().st_ino == int_ino
    assert (int_dir / "worker.error.log.1").read_bytes() == int_initial
    assert (int_dir / "worker.error.log.2").read_bytes() == b"int-gen-1\n"
    assert not list(int_dir.glob(".tm-logrotate-*"))

    ki_dir = tmp_path / "direct-ki-after-swap"
    ki_dir.mkdir()
    ki_log = ki_dir / "api.error.log"
    ki_initial = b"direct-ki-history\n" * 30
    ki_log.write_bytes(ki_initial)
    ki_log.chmod(0o600)
    ki_ino = ki_log.stat().st_ino
    for gen in (1, 2, 3):
        (ki_dir / f"api.error.log.{gen}").write_bytes(f"ki-gen-{gen}\n".encode())

    real_swap = manager._atomic_swap_in_dir

    def raise_ki_after_swap(dir_fd: int, first_name: str, second_name: str) -> None:
        real_swap(dir_fd, first_name, second_name)
        raise KeyboardInterrupt("injected directly after swap")

    writer_fd = os.open(ki_log, os.O_WRONLY | os.O_APPEND)
    try:
        monkeypatch.setattr(manager, "_atomic_swap_in_dir", raise_ki_after_swap)
        with pytest.raises(KeyboardInterrupt, match="injected directly after swap"):
            manager.rotate_launchd_logs(log_paths=(ki_log,), threshold_bytes=20, keep=3)
        monkeypatch.undo()

        assert ki_log.read_bytes() == b""
        assert stat.S_IMODE(ki_log.stat().st_mode) == 0o600
        assert ki_log.stat().st_ino != ki_ino
        assert os.fstat(writer_fd).st_nlink == 1
        os.write(writer_fd, b"continued-writer-while-temp\n")
        for gen in (1, 2, 3):
            assert (ki_dir / f"api.error.log.{gen}").read_bytes() == f"ki-gen-{gen}\n".encode()
        leftover_ki = list(ki_dir.glob(".tm-logrotate-api.error.log.*"))
        assert len(leftover_ki) == 1
        assert leftover_ki[0].stat().st_ino == ki_ino

        converged = manager.rotate_launchd_logs(log_paths=(ki_log,), threshold_bytes=20, keep=3)
        assert converged["rotated"] == [str(ki_log)]
        assert converged["errors"] == []
        assert not list(ki_dir.glob(".tm-logrotate-*"))
        assert os.fstat(writer_fd).st_nlink == 1
        os.write(writer_fd, b"continued-writer-at-slot1\n")
    finally:
        monkeypatch.undo()
        os.close(writer_fd)

    assert (ki_dir / "api.error.log.1").stat().st_ino == ki_ino
    assert (ki_dir / "api.error.log.1").read_bytes() == (
        ki_initial + b"continued-writer-while-temp\ncontinued-writer-at-slot1\n"
    )
    assert (ki_dir / "api.error.log.2").read_bytes() == b"ki-gen-1\n"
    assert (ki_dir / "api.error.log.3").read_bytes() == b"ki-gen-2\n"

    pre_dir = tmp_path / "ki-before-swap"
    pre_dir.mkdir()
    pre_log = pre_dir / "backup.log"
    pre_initial = b"pre-swap-original\n" * 20
    pre_log.write_bytes(pre_initial)
    pre_log.chmod(0o640)
    pre_ino = pre_log.stat().st_ino
    for gen in (1, 2, 3):
        (pre_dir / f"backup.log.{gen}").write_bytes(f"pre-gen-{gen}\n".encode())

    real_fchmod = os.fchmod

    def interrupt_during_stage_fchmod(fd: int, mode: int) -> None:
        real_fchmod(fd, mode)
        raise KeyboardInterrupt("interrupted before swap")

    prev_umask = os.umask(0o077)
    try:
        monkeypatch.setattr(os, "fchmod", interrupt_during_stage_fchmod)
        with pytest.raises(KeyboardInterrupt, match="interrupted before swap"):
            manager.rotate_launchd_logs(log_paths=(pre_log,), threshold_bytes=20, keep=3)
    finally:
        monkeypatch.undo()
        os.umask(prev_umask)

    assert pre_log.stat().st_ino == pre_ino
    assert stat.S_IMODE(pre_log.stat().st_mode) == 0o640
    assert pre_log.read_bytes() == pre_initial
    for gen in (1, 2, 3):
        assert (pre_dir / f"backup.log.{gen}").read_bytes() == f"pre-gen-{gen}\n".encode()
    assert not list(pre_dir.glob(".tm-logrotate-*"))

    import threading

    host = SimulatedHost(tmp_path / "deploy-term")
    host.log_dir.mkdir()
    host_log = host.log_dir / "api.error.log"
    host_payload = b"deploy-sigterm-history\n" * 30
    host_log.write_bytes(host_payload)
    host_log.chmod(0o600)
    host_ino = host_log.stat().st_ino
    (host.log_dir / "api.error.log.1").write_bytes(b"host-gen-1\n")

    def interrupted(_signum, _frame):
        raise KeyboardInterrupt("deployment interrupted")

    prev_term_handler = signal.getsignal(signal.SIGTERM)
    bg_stop = threading.Event()
    bg_ready = threading.Event()

    def background_sleeper() -> None:
        bg_ready.set()
        bg_stop.wait(timeout=10.0)

    bg_thread = threading.Thread(target=background_sleeper, daemon=True)
    bg_thread.start()
    assert bg_ready.wait(timeout=2.0)

    def swap_with_sigterm(dir_fd: int, first_name: str, second_name: str) -> None:
        real_swap(dir_fd, first_name, second_name)
        if first_name == "api.error.log":
            os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setenv("TRADING_MAX_LOG_ROTATE_BYTES", "20")
    monkeypatch.setattr(manager, "_atomic_swap_in_dir", swap_with_sigterm)
    signal.signal(signal.SIGTERM, interrupted)
    try:
        with pytest.raises(KeyboardInterrupt, match="deployment interrupted"):
            host.execute()
    finally:
        bg_stop.set()
        bg_thread.join(timeout=2.0)
        signal.signal(signal.SIGTERM, prev_term_handler)
        monkeypatch.undo()

    assert json.loads(host.record.read_text())["phase"] == "rolled-back"
    assert host.running is True
    assert host_log.read_bytes() == b""
    assert stat.S_IMODE(host_log.stat().st_mode) == 0o600
    assert (host.log_dir / "api.error.log.1").stat().st_ino == host_ino
    assert (host.log_dir / "api.error.log.1").read_bytes() == host_payload
    assert (host.log_dir / "api.error.log.2").read_bytes() == b"host-gen-1\n"
    assert not list(host.log_dir.glob(".tm-logrotate-*"))

    mid_dir = tmp_path / "mid-shift-converge"
    mid_dir.mkdir()
    mid_log = mid_dir / "api.log"
    mid_log.write_bytes(b"")
    mid_log.chmod(0o600)
    mid_tmp = mid_dir / ".tm-logrotate-api.log.tmp"
    mid_tmp.write_bytes(b"swapped-active-history\n" * 10)
    (mid_dir / "api.log.1").write_bytes(b"mid-gen-1\n")
    (mid_dir / "api.log.3").write_bytes(b"mid-gen-2-already-shifted\n")
    worker_mid = mid_dir / "worker.log"
    worker_mid_bytes = b"worker-after-empty\n" * 10
    worker_mid.write_bytes(worker_mid_bytes)
    worker_mid.chmod(0o600)
    empty_tmp = mid_dir / ".tm-logrotate-worker.log.tmp"
    empty_tmp.write_bytes(b"")
    unrelated_tmp = mid_dir / ".tm-logrotate-other.log.tmp"
    unrelated_tmp.write_bytes(b"unrelated-keep\n")
    legacy_hex_tmp = mid_dir / ".tm-logrotate-api.log.111122223333.tmp"
    legacy_hex_tmp.write_bytes(b"legacy-hex-untouched\n")

    mid_summary = manager.rotate_launchd_logs(mid_dir, threshold_bytes=20, keep=3)
    assert mid_summary["rotated"] == ["api.log", "worker.log"]
    assert mid_summary["errors"] == []
    assert not mid_tmp.exists()
    assert not empty_tmp.exists()
    assert unrelated_tmp.read_bytes() == b"unrelated-keep\n"
    assert legacy_hex_tmp.read_bytes() == b"legacy-hex-untouched\n"
    assert (mid_dir / "api.log.1").read_bytes() == b"swapped-active-history\n" * 10
    assert (mid_dir / "api.log.2").read_bytes() == b"mid-gen-1\n"
    assert (mid_dir / "api.log.3").read_bytes() == b"mid-gen-2-already-shifted\n"
    assert worker_mid.read_bytes() == b""
    assert (mid_dir / "worker.log.1").read_bytes() == worker_mid_bytes

    blocked_dir = tmp_path / "blocked-converge"
    blocked_dir.mkdir()
    (blocked_dir / "api.log").write_bytes(b"")
    blocked_tmp = blocked_dir / ".tm-logrotate-api.log.tmp"
    blocked_tmp.write_bytes(b"must-never-delete\n")
    (blocked_dir / "api.log.3").symlink_to(tmp_path / "dangling-slot")
    blocked_summary = manager.rotate_launchd_logs(blocked_dir, threshold_bytes=20, keep=3)
    assert blocked_summary["rotated"] == []
    assert "api.log: slot .3 symlink" in blocked_summary["skipped"]
    assert blocked_tmp.read_bytes() == b"must-never-delete\n"


def test_recovery_and_rotation_never_enumerate_dir_and_use_constant_ops_with_thousands_of_unrelated_files(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    from contextlib import ExitStack
    from unittest.mock import patch

    def populate_unrelated(directory: Path, count: int) -> list[Path]:
        samples: list[Path] = []
        for idx in range(count):
            if idx % 200 == 0:
                p = directory / f".tm-logrotate-unrelated-{idx}.tmp"
                p.write_bytes(f"unrelated-tmp-{idx}\n".encode())
                samples.append(p)
            elif idx % 50 == 0:
                p = directory / f"archive-{idx}.gz"
                p.write_bytes(f"gz-{idx}\n".encode())
                samples.append(p)
            else:
                p = directory / f"unrelated-{idx:05d}.txt"
                p.touch()
                if idx < 5:
                    samples.append(p)
        return samples

    def measure_stop_window_ops(
        unrelated_count: int, *, mode: str
    ) -> tuple[dict[str, int], int, list[Path]]:
        case_dir = tmp_path / f"{mode}-{unrelated_count}"
        host = SimulatedHost(case_dir)
        host.log_dir.mkdir()

        active = host.log_dir / "api.log"
        if mode == "rotate":
            active.write_bytes(b"active-rotate-payload\n" * 10)
            active.chmod(0o600)
            for gen in (1, 2, 3):
                (host.log_dir / f"api.log.{gen}").write_bytes(f"gen-{gen}\n".encode())
        elif mode == "recover":
            active.write_bytes(b"")
            active.chmod(0o600)
            (host.log_dir / ".tm-logrotate-api.log.tmp").write_bytes(
                b"interrupted-swap-history\n" * 10
            )
            for gen in (1, 2, 3):
                (host.log_dir / f"api.log.{gen}").write_bytes(f"gen-{gen}\n".encode())
        else:
            raise AssertionError(f"unexpected mode: {mode}")

        samples = populate_unrelated(host.log_dir, unrelated_count)

        monkeypatch.setenv("TRADING_MAX_LOG_ROTATE_BYTES", "20")
        monkeypatch.setenv("TRADING_MAX_LOG_ROTATE_KEEP", "3")
        host.prepare_log_rotation()

        in_rotate_logs = False
        real_rotate_logs = host.rotate_logs

        def traced_rotate_logs() -> None:
            nonlocal in_rotate_logs
            in_rotate_logs = True
            try:
                real_rotate_logs()
            finally:
                in_rotate_logs = False

        monkeypatch.setattr(host, "rotate_logs", traced_rotate_logs)

        ops = (
            "stat",
            "lstat",
            "unlink",
            "rename",
            "open",
            "fstat",
            "fchmod",
            "close",
            "listdir",
            "scandir",
            "walk",
        )
        stop_counts: dict[str, int] = dict.fromkeys(ops, 0)
        rotate_counts: dict[str, int] = dict.fromkeys(ops, 0)
        swap_count = 0
        rotate_open_paths: list[str] = []

        def in_stop_window() -> bool:
            return "stop" in host.events and "start" not in host.events

        def make_counter(op: str, real_fn):
            def wrapper(*args, **kwargs):
                if in_stop_window():
                    stop_counts[op] += 1
                if in_rotate_logs:
                    rotate_counts[op] += 1
                    if op == "open" and kwargs.get("dir_fd") is None and args:
                        rotate_open_paths.append(str(args[0]))
                return real_fn(*args, **kwargs)

            return wrapper

        real_swap = manager._atomic_swap_in_dir

        def spy_swap(dir_fd: int, first_name: str, second_name: str) -> None:
            nonlocal swap_count
            if in_stop_window():
                swap_count += 1
            real_swap(dir_fd, first_name, second_name)

        with ExitStack() as stack:
            for op in ops:
                stack.enter_context(patch.object(os, op, wraps=make_counter(op, getattr(os, op))))
            stack.enter_context(patch.object(manager, "_atomic_swap_in_dir", side_effect=spy_swap))
            host.execute()

        assert host.running is True
        assert json.loads(host.record.read_text())["phase"] == "healthy"
        assert stop_counts["listdir"] == 0
        assert stop_counts["scandir"] == 0
        assert stop_counts["walk"] == 0
        assert stop_counts["lstat"] == 0
        assert rotate_counts["listdir"] == 0
        assert rotate_counts["scandir"] == 0
        assert rotate_counts["walk"] == 0
        assert rotate_counts["stat"] <= len(manager.KNOWN_LAUNCHD_LOGS) * (
            2 + manager.DEFAULT_LOG_ROTATE_KEEP
        )
        assert rotate_open_paths == [str(host.log_dir)]

        if mode == "rotate":
            assert active.read_bytes() == b""
            assert stat.S_IMODE(active.stat().st_mode) == 0o600
            assert (host.log_dir / "api.log.1").read_bytes() == b"active-rotate-payload\n" * 10
            assert (host.log_dir / "api.log.2").read_bytes() == b"gen-1\n"
            assert (host.log_dir / "api.log.3").read_bytes() == b"gen-2\n"
        else:
            assert active.read_bytes() == b""
            assert stat.S_IMODE(active.stat().st_mode) == 0o600
            assert not (host.log_dir / ".tm-logrotate-api.log.tmp").exists()
            assert (host.log_dir / "api.log.1").read_bytes() == b"interrupted-swap-history\n" * 10
            assert (host.log_dir / "api.log.2").read_bytes() == b"gen-1\n"
            assert (host.log_dir / "api.log.3").read_bytes() == b"gen-2\n"
        return {"stop": stop_counts, "rotate": rotate_counts}, swap_count, samples

    for mode in ("rotate", "recover"):
        empty_counts, empty_swaps, _ = measure_stop_window_ops(0, mode=mode)
        crowded_counts, crowded_swaps, crowded_samples = measure_stop_window_ops(4000, mode=mode)
        assert crowded_counts == empty_counts
        assert crowded_swaps == empty_swaps
        assert all(sample.exists() for sample in crowded_samples)

    direct_empty = tmp_path / "direct-0"
    direct_empty.mkdir()
    (direct_empty / "api.log").write_bytes(b"")
    (direct_empty / ".tm-logrotate-api.log.tmp").write_bytes(b"direct-recover\n" * 5)

    direct_crowded = tmp_path / "direct-4000"
    direct_crowded.mkdir()
    (direct_crowded / "api.log").write_bytes(b"")
    (direct_crowded / ".tm-logrotate-api.log.tmp").write_bytes(b"direct-recover\n" * 5)
    direct_samples = populate_unrelated(direct_crowded, 4000)

    def run_direct_counted(directory: Path) -> tuple[dict[str, int], dict[str, list[str]]]:
        op_names = (
            "stat",
            "lstat",
            "unlink",
            "rename",
            "open",
            "fstat",
            "close",
            "listdir",
            "scandir",
        )
        with ExitStack() as stack:
            spies = {
                op: stack.enter_context(patch.object(os, op, wraps=getattr(os, op)))
                for op in op_names
            }
            summary = manager.rotate_launchd_logs(directory, threshold_bytes=20, keep=3)
            return {op: spies[op].call_count for op in op_names}, summary

    counts_0, summary_0 = run_direct_counted(direct_empty)
    counts_4000, summary_4000 = run_direct_counted(direct_crowded)
    assert summary_0 == summary_4000 == {"rotated": ["api.log"], "skipped": [], "errors": []}
    assert counts_4000["listdir"] == 0
    assert counts_4000["scandir"] == 0
    assert counts_4000 == counts_0
    assert (direct_crowded / "api.log.1").read_bytes() == b"direct-recover\n" * 5
    assert all(sample.exists() for sample in direct_samples)

    sym_dir = tmp_path / "sym-temp"
    sym_dir.mkdir()
    sym_log = sym_dir / "api.log"
    sym_log.write_bytes(b"sym-active\n" * 10)
    sym_target = tmp_path / "outside-temp-target"
    sym_target.write_bytes(b"keep-target\n")
    (sym_dir / ".tm-logrotate-api.log.tmp").symlink_to(sym_target)
    with patch.object(os, "listdir", side_effect=AssertionError("must not listdir")):
        sym_summary = manager.rotate_launchd_logs(log_paths=(sym_log,), threshold_bytes=20, keep=3)
    assert sym_summary["rotated"] == []
    assert any("symlink" in item for item in sym_summary["skipped"])
    assert sym_target.read_bytes() == b"keep-target\n"
    assert sym_log.read_bytes() == b"sym-active\n" * 10

    long_dir = tmp_path / "long-name"
    long_dir.mkdir()
    long_name = "x" * 245 + ".log"
    long_log = long_dir / long_name
    long_log.write_bytes(b"")
    long_tmp_name = manager._staged_tmp_name(long_name, case_sensitive=sys.platform != "darwin")
    assert len(long_tmp_name.encode("utf-8")) <= 255
    assert long_tmp_name.startswith(".tm-logrotate-h")
    (long_dir / long_tmp_name).write_bytes(b"long-history\n" * 5)
    with patch.object(os, "listdir", side_effect=AssertionError("must not listdir")):
        long_summary = manager.rotate_launchd_logs(
            log_paths=(long_log,), threshold_bytes=20, keep=3
        )
    assert long_summary == {"rotated": [str(long_log)], "skipped": [], "errors": []}
    assert (long_dir / f"{long_name}.1").read_bytes() == b"long-history\n" * 5
    assert not (long_dir / long_tmp_name).exists()

    coll_dir = tmp_path / "staging-collision"
    coll_dir.mkdir()
    coll_active = coll_dir / "api.log"
    coll_active.write_bytes(b"coll-active\n" * 10)
    coll_other = coll_dir / ".tm-logrotate-api.log.tmp"
    coll_other.write_bytes(b"coll-staging-as-active\n" * 10)
    caplog.clear()
    with caplog.at_level("WARNING"):
        coll_summary = manager.rotate_launchd_logs(
            log_paths=(coll_active, coll_other), threshold_bytes=20, keep=3
        )
    assert coll_summary["rotated"] == []
    assert sorted(coll_summary["skipped"]) == sorted(
        [
            f"{coll_other}: staging path collision",
            f"{coll_active}: staging path collision",
        ]
    )
    assert coll_active.read_bytes() == b"coll-active\n" * 10
    assert coll_other.read_bytes() == b"coll-staging-as-active\n" * 10


def test_swap_eio_and_enotsup_with_full_retention_leave_all_generations_intact(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    import errno

    def setup_full_dir(name: str):
        d = tmp_path / name
        d.mkdir()
        active = d / "api.error.log"
        active_bytes = f"{name}-active\n".encode() * 30
        active.write_bytes(active_bytes)
        active.chmod(0o600)
        active_ino = active.stat().st_ino
        slots = {}
        for gen in (1, 2, 3):
            p = d / f"api.error.log.{gen}"
            payload = f"{name}-gen-{gen}\n".encode()
            p.write_bytes(payload)
            slots[gen] = (p, p.stat().st_ino, payload)
        return d, active, active_ino, active_bytes, slots

    def assert_all_intact(d, active, active_ino, active_bytes, slots) -> None:
        assert active.exists()
        assert active.stat().st_ino == active_ino
        assert stat.S_IMODE(active.stat().st_mode) == 0o600
        assert active.read_bytes() == active_bytes
        for gen, (slot_path, slot_ino, slot_payload) in slots.items():
            assert slot_path.exists(), f"generation .{gen} vanished"
            assert slot_path.stat().st_ino == slot_ino
            assert slot_path.read_bytes() == slot_payload

    d_cap, a_cap, ino_cap, bytes_cap, slots_cap = setup_full_dir("cap-unsupported")
    monkeypatch.setattr(manager, "_dir_supports_atomic_swap", lambda _fd: False)
    with caplog.at_level("WARNING"):
        s_cap = manager.rotate_launchd_logs(log_paths=(a_cap,), threshold_bytes=20, keep=3)
    assert s_cap["errors"] == []
    assert s_cap["skipped"] == [f"{a_cap}: atomic swap unsupported"]
    assert_all_intact(d_cap, a_cap, ino_cap, bytes_cap, slots_cap)
    assert not list(d_cap.glob(".tm-logrotate-*"))

    monkeypatch.undo()
    caplog.clear()
    d_enotsup, a_enotsup, ino_enotsup, bytes_enotsup, slots_enotsup = setup_full_dir("swap-enotsup")

    def raise_enotsup(_dir_fd: int, _first: str, _second: str) -> None:
        raise OSError(errno.ENOTSUP, "synthetic swap ENOTSUP")

    monkeypatch.setattr(manager, "_atomic_swap_in_dir", raise_enotsup)
    with caplog.at_level("WARNING"):
        s_enotsup = manager.rotate_launchd_logs(log_paths=(a_enotsup,), threshold_bytes=20, keep=3)
    assert s_enotsup["errors"] == []
    assert s_enotsup["skipped"] == [f"{a_enotsup}: atomic swap unsupported"]
    assert_all_intact(d_enotsup, a_enotsup, ino_enotsup, bytes_enotsup, slots_enotsup)
    assert not list(d_enotsup.glob(".tm-logrotate-*"))

    monkeypatch.undo()
    caplog.clear()
    d_eio, a_eio, ino_eio, bytes_eio, slots_eio = setup_full_dir("swap-eio")

    def raise_eio(_dir_fd: int, _first: str, _second: str) -> None:
        raise OSError(errno.EIO, "synthetic swap EIO")

    monkeypatch.setattr(manager, "_atomic_swap_in_dir", raise_eio)
    with caplog.at_level("WARNING"):
        s_eio = manager.rotate_launchd_logs(log_paths=(a_eio,), threshold_bytes=20, keep=3)
    assert s_eio["rotated"] == []
    assert s_eio["skipped"] == []
    assert len(s_eio["errors"]) == 1
    assert "synthetic swap EIO" in s_eio["errors"][0]
    assert_all_intact(d_eio, a_eio, ino_eio, bytes_eio, slots_eio)
    assert not list(d_eio.glob(".tm-logrotate-*"))

    monkeypatch.undo()
    caplog.clear()
    d_pers, a_pers, ino_pers, bytes_pers, slots_pers = setup_full_dir("persistent-eio")
    real_unlink = os.unlink

    def fail_unlink_in_dir(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None:
            raise OSError(errno.EIO, "synthetic persistent cleanup EIO")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(manager, "_atomic_swap_in_dir", raise_eio)
    monkeypatch.setattr(os, "unlink", fail_unlink_in_dir)
    s_pers = manager.rotate_launchd_logs(log_paths=(a_pers,), threshold_bytes=20, keep=3)
    assert s_pers["rotated"] == []
    assert len(s_pers["errors"]) == 1
    assert_all_intact(d_pers, a_pers, ino_pers, bytes_pers, slots_pers)

    monkeypatch.undo()
    s_pers_retry = manager.rotate_launchd_logs(log_paths=(a_pers,), threshold_bytes=20, keep=3)
    assert s_pers_retry["rotated"] == [str(a_pers)]
    assert s_pers_retry["errors"] == []
    assert not list(d_pers.glob(".tm-logrotate-*"))
    assert a_pers.read_bytes() == b""
    assert stat.S_IMODE(a_pers.stat().st_mode) == 0o600
    assert (d_pers / "api.error.log.1").stat().st_ino == ino_pers
    assert (d_pers / "api.error.log.1").read_bytes() == bytes_pers
    assert (d_pers / "api.error.log.2").read_bytes() == slots_pers[1][2]
    assert (d_pers / "api.error.log.3").read_bytes() == slots_pers[2][2]

    d_post, a_post, ino_post, bytes_post, slots_post = setup_full_dir("post-swap-shift-eio")
    real_rename = os.rename

    def fail_shift_2_to_3(src, dst, *args, **kwargs):
        if kwargs.get("src_dir_fd") is not None and str(src) == "api.error.log.2":
            raise OSError(errno.EIO, "synthetic post-swap shift EIO")
        return real_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", fail_shift_2_to_3)
    s_post = manager.rotate_launchd_logs(log_paths=(a_post,), threshold_bytes=20, keep=3)
    assert s_post["rotated"] == []
    assert len(s_post["errors"]) == 1
    assert "synthetic post-swap shift EIO" in s_post["errors"][0]
    assert a_post.read_bytes() == b""
    assert stat.S_IMODE(a_post.stat().st_mode) == 0o600
    leftover_post = list(d_post.glob(".tm-logrotate-api.error.log.*"))
    assert len(leftover_post) == 1
    assert leftover_post[0].stat().st_ino == ino_post
    assert leftover_post[0].read_bytes() == bytes_post
    assert (d_post / "api.error.log.1").read_bytes() == slots_post[1][2]
    assert (d_post / "api.error.log.2").read_bytes() == slots_post[2][2]

    monkeypatch.undo()
    s_post_retry = manager.rotate_launchd_logs(log_paths=(a_post,), threshold_bytes=20, keep=3)
    assert s_post_retry["rotated"] == [str(a_post)]
    assert s_post_retry["errors"] == []
    assert not list(d_post.glob(".tm-logrotate-*"))
    assert (d_post / "api.error.log.1").stat().st_ino == ino_post
    assert (d_post / "api.error.log.1").read_bytes() == bytes_post
    assert (d_post / "api.error.log.2").read_bytes() == slots_post[1][2]
    assert (d_post / "api.error.log.3").read_bytes() == slots_post[2][2]


def test_capture_configuration_rejects_symlinked_installed_plist_before_stop(
    tmp_path: Path, monkeypatch
) -> None:
    host = SimulatedHost(tmp_path / "sym-plist")
    external = tmp_path / "outside.plist"
    external.write_bytes(b"<plist/>")
    api_plist = host.agents / "com.engram.trading-max-api.plist"
    api_plist.unlink()
    api_plist.symlink_to(external)

    monkeypatch.setattr(
        host,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=""),
    )
    with pytest.raises(RuntimeError, match="symlink"):
        manager.Deployment.capture_configuration(host)
    assert "stop" not in host.events


def test_secrets_permissions_and_symlink_safety(tmp_path: Path) -> None:
    import stat

    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(mode=0o755)
    subdir = secrets_dir / "nested"
    subdir.mkdir(mode=0o750)
    normal = secrets_dir / "api.env"
    normal.write_text("KEY=value\n", encoding="utf-8")
    normal.chmod(0o644)
    readonly = secrets_dir / "trading_max.env"
    readonly.write_text("READONLY=1\n", encoding="utf-8")
    readonly.chmod(0o400)
    locked = secrets_dir / "locked.key"
    locked.write_text("SECRET=0000\n", encoding="utf-8")
    locked.chmod(0o000)

    external = tmp_path / "external-secret"
    external.write_text("EXTERNAL=keep\n", encoding="utf-8")
    external.chmod(0o644)
    (secrets_dir / "link-secret").symlink_to(external)

    try:
        manager.tighten_secrets_permissions(secrets_dir)
        assert stat.S_IMODE(secrets_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(subdir.stat().st_mode) == 0o700
        assert stat.S_IMODE(normal.stat().st_mode) == 0o600
        assert stat.S_IMODE(readonly.stat().st_mode) == 0o400
        assert stat.S_IMODE(locked.stat().st_mode) == 0o000
        assert stat.S_IMODE(external.stat().st_mode) == 0o644
    finally:
        locked.chmod(0o600)


def test_tighten_secrets_permissions_is_best_effort_on_0000_subdirs_and_errors(
    tmp_path: Path, caplog
) -> None:
    import stat

    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(mode=0o755)
    untraversable = secrets_dir / "sealed-subdir"
    untraversable.mkdir(mode=0o700)
    nested_file = untraversable / "inside.key"
    nested_file.write_text("INSIDE=1\n", encoding="utf-8")
    nested_file.chmod(0o644)
    untraversable.chmod(0o000)

    sibling_env = secrets_dir / "sibling.env"
    sibling_env.write_text("SIBLING=1\n", encoding="utf-8")
    sibling_env.chmod(0o644)

    symlinked_root = tmp_path / "symlink-secrets"
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    symlinked_root.symlink_to(outside)

    try:
        with caplog.at_level("WARNING"):
            manager.tighten_secrets_permissions(secrets_dir)
        assert stat.S_IMODE(secrets_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(sibling_env.stat().st_mode) == 0o600
        assert stat.S_IMODE(untraversable.stat().st_mode) == 0o000
        assert "skipping a private subdirectory: EACCES" in caplog.text
        assert "sealed-subdir" not in caplog.text

        caplog.clear()
        with caplog.at_level("WARNING"):
            manager.tighten_secrets_permissions(symlinked_root)
        assert stat.S_IMODE(outside.stat().st_mode) == 0o755
        assert "skipping private directory permission tightening" in caplog.text
    finally:
        untraversable.chmod(0o700)


def test_deploy_validates_sensitive_paths_before_stop_and_preserves_0400_env(
    tmp_path: Path, monkeypatch
) -> None:
    import stat

    bad_dir = tmp_path / "unreadable"
    host_bad = SimulatedHost(bad_dir)
    host_bad.env_file.chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            host_bad.execute()
        assert host_bad.running
        assert "stop" not in host_bad.events
        assert json.loads(host_bad.record.read_text())["phase"] == "failed-before-cutover"
    finally:
        host_bad.env_file.chmod(0o600)

    sym_dir = tmp_path / "symlinked"
    external = tmp_path / "outside.env"
    external.write_text("OUTSIDE=untouched\n", encoding="utf-8")
    external.chmod(0o644)
    host_sym = SimulatedHost(sym_dir)
    host_sym.env_file.unlink()
    host_sym.env_file.symlink_to(external)
    with pytest.raises(RuntimeError, match="symlink"):
        host_sym.execute()
    assert host_sym.running
    assert "stop" not in host_sym.events
    assert external.read_text(encoding="utf-8") == "OUTSIDE=untouched\n"
    assert stat.S_IMODE(external.stat().st_mode) == 0o644

    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    host_sym_dir = SimulatedHost(tmp_path / "symlinked-secrets-dir")

    shutil.rmtree(host_sym_dir.state / "secrets")
    (host_sym_dir.state / "secrets").symlink_to(outside_dir)
    with pytest.raises(RuntimeError, match="symlink"):
        host_sym_dir.execute()
    assert host_sym_dir.running
    assert "stop" not in host_sym_dir.events
    assert not any(outside_dir.iterdir())

    outside_backups_dir = tmp_path / "outside-backups-dir"
    outside_backups_dir.mkdir()
    host_sym_backups = SimulatedHost(tmp_path / "symlinked-backups-dir")
    (host_sym_backups.state / "secrets/deployment-backups").symlink_to(outside_backups_dir)
    with pytest.raises(RuntimeError, match="symlink"):
        host_sym_backups.execute()
    assert host_sym_backups.running
    assert "stop" not in host_sym_backups.events
    assert not any(outside_backups_dir.iterdir())

    ok_dir = tmp_path / "ok-0400"
    host_ok = SimulatedHost(ok_dir)
    (host_ok.state / "secrets").chmod(0o755)
    host_ok.env_file.write_text(
        "TRADING_MAX_API_TOKEN=synthetic-token\nTRADING_MAX_LLM_MODEL=custom-0400\n",
        encoding="utf-8",
    )
    host_ok.env_file.chmod(0o400)
    sibling_0000 = host_ok.state / "secrets/unrelated-0000"
    sibling_0000.write_text("sealed\n", encoding="utf-8")
    sibling_0000.chmod(0o000)
    for svc in manager.SERVICES:
        plist = host_ok.agents / f"com.engram.trading-max-{svc}.plist"
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_bytes(b"<plist/>")

    def real_capture():
        host_ok.events.append("capture")
        original_run = host_ok.run
        monkeypatch.setattr(
            host_ok,
            "run",
            lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=""),
        )
        try:
            manager.Deployment.capture_configuration(host_ok)
        finally:
            monkeypatch.setattr(host_ok, "run", original_run)

    def real_configure():
        host_ok.events.append("configure")
        script_spec = importlib.util.spec_from_file_location(
            "configure_host_real", SCRIPT.parent / "configure-host.py"
        )
        assert script_spec and script_spec.loader
        cfg_mod = importlib.util.module_from_spec(script_spec)
        script_spec.loader.exec_module(cfg_mod)
        monkeypatch.setattr(cfg_mod, "STATE_ROOT", host_ok.state)
        monkeypatch.setattr(cfg_mod, "ENV_PATH", host_ok.env_file)
        monkeypatch.setattr(sys, "argv", ["configure-host.py", "--preserve-credentials"])
        assert cfg_mod.main() == 0

    host_ok.capture_configuration = real_capture
    host_ok.configure = real_configure
    try:
        host_ok.execute()
        assert stat.S_IMODE((host_ok.state / "secrets").stat().st_mode) == 0o700
        assert stat.S_IMODE(host_ok.env_file.stat().st_mode) == 0o400
        assert stat.S_IMODE((host_ok.private / "previous.env").stat().st_mode) == 0o400
        assert stat.S_IMODE(sibling_0000.stat().st_mode) == 0o000
        assert "TRADING_MAX_LLM_MODEL=custom-0400" in host_ok.env_file.read_text(encoding="utf-8")

        host_ok.rollback()
        assert stat.S_IMODE(host_ok.env_file.stat().st_mode) == 0o400
        assert stat.S_IMODE(sibling_0000.stat().st_mode) == 0o000
    finally:
        sibling_0000.chmod(0o600)


def test_0000_secrets_subdirectory_does_not_fail_deploy_or_rollback_and_runs_before_stop(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    import stat

    host = SimulatedHost(tmp_path / "subdir-0000")
    secrets_dir = host.state / "secrets"
    secrets_dir.chmod(0o755)
    host.env_file.write_text(
        "TRADING_MAX_API_TOKEN=synthetic-token\nTRADING_MAX_LLM_MODEL=before-0400\n",
        encoding="utf-8",
    )
    host.env_file.chmod(0o400)
    sibling_loose = secrets_dir / "extra.key"
    sibling_loose.write_text("EXTRA=1\n", encoding="utf-8")
    sibling_loose.chmod(0o644)
    untraversable = secrets_dir / "untraversable-subdir"
    untraversable.mkdir(mode=0o000)

    for svc in manager.SERVICES:
        plist = host.agents / f"com.engram.trading-max-{svc}.plist"
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_bytes(b"<plist/>")

    def real_capture():
        host.events.append("capture")
        original_run = host.run
        monkeypatch.setattr(
            host,
            "run",
            lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=""),
        )
        try:
            manager.Deployment.capture_configuration(host)
        finally:
            monkeypatch.setattr(host, "run", original_run)

    def traced_tighten():
        host.events.append("tighten-secrets")
        manager.Deployment.tighten_secrets(host)

    def real_configure():
        host.events.append("configure")
        script_spec = importlib.util.spec_from_file_location(
            "configure_host_0000", SCRIPT.parent / "configure-host.py"
        )
        assert script_spec and script_spec.loader
        cfg_mod = importlib.util.module_from_spec(script_spec)
        script_spec.loader.exec_module(cfg_mod)
        monkeypatch.setattr(cfg_mod, "STATE_ROOT", host.state)
        monkeypatch.setattr(cfg_mod, "ENV_PATH", host.env_file)
        monkeypatch.setattr(sys, "argv", ["configure-host.py", "--preserve-credentials"])
        assert cfg_mod.main() == 0

    host.capture_configuration = real_capture
    host.tighten_secrets = traced_tighten
    host.configure = real_configure

    try:
        with caplog.at_level("WARNING"):
            host.execute()
        assert host.running
        assert json.loads(host.record.read_text())["phase"] == "healthy"
        assert stat.S_IMODE(secrets_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(sibling_loose.stat().st_mode) == 0o600
        assert stat.S_IMODE(host.env_file.stat().st_mode) == 0o400
        assert stat.S_IMODE(untraversable.stat().st_mode) == 0o000
        assert "skipping a private subdirectory: EACCES" in caplog.text
        assert "untraversable-subdir" not in caplog.text
        assert host.events.index("tighten-secrets") < host.events.index("stop")
        assert not (
            host.events.index("stop")
            < host.events.index("tighten-secrets")
            < host.events.index("start")
        )

        fail_host = SimulatedHost(tmp_path / "subdir-0000-rollback", failure="smoke")
        fail_secrets = fail_host.state / "secrets"
        fail_host.env_file.write_text(
            "TRADING_MAX_API_TOKEN=synthetic-token\nTRADING_MAX_LLM_MODEL=before-0400\n",
            encoding="utf-8",
        )
        fail_host.env_file.chmod(0o400)
        fail_subdir = fail_secrets / "untraversable-subdir"
        fail_subdir.mkdir(mode=0o000)
        for svc in manager.SERVICES:
            plist = fail_host.agents / f"com.engram.trading-max-{svc}.plist"
            plist.parent.mkdir(parents=True, exist_ok=True)
            plist.write_bytes(b"<plist/>")

        def fail_capture():
            fail_host.events.append("capture")
            original_run = fail_host.run
            monkeypatch.setattr(
                fail_host,
                "run",
                lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=""),
            )
            try:
                manager.Deployment.capture_configuration(fail_host)
            finally:
                monkeypatch.setattr(fail_host, "run", original_run)

        def fail_tighten():
            fail_host.events.append("tighten-secrets")
            manager.Deployment.tighten_secrets(fail_host)

        def fail_configure():
            fail_host.events.append("configure")
            script_spec = importlib.util.spec_from_file_location(
                "configure_host_0000_rb", SCRIPT.parent / "configure-host.py"
            )
            assert script_spec and script_spec.loader
            cfg_mod = importlib.util.module_from_spec(script_spec)
            script_spec.loader.exec_module(cfg_mod)
            monkeypatch.setattr(cfg_mod, "STATE_ROOT", fail_host.state)
            monkeypatch.setattr(cfg_mod, "ENV_PATH", fail_host.env_file)
            monkeypatch.setattr(sys, "argv", ["configure-host.py", "--preserve-credentials"])
            assert cfg_mod.main() == 0

        fail_host.capture_configuration = fail_capture
        fail_host.tighten_secrets = fail_tighten
        fail_host.configure = fail_configure
        try:
            with pytest.raises(RuntimeError, match="simulated smoke"):
                fail_host.execute()
            assert fail_host.running
            assert json.loads(fail_host.record.read_text())["phase"] == "rolled-back"
            assert stat.S_IMODE(fail_host.env_file.stat().st_mode) == 0o400
            assert stat.S_IMODE(fail_subdir.stat().st_mode) == 0o000
            rb_stop_idx = len(fail_host.events) - 1 - fail_host.events[::-1].index("stop")
            rb_start_idx = fail_host.events.index("restore-services")
            tighten_indices = [i for i, e in enumerate(fail_host.events) if e == "tighten-secrets"]
            assert all(not (rb_stop_idx < idx < rb_start_idx) for idx in tighten_indices)
        finally:
            fail_subdir.chmod(0o700)
    finally:
        untraversable.chmod(0o700)


def test_rollback_succeeds_when_secrets_root_fchmod_returns_eperm_and_never_retries_after_stop(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    import errno
    import os
    import stat

    host = SimulatedHost(tmp_path / "chmod-error")
    host.execute()
    secrets_dir = host.state / "secrets"
    secrets_dir.chmod(0o755)
    (host.private / "previous.env").chmod(0o400)
    host.agents.mkdir(exist_ok=True)
    for svc in manager.SERVICES:
        (host.private / f"com.engram.trading-max-{svc}.plist").write_bytes(b"<plist/>")

    def real_restore_start(*, restore: bool = False) -> None:
        assert restore is True
        monkeypatch.setattr(
            host,
            "run",
            lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=""),
        )
        manager.Deployment.start(host, restore=True)
        host.running = True
        host.events.append("restore-services")

    host.start = real_restore_start

    root_inode = secrets_dir.stat().st_ino
    real_fchmod = os.fchmod
    root_fchmod_events: list[int] = []

    def fail_root_fchmod(fd: int, mode: int) -> None:
        if os.fstat(fd).st_ino == root_inode:
            root_fchmod_events.append(len(host.events))
            raise OSError(errno.EPERM, "synthetic denial of directory-mode changes only")
        real_fchmod(fd, mode)

    monkeypatch.setattr(os, "fchmod", fail_root_fchmod)
    with caplog.at_level("WARNING"):
        host.rollback()

    assert host.running is True
    assert "restore-services" in host.events
    assert json.loads(host.record.read_text())["phase"] == "rolled-back"
    assert stat.S_IMODE(host.env_file.stat().st_mode) == 0o400
    assert "unable to tighten a private directory: EPERM" in caplog.text
    assert len(root_fchmod_events) == 1
    stop_idx = len(host.events) - 1 - host.events[::-1].index("stop")
    assert all(idx <= stop_idx for idx in root_fchmod_events)


def test_cutover_failure_with_secrets_root_eperm_recovers_and_creates_new_dirs_with_0700(
    tmp_path: Path, monkeypatch
) -> None:
    import errno
    import os
    import stat

    host = SimulatedHost(tmp_path / "cutover-eperm", failure="migrate")
    secrets_dir = host.state / "secrets"
    secrets_dir.chmod(0o755)
    host.env_file.write_text(
        "TRADING_MAX_API_TOKEN=synthetic-token\nTRADING_MAX_LLM_MODEL=before-0400\n",
        encoding="utf-8",
    )
    host.env_file.chmod(0o400)
    for svc in manager.SERVICES:
        plist = host.agents / f"com.engram.trading-max-{svc}.plist"
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_bytes(b"<plist/>")

    def real_capture() -> None:
        host.events.append("capture")
        original_run = host.run
        monkeypatch.setattr(
            host,
            "run",
            lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=""),
        )
        try:
            manager.Deployment.capture_configuration(host)
        finally:
            monkeypatch.setattr(host, "run", original_run)

    def real_configure() -> None:
        host.events.append("configure")
        script_spec = importlib.util.spec_from_file_location(
            "configure_host_eperm", SCRIPT.parent / "configure-host.py"
        )
        assert script_spec and script_spec.loader
        cfg_mod = importlib.util.module_from_spec(script_spec)
        script_spec.loader.exec_module(cfg_mod)
        monkeypatch.setattr(cfg_mod, "STATE_ROOT", host.state)
        monkeypatch.setattr(cfg_mod, "ENV_PATH", host.env_file)
        monkeypatch.setattr(sys, "argv", ["configure-host.py", "--preserve-credentials"])
        assert cfg_mod.main() == 0

    host.capture_configuration = real_capture
    host.configure = real_configure
    root_inode = secrets_dir.stat().st_ino
    real_fchmod = os.fchmod
    root_fchmod_events: list[int] = []

    def fail_root_fchmod(fd: int, mode: int) -> None:
        if os.fstat(fd).st_ino == root_inode:
            root_fchmod_events.append(len(host.events))
            raise OSError(errno.EPERM, "synthetic denial of directory-mode changes only")
        real_fchmod(fd, mode)

    monkeypatch.setattr(os, "fchmod", fail_root_fchmod)
    with pytest.raises(RuntimeError, match="simulated migrate"):
        host.execute()

    assert host.running is True
    assert "restore-services" in host.events
    assert json.loads(host.record.read_text())["phase"] == "rolled-back"
    assert stat.S_IMODE(host.env_file.stat().st_mode) == 0o400
    assert "TRADING_MAX_LLM_MODEL=before-0400" in host.env_file.read_text(encoding="utf-8")
    stop_idx = host.events.index("stop")
    rollback_stop_idx = len(host.events) - 1 - host.events[::-1].index("stop")
    assert sum(1 for idx in root_fchmod_events if idx <= stop_idx) == 1
    assert all(idx <= rollback_stop_idx for idx in root_fchmod_events)

    created_dir = tmp_path / "fresh" / "secrets"
    fd = manager._open_or_create_dir_nofollow(created_dir, mode=0o700, uid=os.geteuid())
    os.close(fd)
    assert stat.S_IMODE(created_dir.stat().st_mode) == 0o700


def _run_synthetic_git(*args: str, cwd: Path) -> None:
    git = shutil.which("git")
    assert git is not None
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.pop("XDG_CONFIG_HOME", None)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_ATTR_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    subprocess.run(
        [
            git,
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
            *args,
        ],
        cwd=cwd,
        env=env,
        check=True,
    )


def _create_git_release_template(root: Path) -> Path:
    template = root / "_git_template"
    template.mkdir(parents=True, exist_ok=True)
    _run_synthetic_git("init", "-q", cwd=template)
    _run_synthetic_git("config", "user.email", "ci@example.invalid", cwd=template)
    _run_synthetic_git("config", "user.name", "CI", cwd=template)
    (template / "README.md").write_text("synthetic release\n", encoding="utf-8")
    _run_synthetic_git("add", "README.md", cwd=template)
    _run_synthetic_git("commit", "-q", "-m", "init", cwd=template)
    return template


def _make_release(
    releases: Path,
    template: Path,
    name: str,
    timestamp: float,
    *,
    dirty_tracked: bool = False,
    untracked: bool = False,
    with_git: bool = True,
) -> Path:
    destination = releases / name
    if with_git:
        shutil.copytree(template, destination)
    else:
        destination.mkdir(parents=True)
        (destination / "README.md").write_text("non-git\n", encoding="utf-8")
    if dirty_tracked:
        (destination / "README.md").write_text("local edit\n", encoding="utf-8")
    if untracked:
        (destination / "scratch.txt").write_text("untracked\n", encoding="utf-8")
    os.utime(destination, (timestamp, timestamp))
    return destination


def _release_name(index: int, *, previous: bool = False) -> str:
    prefix = "previous-" if previous else ""
    return f"{prefix}{index:012x}-rel{index:05d}"


def test_shutil_rmtree_avoids_symlink_attacks_and_preserves_inner_symlink_target(
    tmp_path: Path,
) -> None:
    if sys.platform == "darwin":
        assert shutil.rmtree.avoids_symlink_attacks is True
    assert shutil.rmtree.avoids_symlink_attacks is True
    template = _create_git_release_template(tmp_path)
    service = tmp_path / "service"
    releases = service / "releases"
    releases.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_text("precious\n", encoding="utf-8")
    base_time = 1_700_000_000
    dirs = [
        _make_release(releases, template, _release_name(i), base_time + i * 60) for i in range(12)
    ]
    inner_link = dirs[0] / ".venv"
    inner_link.symlink_to(outside, target_is_directory=True)
    (dirs[0] / ".gitignore").write_text(".venv\n", encoding="utf-8")
    _run_synthetic_git("add", ".gitignore", cwd=dirs[0])
    _run_synthetic_git("commit", "-q", "-m", "ignore venv", cwd=dirs[0])
    os.utime(dirs[0], (base_time, base_time))
    app = service / "app"
    app.symlink_to(dirs[-1])

    summary = manager.cleanup_old_releases(releases, app=app, rollback_target=dirs[-2])

    assert summary == {"deleted": 2, "skipped": 0, "errors": 0, "deferred": 0}
    assert not dirs[0].exists()
    assert sentinel.read_text(encoding="utf-8") == "precious\n"


def test_release_cleanup_normal_deletes_oldest_stages_to_trash_and_keeps_newest_ten(
    tmp_path: Path, monkeypatch
) -> None:
    template = _create_git_release_template(tmp_path)
    service = tmp_path / "service"
    releases = service / "releases"
    releases.mkdir(parents=True)
    base_time = 1_700_000_000
    dirs = [
        _make_release(releases, template, _release_name(i, previous=(i == 0)), base_time + i * 60)
        for i in range(14)
    ]
    unrelated_dir = releases / "manual-notes"
    unrelated_dir.mkdir()
    unrelated_file = releases / "notes.txt"
    unrelated_file.write_text("leave me\n", encoding="utf-8")
    app = service / "app"
    app.symlink_to(dirs[-1])

    removed_names: list[str] = []
    real_remove = manager._remove_trash_dir

    def spy_remove(path: Path, timeout: float) -> str:
        removed_names.append(Path(path).name)
        return real_remove(path, timeout)

    monkeypatch.setattr(manager, "_remove_trash_dir", spy_remove)
    summary = manager.cleanup_old_releases(releases, app=app, rollback_target=dirs[-2])

    assert summary == {"deleted": 4, "skipped": 0, "errors": 0, "deferred": 0}
    assert removed_names == [f".trash-{dirs[i].name}" for i in range(4)]
    assert all(not dirs[i].exists() for i in range(4))
    assert all(dirs[i].is_dir() for i in range(4, 14))
    assert unrelated_dir.is_dir()
    assert unrelated_file.is_file()


@pytest.mark.parametrize("count", [0, 5, 10])
def test_release_cleanup_deletes_nothing_when_ten_or_fewer_releases(
    tmp_path: Path, count: int
) -> None:
    template = _create_git_release_template(tmp_path)
    service = tmp_path / "service"
    releases = service / "releases"
    releases.mkdir(parents=True)
    base_time = 1_700_000_000
    dirs = [
        _make_release(releases, template, _release_name(i), base_time + i * 60)
        for i in range(count)
    ]
    app = service / "app"
    if dirs:
        app.symlink_to(dirs[-1])
    else:
        app.mkdir()

    summary = manager.cleanup_old_releases(
        releases,
        app=app,
        rollback_target=dirs[-2] if len(dirs) >= 2 else None,
    )

    assert summary == {"deleted": 0, "skipped": 0, "errors": 0, "deferred": 0}
    assert all(path.is_dir() for path in dirs)


def test_release_cleanup_protects_older_active_and_rollback_directories(tmp_path: Path) -> None:
    template = _create_git_release_template(tmp_path)
    service = tmp_path / "service"
    releases = service / "releases"
    releases.mkdir(parents=True)
    base_time = 1_700_000_000
    dirs = [
        _make_release(releases, template, _release_name(i), base_time + i * 60) for i in range(14)
    ]
    app = service / "app"
    app.symlink_to(dirs[1])

    summary = manager.cleanup_old_releases(releases, app=app, rollback_target=dirs[0])

    assert summary == {"deleted": 2, "skipped": 0, "errors": 0, "deferred": 0}
    assert dirs[0].is_dir()
    assert dirs[1].is_dir()
    assert not dirs[2].exists()
    assert not dirs[3].exists()
    assert all(dirs[i].is_dir() for i in range(4, 14))


def test_release_cleanup_never_deletes_symlinks_in_releases_or_trash(tmp_path: Path) -> None:
    template = _create_git_release_template(tmp_path)
    service = tmp_path / "service"
    releases = service / "releases"
    releases.mkdir(parents=True)
    outside_rel = tmp_path / "outside-release"
    outside_rel.mkdir()
    (outside_rel / "keep.txt").write_text("release target\n", encoding="utf-8")
    outside_trash = tmp_path / "outside-trash"
    outside_trash.mkdir()
    (outside_trash / "keep.txt").write_text("trash target\n", encoding="utf-8")
    base_time = 1_700_000_000
    dirs = [
        _make_release(releases, template, _release_name(i), base_time + i * 60) for i in range(12)
    ]
    release_link = releases / _release_name(99)
    release_link.symlink_to(outside_rel, target_is_directory=True)
    trash_link = releases / f".trash-{_release_name(98)}"
    trash_link.symlink_to(outside_trash, target_is_directory=True)
    app = service / "app"
    app.symlink_to(dirs[-1])

    summary = manager.cleanup_old_releases(releases, app=app, rollback_target=dirs[-2])

    assert summary == {"deleted": 2, "skipped": 0, "errors": 0, "deferred": 0}
    assert release_link.is_symlink()
    assert trash_link.is_symlink()
    assert (outside_rel / "keep.txt").read_text(encoding="utf-8") == "release target\n"
    assert (outside_trash / "keep.txt").read_text(encoding="utf-8") == "trash target\n"


def test_release_cleanup_skips_dirty_or_non_git_directories_with_warning(
    tmp_path: Path, caplog
) -> None:
    template = _create_git_release_template(tmp_path)
    service = tmp_path / "service"
    releases = service / "releases"
    releases.mkdir(parents=True)
    base_time = 1_700_000_000
    dirs = [
        _make_release(releases, template, _release_name(0), base_time, dirty_tracked=True),
        _make_release(releases, template, _release_name(1), base_time + 60, untracked=True),
        _make_release(releases, template, _release_name(2), base_time + 120, with_git=False),
        *[
            _make_release(releases, template, _release_name(i), base_time + i * 60)
            for i in range(3, 14)
        ],
    ]
    app = service / "app"
    app.symlink_to(dirs[-1])

    with caplog.at_level("WARNING"):
        summary = manager.cleanup_old_releases(releases, app=app, rollback_target=dirs[-2])

    assert summary == {"deleted": 1, "skipped": 3, "errors": 0, "deferred": 0}
    assert dirs[0].is_dir()
    assert dirs[1].is_dir()
    assert dirs[2].is_dir()
    assert not dirs[3].exists()
    for skipped_dir in dirs[:3]:
        assert skipped_dir.name in caplog.text


def test_release_cleanup_resumes_existing_trash_directories_first(
    tmp_path: Path, monkeypatch
) -> None:
    template = _create_git_release_template(tmp_path)
    service = tmp_path / "service"
    releases = service / "releases"
    releases.mkdir(parents=True)
    base_time = 1_700_000_000
    dirs = [
        _make_release(releases, template, _release_name(i), base_time + i * 60) for i in range(12)
    ]
    trash_a = releases / ".trash-0000000000aa-old00001"
    trash_b = releases / ".trash-0000000000bb-old00002"
    trash_a.mkdir()
    (trash_a / "partial").write_text("leftover\n", encoding="utf-8")
    trash_b.mkdir()
    trash_file = releases / ".trash-file"
    trash_file.write_text("not a dir\n", encoding="utf-8")
    app = service / "app"
    app.symlink_to(dirs[-1])

    order: list[str] = []
    real_remove = manager._remove_trash_dir

    def spy_remove(path: Path, timeout: float) -> str:
        order.append(Path(path).name)
        return real_remove(path, timeout)

    monkeypatch.setattr(manager, "_remove_trash_dir", spy_remove)
    first = manager.cleanup_old_releases(releases, app=app, rollback_target=dirs[-2], max_delete=3)

    assert first == {"deleted": 3, "skipped": 0, "errors": 0, "deferred": 1}
    assert order == [trash_a.name, trash_b.name, f".trash-{dirs[0].name}"]
    assert not trash_a.exists()
    assert not trash_b.exists()
    assert not dirs[0].exists()
    assert dirs[1].is_dir()
    assert trash_file.is_file()

    second = manager.cleanup_old_releases(releases, app=app, rollback_target=dirs[-2], max_delete=3)
    assert second == {"deleted": 1, "skipped": 0, "errors": 0, "deferred": 0}
    assert not dirs[1].exists()


def test_release_cleanup_respects_env_max_delete_and_time_budget(
    tmp_path: Path, monkeypatch
) -> None:
    template = _create_git_release_template(tmp_path)
    host = SimulatedHost(tmp_path / "env-limit")
    base_time = 1_700_000_000
    old_dirs = [
        _make_release(host.releases, template, _release_name(i), base_time + i * 60)
        for i in range(13)
    ]
    monkeypatch.setenv("TRADING_MAX_RELEASE_CLEANUP_MAX_DELETE", "2")
    host.execute()

    assert not old_dirs[0].exists()
    assert not old_dirs[1].exists()
    assert all(path.is_dir() for path in old_dirs[2:])
    assert host.candidate.is_dir()
    assert host.previous.is_dir()

    service = tmp_path / "time-limit"
    releases = service / "releases"
    releases.mkdir(parents=True)
    timed_dirs = [
        _make_release(releases, template, _release_name(i), base_time + i * 60) for i in range(15)
    ]
    app = service / "app"
    app.symlink_to(timed_dirs[-1])
    clock = [100.0]
    seen_timeouts: list[float] = []
    real_remove = manager._remove_trash_dir

    def slow_remove(path: Path, timeout: float) -> str:
        seen_timeouts.append(timeout)
        if timeout < 35.0:
            clock[0] += timeout
            return "timeout"
        outcome = real_remove(path, timeout)
        clock[0] += 35.0
        return outcome

    monkeypatch.setattr(manager.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(manager, "_remove_trash_dir", slow_remove)
    summary = manager.cleanup_old_releases(
        releases, app=app, rollback_target=timed_dirs[-2], budget_seconds=60
    )

    assert summary == {"deleted": 1, "skipped": 0, "errors": 0, "deferred": 4}
    assert seen_timeouts == [60.0, 25.0]
    assert not timed_dirs[0].exists()
    assert (releases / f".trash-{timed_dirs[1].name}").is_dir()
    assert all(path.is_dir() for path in timed_dirs[2:])


def test_deploy_cleanup_failures_only_warn_and_never_rollback_or_fail_deploy(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    template = _create_git_release_template(tmp_path)
    base_time = 1_700_000_000

    host = SimulatedHost(tmp_path / "rmtree-error")
    old_dirs = [
        _make_release(host.releases, template, _release_name(i), base_time + i * 60)
        for i in range(11)
    ]
    real_remove = manager._remove_trash_dir

    def fail_first_remove(path: Path, timeout: float) -> str:
        if Path(path).name == f".trash-{old_dirs[0].name}":
            manager.LOGGER.warning(
                "failed to remove staged release %s: synthetic removal denial", Path(path).name
            )
            return "error"
        return real_remove(path, timeout)

    monkeypatch.setattr(manager, "_remove_trash_dir", fail_first_remove)
    cleanup_observations: list[tuple[str, bool, bool]] = []
    real_cleanup = host.cleanup_old_releases

    def observe_cleanup() -> dict[str, int]:
        phase = json.loads(host.record.read_text())["phase"]
        cleanup_observations.append((phase, "health" in host.events, "smoke" in host.events))
        return real_cleanup()

    host.cleanup_old_releases = observe_cleanup
    with caplog.at_level("WARNING"):
        host.execute()

    assert cleanup_observations == [("healthy", True, True)]
    assert json.loads(host.record.read_text())["phase"] == "healthy"
    assert host.app.resolve() == host.candidate
    assert "restore-services" not in host.events
    assert (host.releases / f".trash-{old_dirs[0].name}").is_dir()
    assert not old_dirs[1].exists()
    assert "synthetic removal denial" in caplog.text

    boom_host = SimulatedHost(tmp_path / "unexpected-error")
    monkeypatch.setattr(
        boom_host,
        "cleanup_old_releases",
        lambda: (_ for _ in ()).throw(RuntimeError("unexpected cleanup crash")),
    )
    caplog.clear()
    with caplog.at_level("WARNING"):
        boom_host.execute()

    assert json.loads(boom_host.record.read_text())["phase"] == "healthy"
    assert boom_host.app.resolve() == boom_host.candidate
    assert "restore-services" not in boom_host.events
    assert "unexpected cleanup crash" in caplog.text

    failed_host = SimulatedHost(tmp_path / "failed-deploy", failure="smoke")
    untouched = [
        _make_release(failed_host.releases, template, _release_name(i), base_time + i * 60)
        for i in range(12)
    ]
    with pytest.raises(RuntimeError, match="simulated smoke"):
        failed_host.execute()
    assert all(path.is_dir() for path in untouched)


def test_main_holds_deployment_lock_during_release_cleanup(tmp_path: Path, monkeypatch) -> None:
    host = SimulatedHost(tmp_path)
    lock_held: list[bool] = []
    real_cleanup = host.cleanup_old_releases

    def probe_lock() -> dict[str, int]:
        with (host.service / ".deployment.lock").open("a") as probe:
            try:
                manager.fcntl.flock(probe, manager.fcntl.LOCK_EX | manager.fcntl.LOCK_NB)
                lock_held.append(False)
            except BlockingIOError:
                lock_held.append(True)
        return real_cleanup()

    host.cleanup_old_releases = probe_lock
    monkeypatch.setattr(manager, "Deployment", lambda *_args, **_kwargs: host)
    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(host.service))
    monkeypatch.setenv("TRADING_MAX_APP_ROOT", str(host.app))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(host.state))
    monkeypatch.setattr(sys, "argv", ["release-manager.py", "a" * 40])
    assert manager.main() == 0
    assert lock_held == [True]
    assert json.loads(host.record.read_text())["phase"] == "healthy"


def test_recover_rejects_non_rollback_and_missing_targets_before_stopping_services(
    tmp_path: Path, monkeypatch
) -> None:
    service = tmp_path / "service"
    releases = service / "releases"
    deployments = service / "deployments"
    state = tmp_path / "state"
    releases.mkdir(parents=True)
    deployments.mkdir(parents=True)
    (state / "secrets/deployment-backups").mkdir(parents=True)

    r0 = releases / _release_name(0)
    r1 = releases / _release_name(1)
    r2 = releases / _release_name(2)
    r3 = releases / _release_name(3)
    for release_dir in (r0, r1, r2, r3):
        release_dir.mkdir()
    app = service / "app"
    app.symlink_to(r2)

    def write_record(
        name: str,
        *,
        phase: str,
        candidate: Path,
        previous: Path,
        mtime: float,
    ) -> Path:
        record_path = deployments / name
        record_path.write_text(
            json.dumps(
                {
                    "phase": phase,
                    "target": "a" * 40,
                    "app": str(app),
                    "candidate": str(candidate),
                    "previous": str(previous),
                    "originalActive": str(previous),
                    "state": str(state),
                    "privateBackup": str(state / "secrets/deployment-backups" / record_path.stem),
                    "loadedServices": ["api", "web", "worker"],
                }
            ),
            encoding="utf-8",
        )
        os.utime(record_path, (mtime, mtime))
        return record_path

    old_rec = write_record(f"{r1.name}.json", phase="healthy", candidate=r1, previous=r0, mtime=100)
    r_stale = releases / _release_name(9)
    stale_interrupted = write_record(
        f"{r_stale.name}.json", phase="checking", candidate=r_stale, previous=r0, mtime=150
    )
    cur_rec = write_record(f"{r2.name}.json", phase="healthy", candidate=r2, previous=r1, mtime=200)

    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(service))
    monkeypatch.setenv("TRADING_MAX_APP_ROOT", str(app))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(state))

    stop_calls: list[Path] = []
    rollback_calls: list[Path] = []
    monkeypatch.setattr(manager.Deployment, "stop", lambda self: stop_calls.append(self.previous))
    monkeypatch.setattr(
        manager.Deployment,
        "rollback",
        lambda self: (self.stop(), rollback_calls.append(self.previous)),
    )

    for rejected in (old_rec, stale_interrupted):
        monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(rejected)])
        with pytest.raises(SystemExit) as exc_info:
            manager.main()
        assert exc_info.value.code == 2
        assert stop_calls == []
        assert rollback_calls == []

    shutil.rmtree(r1)
    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(cur_rec)])
    with pytest.raises(SystemExit) as exc_info:
        manager.main()
    assert exc_info.value.code == 2
    assert stop_calls == []

    outside = tmp_path / "outside-target"
    outside.mkdir()
    r1.symlink_to(outside, target_is_directory=True)
    with pytest.raises(SystemExit) as exc_info:
        manager.main()
    assert exc_info.value.code == 2
    assert stop_calls == []

    r1.unlink()
    r1.mkdir()
    assert manager.main() == 0
    assert rollback_calls == [r1]

    stop_calls.clear()
    rollback_calls.clear()
    interrupted_rec = write_record(
        f"{r3.name}.json", phase="stopping", candidate=r3, previous=r2, mtime=300
    )
    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(cur_rec)])
    with pytest.raises(SystemExit) as exc_info:
        manager.main()
    assert exc_info.value.code == 2
    assert stop_calls == []

    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(interrupted_rec)])
    assert manager.main() == 0
    assert rollback_calls == [r2]


def test_macos_readme_recovery_entry_uses_current_app_controller() -> None:
    readme = (SCRIPT.parent / "README.md").read_text(encoding="utf-8")
    assert "app/.venv/bin/python app/deploy/macos/release-manager.py" in readme
    assert "releases/<interrupted-candidate>/deploy/macos/release-manager.py" in readme
    assert "releases/<candidate>/deploy/macos/release-manager.py" not in readme
    assert "never an older historical release" in readme


def test_recover_rejects_unreadable_or_corrupt_deployer_record_before_stop_and_reports_filename(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    service = tmp_path / "service"
    releases = service / "releases"
    deployments = service / "deployments"
    state = tmp_path / "state"
    releases.mkdir(parents=True)
    deployments.mkdir(parents=True)
    (state / "secrets/deployment-backups").mkdir(parents=True)

    r_a = releases / _release_name(1)
    r_b = releases / _release_name(2)
    r_c = releases / _release_name(3)
    for release_dir in (r_a, r_b, r_c):
        release_dir.mkdir()
    app = service / "app"
    app.symlink_to(r_b)

    def write_record(name: str, *, phase: str, cand: Path, prev: Path, mtime: float) -> Path:
        path = deployments / name
        path.write_text(
            json.dumps(
                {
                    "phase": phase,
                    "target": "a" * 40,
                    "app": str(app),
                    "candidate": str(cand),
                    "previous": str(prev),
                    "originalActive": str(prev),
                    "state": str(state),
                    "privateBackup": str(state / "secrets/deployment-backups" / path.stem),
                    "loadedServices": ["api", "web", "worker"],
                }
            ),
            encoding="utf-8",
        )
        os.utime(path, (mtime, mtime))
        return path

    rec_b = write_record(f"{r_b.name}.json", phase="healthy", cand=r_b, prev=r_a, mtime=100)
    rec_c = write_record(f"{r_c.name}.json", phase="stopping", cand=r_c, prev=r_b, mtime=200)
    (deployments / "audit-report.json").write_text('{"checked": 139}\n', encoding="utf-8")
    (deployments / "notes.json").write_text("{corrupt auxiliary\n", encoding="utf-8")

    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(service))
    monkeypatch.setenv("TRADING_MAX_APP_ROOT", str(app))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(state))

    stop_calls: list[Path] = []
    rollback_calls: list[Path] = []
    monkeypatch.setattr(manager.Deployment, "stop", lambda self: stop_calls.append(self.previous))
    monkeypatch.setattr(
        manager.Deployment,
        "rollback",
        lambda self: (self.stop(), rollback_calls.append(self.previous)),
    )

    real_read_text = Path.read_text

    def fail_reading_c(self: Path, *args, **kwargs) -> str:
        if self.name == rec_c.name:
            raise OSError("synthetic read failure")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_reading_c)
    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(rec_b)])
    with pytest.raises(SystemExit) as exc_info:
        manager.main()
    assert exc_info.value.code == 2
    assert rec_c.name in capsys.readouterr().err
    assert stop_calls == []
    assert rollback_calls == []

    monkeypatch.setattr(Path, "read_text", real_read_text)
    rec_c.write_text("{truncated json", encoding="utf-8")
    with pytest.raises(SystemExit) as exc_info:
        manager.main()
    assert exc_info.value.code == 2
    assert rec_c.name in capsys.readouterr().err
    assert stop_calls == []
    assert rollback_calls == []

    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(rec_c)])
    with pytest.raises(SystemExit) as exc_info:
        manager.main()
    assert exc_info.value.code == 2
    assert rec_c.name in capsys.readouterr().err
    assert stop_calls == []

    rec_c.unlink()
    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(rec_b)])
    assert manager.main() == 0
    assert rollback_calls == [r_a]


def test_release_cleanup_single_rmtree_timeout_kills_child_and_resumes_trash_next_deploy(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    import time as time_mod

    template = _create_git_release_template(tmp_path)
    service = tmp_path / "service"
    releases = service / "releases"
    releases.mkdir(parents=True)
    base_time = 1_700_000_000
    dirs = [
        _make_release(releases, template, _release_name(i), base_time + i * 60) for i in range(12)
    ]
    app = service / "app"
    app.symlink_to(dirs[-1])

    zero_budget = manager.cleanup_old_releases(
        releases, app=app, rollback_target=dirs[-2], budget_seconds=0
    )
    assert zero_budget == {"deleted": 0, "skipped": 0, "errors": 0, "deferred": 0}
    assert dirs[0].is_dir() and dirs[1].is_dir()

    monkeypatch.setattr(manager, "_RMTREE_SCRIPT", "import time; time.sleep(10)")
    started = time_mod.monotonic()
    with caplog.at_level("WARNING"):
        timed_out = manager.cleanup_old_releases(
            releases, app=app, rollback_target=dirs[-2], budget_seconds=0.35
        )
    elapsed = time_mod.monotonic() - started

    assert elapsed < 3.0
    assert timed_out == {"deleted": 0, "skipped": 0, "errors": 0, "deferred": 2}
    assert (releases / f".trash-{dirs[0].name}").is_dir()
    assert dirs[1].is_dir()
    assert "timed out" in caplog.text

    monkeypatch.undo()
    resumed = manager.cleanup_old_releases(
        releases, app=app, rollback_target=dirs[-2], budget_seconds=30
    )
    assert resumed == {"deleted": 2, "skipped": 0, "errors": 0, "deferred": 0}
    assert not (releases / f".trash-{dirs[0].name}").exists()
    assert not dirs[1].exists()


def test_recover_allows_in_place_first_time_conversion_before_rename_and_rejects_regular_missing(
    tmp_path: Path, monkeypatch
) -> None:
    host = SimulatedHost(tmp_path / "first-conversion")
    host.capture_configuration()
    host.env_file.write_text("SYNTHETIC_SETTING=changed\n", encoding="utf-8")
    host.save_record("stopping")
    host.stop()
    assert not host.app.is_symlink() and host.app.is_dir()
    assert not host.previous.exists()

    actions: list[str] = []
    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(host.service))
    monkeypatch.setenv("TRADING_MAX_APP_ROOT", str(host.app))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(host.state))
    monkeypatch.setattr(manager.Deployment, "stop", lambda self: actions.append("stop"))
    monkeypatch.setattr(
        manager.Deployment,
        "start",
        lambda self, *, restore=False: actions.append(f"start:{restore}"),
    )
    monkeypatch.setattr(manager.Deployment, "health", lambda self: actions.append("health"))
    monkeypatch.setattr(manager.Deployment, "smoke", lambda self: actions.append("smoke"))
    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(host.record)])

    assert manager.main() == 0
    assert not host.app.is_symlink() and host.app.is_dir()
    assert (host.app / "build").read_text(encoding="utf-8") == "old installed runtime"
    assert host.env_file.read_text(encoding="utf-8") == "SYNTHETIC_SETTING=before\n"
    assert json.loads(host.record.read_text(encoding="utf-8"))["phase"] == "rolled-back"
    assert actions == ["stop", "start:True", "health", "smoke"]

    reg_service = tmp_path / "regular/service"
    reg_releases = reg_service / "releases"
    reg_deployments = reg_service / "deployments"
    reg_state = tmp_path / "regular/state"
    reg_releases.mkdir(parents=True)
    reg_deployments.mkdir(parents=True)
    (reg_state / "secrets/deployment-backups").mkdir(parents=True)
    r_prev = reg_releases / _release_name(1)
    r_cand = reg_releases / _release_name(2)
    r_prev.mkdir()
    r_cand.mkdir()
    reg_app = reg_service / "app"
    reg_app.symlink_to(r_prev)
    reg_record = reg_deployments / f"{r_cand.name}.json"
    reg_record.write_text(
        json.dumps(
            {
                "phase": "stopping",
                "target": "a" * 40,
                "app": str(reg_app),
                "candidate": str(r_cand),
                "previous": str(r_prev),
                "originalActive": str(r_prev.resolve()),
                "state": str(reg_state),
                "privateBackup": str(reg_state / "secrets/deployment-backups" / r_cand.name),
                "loadedServices": ["api", "web", "worker"],
            }
        ),
        encoding="utf-8",
    )
    shutil.rmtree(r_prev)
    actions.clear()
    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(reg_service))
    monkeypatch.setenv("TRADING_MAX_APP_ROOT", str(reg_app))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(reg_state))
    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(reg_record)])
    with pytest.raises(SystemExit) as exc_info:
        manager.main()
    assert exc_info.value.code == 2
    assert actions == []


def test_recover_completed_rollback_is_terminal_and_blocks_multi_hop(
    tmp_path: Path, monkeypatch
) -> None:
    service = tmp_path / "service"
    releases = service / "releases"
    deployments = service / "deployments"
    state = tmp_path / "state"
    releases.mkdir(parents=True)
    deployments.mkdir(parents=True)
    (state / "secrets/deployment-backups").mkdir(parents=True)
    (state / "secrets/trading_max.env").write_text("SYNTHETIC_SETTING=d\n", encoding="utf-8")

    r_b = releases / _release_name(1)
    r_c = releases / _release_name(2)
    r_d = releases / _release_name(3)
    for release_dir in (r_b, r_c, r_d):
        release_dir.mkdir()
    app = service / "app"
    app.symlink_to(r_d)

    def make_deploy(cand: Path, prev: Path, env_value: str, mtime: float) -> Path:
        backup_dir = state / "secrets/deployment-backups" / cand.name
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "previous.env").write_text(
            f"SYNTHETIC_SETTING={env_value}\n", encoding="utf-8"
        )
        rec = deployments / f"{cand.name}.json"
        rec.write_text(
            json.dumps(
                {
                    "phase": "healthy",
                    "target": "a" * 40,
                    "app": str(app),
                    "candidate": str(cand),
                    "previous": str(prev),
                    "originalActive": str(prev.resolve()),
                    "state": str(state),
                    "privateBackup": str(backup_dir),
                    "loadedServices": ["api", "web", "worker"],
                }
            ),
            encoding="utf-8",
        )
        os.utime(rec, (mtime, mtime))
        return rec

    rec_c = make_deploy(r_c, r_b, "b", mtime=100)
    rec_d = make_deploy(r_d, r_c, "c", mtime=200)

    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(service))
    monkeypatch.setenv("TRADING_MAX_APP_ROOT", str(app))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(state))

    stop_calls: list[Path] = []
    monkeypatch.setattr(manager.Deployment, "stop", lambda self: stop_calls.append(self.previous))
    monkeypatch.setattr(manager.Deployment, "start", lambda self, *, restore=False: None)
    monkeypatch.setattr(manager.Deployment, "health", lambda self: None)
    monkeypatch.setattr(manager.Deployment, "smoke", lambda self: None)

    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(rec_d)])
    assert manager.main() == 0
    assert app.resolve() == r_c.resolve()
    assert json.loads(rec_d.read_text(encoding="utf-8"))["phase"] == "rolled-back"
    assert (state / "secrets/trading_max.env").read_text(
        encoding="utf-8"
    ) == "SYNTHETIC_SETTING=c\n"
    assert stop_calls == [r_c]

    stop_calls.clear()
    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(rec_c)])
    with pytest.raises(SystemExit) as exc_info:
        manager.main()
    assert exc_info.value.code == 2
    assert stop_calls == []
    assert app.resolve() == r_c.resolve()

    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(rec_d)])
    with pytest.raises(SystemExit) as exc_info:
        manager.main()
    assert exc_info.value.code == 2
    assert stop_calls == []

    r_e = releases / _release_name(4)
    r_e.mkdir()
    app.unlink()
    app.symlink_to(r_e)
    rec_e = make_deploy(r_e, r_c, "c", mtime=rec_d.lstat().st_mtime + 10)
    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(rec_e)])
    assert manager.main() == 0
    assert app.resolve() == r_c.resolve()
    assert stop_calls == [r_c]


def test_release_cleanup_failing_trash_does_not_starve_small_batch_and_caps_errors(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    template = _create_git_release_template(tmp_path)
    service = tmp_path / "service"
    releases = service / "releases"
    releases.mkdir(parents=True)
    base_time = 1_700_000_000
    dirs = [
        _make_release(releases, template, _release_name(i), base_time + i * 60) for i in range(13)
    ]
    stuck = releases / ".trash-000000000000-stuck001"
    stuck.mkdir()
    app = service / "app"
    app.symlink_to(dirs[-1])

    real_remove = manager._remove_trash_dir

    def fail_stuck(path: Path, timeout: float) -> str:
        if Path(path).name.startswith(".trash-000000000000-stuck"):
            manager.LOGGER.warning("failed to remove staged release %s: EACCES", Path(path).name)
            return "error"
        return real_remove(path, timeout)

    monkeypatch.setattr(manager, "_remove_trash_dir", fail_stuck)
    r1 = manager.cleanup_old_releases(releases, app=app, rollback_target=dirs[-2], max_delete=1)
    r2 = manager.cleanup_old_releases(releases, app=app, rollback_target=dirs[-2], max_delete=1)
    r3 = manager.cleanup_old_releases(releases, app=app, rollback_target=dirs[-2], max_delete=1)

    assert r1 == {"deleted": 1, "skipped": 0, "errors": 1, "deferred": 2}
    assert r2 == {"deleted": 1, "skipped": 0, "errors": 1, "deferred": 1}
    assert r3 == {"deleted": 1, "skipped": 0, "errors": 1, "deferred": 0}
    assert stuck.is_dir()
    assert not dirs[0].exists() and not dirs[1].exists() and not dirs[2].exists()

    cap_service = tmp_path / "cap-service"
    cap_releases = cap_service / "releases"
    cap_releases.mkdir(parents=True)
    cap_dirs = [
        _make_release(cap_releases, template, _release_name(i), base_time + i * 60)
        for i in range(13)
    ]
    for i in range(5):
        (cap_releases / f".trash-000000000000-stuck00{i}").mkdir()
    cap_app = cap_service / "app"
    cap_app.symlink_to(cap_dirs[-1])

    with caplog.at_level("WARNING"):
        capped = manager.cleanup_old_releases(
            cap_releases, app=cap_app, rollback_target=cap_dirs[-2], max_delete=20, max_errors=2
        )
    assert capped == {"deleted": 0, "skipped": 0, "errors": 2, "deferred": 6}
    assert "reached error limit (2)" in caplog.text
    assert all(path.is_dir() for path in cap_dirs)

    if os.geteuid() != 0:
        locked_trash = tmp_path / ".trash-000000000000-locked01"
        locked_sub = locked_trash / "inner"
        locked_sub.mkdir(parents=True)
        (locked_sub / "file.txt").write_text("deny\n", encoding="utf-8")
        locked_sub.chmod(0o500)
        try:
            monkeypatch.undo()
            caplog.clear()
            with caplog.at_level("WARNING"):
                assert manager._remove_trash_dir(locked_trash, 10.0) == "error"
            assert locked_trash.is_dir()
            assert "PermissionError" in caplog.text
        finally:
            locked_sub.chmod(0o700)


def test_recover_ignores_auxiliary_json_and_enforces_candidate_filename_match(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    service = tmp_path / "service"
    releases = service / "releases"
    deployments = service / "deployments"
    state = tmp_path / "state"
    releases.mkdir(parents=True)
    deployments.mkdir(parents=True)
    (state / "secrets/deployment-backups").mkdir(parents=True)

    r_a = releases / _release_name(1)
    r_b = releases / _release_name(2)
    r_c = releases / _release_name(3)
    r_d = releases / _release_name(4)
    for release_dir in (r_a, r_b, r_c, r_d):
        release_dir.mkdir()
    app = service / "app"
    app.symlink_to(r_b)

    def write_record(name: str, *, phase: str, cand: Path, prev: Path, mtime: float) -> Path:
        path = deployments / name
        path.write_text(
            json.dumps(
                {
                    "phase": phase,
                    "target": "a" * 40,
                    "app": str(app),
                    "candidate": str(cand),
                    "previous": str(prev),
                    "originalActive": str(prev),
                    "state": str(state),
                    "privateBackup": str(state / "secrets/deployment-backups" / cand.name),
                    "loadedServices": ["api", "web", "worker"],
                }
            ),
            encoding="utf-8",
        )
        os.utime(path, (mtime, mtime))
        return path

    rec_b = write_record(f"{r_b.name}.json", phase="healthy", cand=r_b, prev=r_a, mtime=100)
    rec_c = write_record(f"{r_c.name}.json", phase="stopping", cand=r_c, prev=r_b, mtime=200)
    aux_copy = deployments / "audit-copy.json"
    aux_copy.write_text(rec_b.read_text(encoding="utf-8"), encoding="utf-8")
    os.utime(aux_copy, (300, 300))

    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(service))
    monkeypatch.setenv("TRADING_MAX_APP_ROOT", str(app))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(state))

    stop_calls: list[Path] = []
    rollback_calls: list[Path] = []
    monkeypatch.setattr(manager.Deployment, "stop", lambda self: stop_calls.append(self.previous))
    monkeypatch.setattr(
        manager.Deployment,
        "rollback",
        lambda self: (self.stop(), rollback_calls.append(self.previous)),
    )

    for rejected in (aux_copy, rec_b):
        monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(rejected)])
        with pytest.raises(SystemExit) as exc_info:
            manager.main()
        assert exc_info.value.code == 2
        assert stop_calls == []
        assert rollback_calls == []

    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(rec_c)])
    assert manager.main() == 0
    assert rollback_calls == [r_b]

    stop_calls.clear()
    rollback_calls.clear()
    mismatched = deployments / f"{r_d.name}.json"
    mismatched.write_text(rec_b.read_text(encoding="utf-8"), encoding="utf-8")
    os.utime(mismatched, (400, 400))

    for target_rec in (mismatched, rec_c):
        monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(target_rec)])
        with pytest.raises(SystemExit) as exc_info:
            manager.main()
        assert exc_info.value.code == 2
        assert mismatched.name in capsys.readouterr().err
        assert stop_calls == []
        assert rollback_calls == []

    mismatched.unlink()
    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(rec_c)])
    assert manager.main() == 0
    assert rollback_calls == [r_b]


def test_recover_rejects_unknown_phase_with_filename_and_skips_known_pre_cutover_phases(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    service = tmp_path / "service"
    releases = service / "releases"
    deployments = service / "deployments"
    state = tmp_path / "state"
    releases.mkdir(parents=True)
    deployments.mkdir(parents=True)
    (state / "secrets/deployment-backups").mkdir(parents=True)

    r_a = releases / _release_name(1)
    r_b = releases / _release_name(2)
    r_c = releases / _release_name(3)
    for release_dir in (r_a, r_b, r_c):
        release_dir.mkdir()
    app = service / "app"
    app.symlink_to(r_b)

    def write_record(cand: Path, prev: Path, *, phase: str, mtime: float) -> Path:
        path = deployments / f"{cand.name}.json"
        path.write_text(
            json.dumps(
                {
                    "phase": phase,
                    "target": "a" * 40,
                    "app": str(app),
                    "candidate": str(cand),
                    "previous": str(prev),
                    "originalActive": str(prev),
                    "state": str(state),
                    "privateBackup": str(state / "secrets/deployment-backups" / cand.name),
                    "loadedServices": ["api", "web", "worker"],
                }
            ),
            encoding="utf-8",
        )
        os.utime(path, (mtime, mtime))
        return path

    rec_b = write_record(r_b, r_a, phase="healthy", mtime=100)
    rec_c = write_record(r_c, r_b, phase="stoppin", mtime=200)

    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(service))
    monkeypatch.setenv("TRADING_MAX_APP_ROOT", str(app))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(state))

    stop_calls: list[Path] = []
    rollback_calls: list[Path] = []
    monkeypatch.setattr(manager.Deployment, "stop", lambda self: stop_calls.append(self.previous))
    monkeypatch.setattr(
        manager.Deployment,
        "rollback",
        lambda self: (self.stop(), rollback_calls.append(self.previous)),
    )

    for requested in (rec_b, rec_c):
        monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(requested)])
        with pytest.raises(SystemExit) as exc_info:
            manager.main()
        assert exc_info.value.code == 2
        assert rec_c.name in capsys.readouterr().err
        assert stop_calls == []
        assert rollback_calls == []

    for pre_phase in ("building", "built", "preflight-backup", "failed-before-cutover"):
        stop_calls.clear()
        rollback_calls.clear()
        write_record(r_c, r_b, phase=pre_phase, mtime=200)
        monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(rec_c)])
        with pytest.raises(SystemExit) as exc_info:
            manager.main()
        assert exc_info.value.code == 2
        assert stop_calls == []

        monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(rec_b)])
        assert manager.main() == 0
        assert rollback_calls == [r_a]


def test_recover_cli_rejects_non_regular_record_types_without_blocking(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    service = tmp_path / "service"
    releases = service / "releases"
    deployments = service / "deployments"
    state = tmp_path / "state"
    releases.mkdir(parents=True)
    deployments.mkdir(parents=True)
    (state / "secrets/deployment-backups").mkdir(parents=True)

    r_a = releases / _release_name(1)
    r_b = releases / _release_name(2)
    r_c = releases / _release_name(3)
    r_d = releases / _release_name(4)
    for release_dir in (r_a, r_b, r_c, r_d):
        release_dir.mkdir()
    app = service / "app"
    app.symlink_to(r_a)

    valid_rec = deployments / f"{r_a.name}.json"
    valid_rec.write_text(
        json.dumps(
            {
                "phase": "healthy",
                "target": "a" * 40,
                "app": str(app),
                "candidate": str(r_a),
                "previous": str(r_a),
                "originalActive": str(r_a),
                "state": str(state),
                "privateBackup": str(state / "secrets/deployment-backups" / r_a.name),
                "loadedServices": ["api", "web", "worker"],
            }
        ),
        encoding="utf-8",
    )

    fifo_rec = deployments / f"{r_b.name}.json"
    os.mkfifo(fifo_rec)
    dir_rec = deployments / f"{r_c.name}.json"
    dir_rec.mkdir()
    link_rec = deployments / f"{r_d.name}.json"
    link_rec.symlink_to(valid_rec)
    outside_link = tmp_path / f"{r_a.name}.json"
    outside_link.symlink_to(valid_rec)

    env = {
        **os.environ,
        "TRADING_MAX_SERVICE_ROOT": str(service),
        "TRADING_MAX_APP_ROOT": str(app),
        "TRADING_MAX_STATE_ROOT": str(state),
    }
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--recover", str(fifo_rec)],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 2
    assert fifo_rec.name in proc.stderr
    with (service / ".deployment.lock").open("a") as lock:
        manager.fcntl.flock(lock, manager.fcntl.LOCK_EX | manager.fcntl.LOCK_NB)
        manager.fcntl.flock(lock, manager.fcntl.LOCK_UN)

    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(service))
    monkeypatch.setenv("TRADING_MAX_APP_ROOT", str(app))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(state))
    stop_calls: list[Path] = []
    monkeypatch.setattr(manager.Deployment, "stop", lambda self: stop_calls.append(self.previous))
    monkeypatch.setattr(manager.Deployment, "rollback", lambda self: self.stop())

    for non_regular in (fifo_rec, dir_rec, link_rec):
        monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(non_regular)])
        with pytest.raises(SystemExit) as exc_info:
            manager.main()
        assert exc_info.value.code == 2
        assert non_regular.name in capsys.readouterr().err
        assert stop_calls == []

    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(outside_link)])
    with pytest.raises(SystemExit) as exc_info:
        manager.main()
    assert exc_info.value.code == 2
    assert stop_calls == []


def test_release_cleanup_aborts_incomplete_initial_scan_on_budget_without_deleting(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    template = _create_git_release_template(tmp_path)
    service = tmp_path / "service"
    releases = service / "releases"
    releases.mkdir(parents=True)
    base_time = 1_700_000_000
    dirs = [
        _make_release(releases, template, _release_name(i), base_time + i * 60) for i in range(14)
    ]
    for i in range(14, 140):
        extra = releases / _release_name(i)
        extra.mkdir()
        os.utime(extra, (base_time + i * 60, base_time + i * 60))
        dirs.append(extra)
    trash = releases / f".trash-{_release_name(999)}"
    trash.mkdir()
    app = service / "app"
    app.symlink_to(dirs[-1])

    clock = [100.0]
    scan_lstats = 0
    real_lstat = Path.lstat

    def slow_lstat(self: Path) -> os.stat_result:
        nonlocal scan_lstats
        if self.parent == releases:
            scan_lstats += 1
            clock[0] += 0.012
        return real_lstat(self)

    monkeypatch.setattr(manager.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(Path, "lstat", slow_lstat)

    with caplog.at_level("WARNING"):
        aborted = manager.cleanup_old_releases(
            releases, app=app, rollback_target=dirs[-2], budget_seconds=1.0
        )

    assert aborted == {"deleted": 0, "skipped": 0, "errors": 0, "deferred": 0}
    assert scan_lstats < len(dirs)
    assert "timed out scanning" in caplog.text
    assert trash.is_dir()
    assert all(path.is_dir() for path in dirs)

    monkeypatch.undo()
    resumed = manager.cleanup_old_releases(
        releases, app=app, rollback_target=dirs[-2], max_delete=2, budget_seconds=30
    )
    assert resumed == {"deleted": 2, "skipped": 0, "errors": 0, "deferred": 129}
    assert not trash.exists()
    assert not dirs[0].exists()
    assert dirs[1].is_dir()


def test_recover_allows_managed_rollback_after_external_source_checkout_migration(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    source_checkout = tmp_path / "source-checkout"
    source_checkout.mkdir()
    service = tmp_path / "service"
    state = tmp_path / "state"
    service.mkdir(parents=True)
    (state / "secrets/deployment-backups").mkdir(parents=True)
    env_file = state / "secrets/trading_max.env"
    env_file.write_text("SYNTHETIC_SETTING=b\n", encoding="utf-8")
    app = service / "app"
    app.symlink_to(source_checkout)

    deploy_a = manager.Deployment("a" * 40, service, app, state)
    assert deploy_a.previous == source_checkout.resolve()
    assert deploy_a.previous.parent != service / "releases"
    deploy_a.started_services = ["api", "web", "worker"]
    deploy_a.save_record("healthy")
    os.utime(deploy_a.record, (100, 100))
    manager.point_app(app, deploy_a.candidate)

    deploy_b = manager.Deployment("b" * 40, service, app, state)
    assert deploy_b.previous == deploy_a.candidate.resolve()
    assert deploy_b.candidate.parent == service / "releases"
    assert deploy_b.previous.parent == service / "releases"
    deploy_b.started_services = ["api", "web", "worker"]
    deploy_b.private.mkdir(parents=True, exist_ok=True)
    (deploy_b.private / "previous.env").write_text("SYNTHETIC_SETTING=a\n", encoding="utf-8")
    deploy_b.save_record("healthy")
    os.utime(deploy_b.record, (200, 200))
    manager.point_app(app, deploy_b.candidate)

    monkeypatch.setenv("TRADING_MAX_SERVICE_ROOT", str(service))
    monkeypatch.setenv("TRADING_MAX_APP_ROOT", str(app))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(state))

    stop_calls: list[Path] = []
    monkeypatch.setattr(manager.Deployment, "stop", lambda self: stop_calls.append(self.previous))
    monkeypatch.setattr(manager.Deployment, "start", lambda self, *, restore=False: None)
    monkeypatch.setattr(manager.Deployment, "health", lambda self: None)
    monkeypatch.setattr(manager.Deployment, "smoke", lambda self: None)

    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(deploy_a.record)])
    with pytest.raises(SystemExit) as exc_info:
        manager.main()
    assert exc_info.value.code == 2
    assert stop_calls == []
    assert app.resolve() == deploy_b.candidate.resolve()

    shutil.rmtree(source_checkout)
    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(deploy_b.record)])
    assert manager.main() == 0
    assert app.resolve() == deploy_a.candidate.resolve()
    assert json.loads(deploy_b.record.read_text(encoding="utf-8"))["phase"] == "rolled-back"
    assert env_file.read_text(encoding="utf-8") == "SYNTHETIC_SETTING=a\n"
    assert stop_calls == [deploy_a.candidate.resolve()]

    stop_calls.clear()
    for rejected in (deploy_a.record, deploy_b.record):
        monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(rejected)])
        with pytest.raises(SystemExit) as exc_info:
            manager.main()
        assert exc_info.value.code == 2
        assert stop_calls == []

    deploy_c = manager.Deployment("c" * 40, service, app, state)
    deploy_c.started_services = ["api", "web", "worker"]
    deploy_c.private.mkdir(parents=True, exist_ok=True)
    (deploy_c.private / "previous.env").write_text("SYNTHETIC_SETTING=a2\n", encoding="utf-8")
    deploy_c.save_record("healthy")
    c_mtime = deploy_b.record.lstat().st_mtime + 10
    os.utime(deploy_c.record, (c_mtime, c_mtime))
    manager.point_app(app, deploy_c.candidate)

    external_other = tmp_path / "external-other"
    external_other.mkdir()
    deploy_d = manager.Deployment("d" * 40, service, app, state)
    deploy_d.previous = external_other.resolve()
    deploy_d.started_services = ["api", "web", "worker"]
    deploy_d.save_record("stopping")
    os.utime(deploy_d.record, (c_mtime + 10, c_mtime + 10))

    for blocked in (deploy_c.record, deploy_d.record):
        monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(blocked)])
        with pytest.raises(SystemExit) as exc_info:
            manager.main()
        assert exc_info.value.code == 2
        assert stop_calls == []

    with pytest.raises(RuntimeError, match="retained runtimes must belong to this service"):
        manager._verify_recovery_target(deploy_d)

    deploy_d.record.unlink()
    original_a_text = deploy_a.record.read_text(encoding="utf-8")
    corrupt_a = json.loads(original_a_text)
    corrupt_a["phase"] = "bad-phase"
    deploy_a.record.write_text(json.dumps(corrupt_a), encoding="utf-8")
    os.utime(deploy_a.record, (100, 100))

    monkeypatch.setattr(sys, "argv", ["release-manager.py", "--recover", str(deploy_c.record)])
    with pytest.raises(SystemExit) as exc_info:
        manager.main()
    assert exc_info.value.code == 2
    assert deploy_a.record.name in capsys.readouterr().err
    assert stop_calls == []

    deploy_a.record.write_text(original_a_text, encoding="utf-8")
    os.utime(deploy_a.record, (100, 100))
    assert manager.main() == 0
    assert app.resolve() == deploy_a.candidate.resolve()
    assert stop_calls == [deploy_a.candidate.resolve()]


def test_git_release_template_ignores_host_commit_signing_config(
    tmp_path: Path, monkeypatch
) -> None:
    bad_gitconfig = tmp_path / "host.gitconfig"
    bad_gitconfig.write_text(
        "[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = /nonexistent-gpg-binary\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(bad_gitconfig))
    monkeypatch.setenv(
        "GIT_CONFIG_PARAMETERS",
        "'commit.gpgsign=true' 'gpg.program=/nonexistent-gpg-binary'",
    )
    template = _create_git_release_template(tmp_path)
    (template / "extra.txt").write_text("synthetic\n", encoding="utf-8")
    _run_synthetic_git("add", "extra.txt", cwd=template)
    _run_synthetic_git("commit", "-q", "-m", "second", cwd=template)
    assert (template / ".git").is_dir()
