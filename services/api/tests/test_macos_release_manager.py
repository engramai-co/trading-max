"""Exercise cutover failures using real retained directories and state files."""

from __future__ import annotations

import importlib.util
import io
import json
import shutil
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from trading_max.infrastructure import SqliteDatabase

SCRIPT = Path(__file__).resolve().parents[3] / "deploy/macos/release-manager.py"
spec = importlib.util.spec_from_file_location("release_manager", SCRIPT)
assert spec and spec.loader
manager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manager)


def test_model_rollback_preserves_business_writes_and_broker_settings(tmp_path):
    migrations = SCRIPT.parents[2] / "backend/migrations"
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
    # The previous runtime's migration runner can reopen the upgraded database.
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
        self.failure = failure
        self.events: list[str] = []
        self.running = True

    def check(self, event: str) -> None:
        self.events.append(event)
        if event == self.failure:
            self.failure = None
            raise RuntimeError("simulated " + event)

    def build(self) -> None:
        # The active runtime stays complete while a new one is being built.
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

    def capture_models(self) -> None:
        assert not self.running
        self.check("capture-models")

    def backup(self) -> None:
        assert self.running
        self.check("backup")

    def activate(self) -> None:
        super().activate()
        self.check("activate")

    def configure(self) -> None:
        self.env_file.write_text("SYNTHETIC_SETTING=after\n")
        self.check("configure")

    def migrate(self) -> None:
        # Additive migrations / legitimate writes must not disappear when
        # deployment restores the old application and its dependencies.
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

    def queue_backup(self) -> None:
        self.check("queue-backup")


@pytest.mark.parametrize(
    "failure",
    [
        "build",
        "capture",
        "stop",
        "capture-models",
        "backup",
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
        "failed-before-cutover" if failure in {"build", "capture", "backup"} else "rolled-back"
    )
    if failure in {"migrate", "start", "health", "smoke"}:
        assert "compatible migration" in (host.state / "trading_max.db").read_text()


def test_success_retains_old_build_and_recovery_uses_it(tmp_path: Path):
    host = SimulatedHost(tmp_path)
    host.execute()
    assert host.app.is_symlink()
    assert host.app.resolve() == host.candidate
    assert (host.previous / "build").read_text() == "old installed runtime"
    assert json.loads(host.record.read_text())["phase"] == "healthy"
    assert host.events.index("backup") < host.events.index("stop")
    assert host.events.index("queue-backup") > host.events.index("smoke")
    host.rollback()
    assert host.app.resolve() == host.previous
    assert host.events.count("build") == 1
    assert "compatible migration" in (host.state / "trading_max.db").read_text()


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


def test_background_launch_failure_keeps_healthy_release_and_durable_queue(tmp_path):
    host = SimulatedHost(tmp_path)
    host.queue_backup = lambda: manager.Deployment.queue_backup(host)

    def failed_launch(*args, **kwargs):
        assert args[:2] == ("launchctl", "kickstart")
        raise OSError("synthetic launchd unavailable")

    host.run = failed_launch
    host.execute()
    record = json.loads(host.record.read_text())
    assert record["phase"] == "healthy"
    assert record["backgroundBackup"] == "queued-for-retry"
    assert host.app.resolve() == host.candidate
    assert "restore-services" not in host.events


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
        ("npm", "run", "oauth:install"),
        ("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"),
        ("npm", "run", "build"),
    ]
    assert "npm ci --ignore-scripts" in caplog.text
    assert "npm rebuild allowlist is empty" in caplog.text
    root_package = json.loads((SCRIPT.parents[2] / "package.json").read_text())
    assert "--ignore-scripts" in root_package["scripts"]["oauth:install"]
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
    migrations = SCRIPT.parents[2] / "backend/migrations"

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

    # 1. Failed deploy -> automatic rollback leaves assistant_preferences byte-identical.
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

    # 2. Successful deploy + post-deploy edits -> rollback leaves assistant_preferences byte-identical.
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
