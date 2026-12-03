from __future__ import annotations

import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from trading_max.application import StageRegistry
from trading_max.infrastructure import (
    RuntimeBuildInfo,
    SqliteDatabase,
    SqliteJobQueue,
)
from trading_max.infrastructure.job_queue import LIVE_LANE_WORKER_VERSION
from trading_max.infrastructure.sqlite_version import evaluate_sqlite_version
from trading_max.worker import ANALYSIS_LANE_TRIGGERS, LIVE_LANE_TRIGGERS, MAIN_LANE_TRIGGERS
from trading_max.worker.runner import DurableWorker

from services.api.trading_max_api import app as app_module
from services.api.trading_max_api.app import create_app
from services.api.trading_max_api.artifacts import ArtifactStore
from services.api.trading_max_api.config import Settings
from services.api.trading_max_api.routes import system as system_routes
from services.api.trading_max_api.settings import MIGRATIONS

SAFE_SOURCE_ID = "2026-04-09 00:00:00 synthetic-3531-source-id"


def _noop_registry() -> StageRegistry:
    return StageRegistry()


def _seed_api(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
    *,
    embedded_worker: bool = False,
) -> tuple[Path, SqliteDatabase, SqliteJobQueue]:
    runtime_root = tmp_path / "runtime"
    store = ArtifactStore(runtime_root)
    typed_fixture(research_root, store)
    database = SqliteDatabase(runtime_root / "trading_max.db", migrations_dir=MIGRATIONS)
    queue = SqliteJobQueue(database)
    info = evaluate_sqlite_version("3.53.1", SAFE_SOURCE_ID)
    monkeypatch.setattr(app_module, "get_sqlite_runtime_info", lambda: info)
    monkeypatch.setattr(system_routes, "get_sqlite_runtime_info", lambda: info)
    monkeypatch.setattr(
        "trading_max.infrastructure.job_queue.get_sqlite_runtime_info",
        lambda: info,
    )
    return runtime_root, database, queue


def test_single_version_api_worker_lanes_and_queue_backlog(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    runtime_root, database, queue = _seed_api(research_root, tmp_path, typed_fixture, monkeypatch)
    build = RuntimeBuildInfo(
        version="1.97.10",
        git_commit="1111222233334444555566667777888899990000",
        build_time="2026-12-03T07:00:00Z",
    )
    monkeypatch.setenv("TRADING_MAX_BUILD_VERSION", build.version)
    monkeypatch.setenv("TRADING_MAX_BUILD_COMMIT", build.git_commit or "")
    monkeypatch.setenv("TRADING_MAX_BUILD_TIME", build.build_time or "")

    registry = _noop_registry()
    DurableWorker(
        queue,
        registry,
        worker_id="w-single",
        lease_seconds=300,
        allowed_triggers=MAIN_LANE_TRIGGERS,
        build_info=build,
    )
    DurableWorker(
        queue,
        registry,
        worker_id="w-single-live",
        lease_seconds=300,
        allowed_triggers=LIVE_LANE_TRIGGERS,
        build_info=build,
    )
    DurableWorker(
        queue,
        registry,
        worker_id="w-single-analysis",
        lease_seconds=300,
        allowed_triggers=ANALYSIS_LANE_TRIGGERS,
        build_info=build,
    )

    now = datetime.now(UTC)
    j_main_old = queue.enqueue("all", trigger="on_demand", job_id="job-main-old")
    queue.enqueue("all", trigger="nightly", job_id="job-main-new")
    j_live = queue.enqueue("live", trigger="intraday", job_id="job-live-queued")
    j_sys_run = queue.enqueue("research", trigger="system", job_id="job-sys-running")
    claimed_sys = queue.claim(
        "w-single-analysis", lease_seconds=300, allowed_triggers=ANALYSIS_LANE_TRIGGERS
    )
    assert claimed_sys is not None and claimed_sys.record.job_id == j_sys_run.job_id
    j_sys_q = queue.enqueue("research", trigger="system", job_id="job-sys-queued")
    # Force staggered creation times so per-lane oldest queued ages are deterministic.
    with database.transaction(immediate=True) as conn:
        conn.execute(
            "UPDATE jobs SET created_at = ? WHERE job_id = ?",
            ((now - timedelta(seconds=180)).isoformat(), j_main_old.job_id),
        )
        conn.execute(
            "UPDATE jobs SET created_at = ? WHERE job_id = ?",
            ((now - timedelta(seconds=45)).isoformat(), j_live.job_id),
        )
        conn.execute(
            "UPDATE jobs SET created_at = ? WHERE job_id = ?",
            ((now - timedelta(seconds=240)).isoformat(), j_sys_q.job_id),
        )

    app = create_app(Settings(data_root=runtime_root, api_token="synthetic-secret"))
    with TestClient(app) as client:
        health = client.get("/health")
        ready = client.get("/ready")

    assert health.status_code == 200
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"

    payload = health.json()
    assert payload["api"]["version"] == build.version
    assert payload["api"]["gitCommit"] == build.git_commit
    assert payload["api"]["buildTime"] == build.build_time
    assert payload["api"]["startedAt"] is not None
    assert payload["web"] is None
    assert payload["sqlite"] == {
        "version": "3.53.1",
        "sourceId": SAFE_SOURCE_ID,
        "status": "ok",
        "allowed": True,
        "reason": "minimum_version_met",
    }

    assert len(payload["workers"]) == 1
    worker = payload["worker"]
    assert worker == payload["workers"][0]
    assert worker["version"] == build.version
    assert worker["git_commit"] == build.git_commit
    assert worker["build_time"] == build.build_time
    assert worker["lease_seconds"] == 300
    assert worker["sqlite"] == payload["sqlite"]
    assert [lane["lane"] for lane in worker["lanes"]] == ["main", "live", "analysis"]
    assert all(lane["healthy"] is True and lane["lease_seconds"] == 300 for lane in worker["lanes"])

    lanes = {item["lane"]: item for item in payload["queueLanes"]}
    assert lanes["main"]["queued"] == 2
    assert lanes["main"]["running"] == 0
    assert lanes["main"]["oldestQueuedAgeSeconds"] >= 175
    assert lanes["live"]["queued"] == 1
    assert lanes["live"]["oldestQueuedAgeSeconds"] >= 40
    assert lanes["analysis"]["queued"] == 1
    assert lanes["analysis"]["running"] == 1
    assert lanes["analysis"]["oldestQueuedAgeSeconds"] >= 235


def test_mixed_version_and_stale_worker_keep_readiness_semantics_and_preserve_identity(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    runtime_root, database, queue = _seed_api(research_root, tmp_path, typed_fixture, monkeypatch)
    monkeypatch.setenv("TRADING_MAX_BUILD_VERSION", "1.97.10")
    monkeypatch.setenv("TRADING_MAX_BUILD_COMMIT", "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111")
    monkeypatch.setenv("TRADING_MAX_BUILD_TIME", "2026-12-03T08:00:00Z")

    old_build = RuntimeBuildInfo(
        version="1.97.9",
        git_commit="bbbb2222bbbb2222bbbb2222bbbb2222bbbb2222",
        build_time="2026-12-02T23:00:00Z",
    )
    registry = _noop_registry()
    DurableWorker(
        queue,
        registry,
        worker_id="w-old",
        lease_seconds=420,
        allowed_triggers=MAIN_LANE_TRIGGERS,
        build_info=old_build,
    )
    DurableWorker(
        queue,
        registry,
        worker_id="w-old-live",
        lease_seconds=420,
        allowed_triggers=LIVE_LANE_TRIGGERS,
        build_info=old_build,
    )

    app = create_app(Settings(data_root=runtime_root, api_token="synthetic-secret"))
    with TestClient(app) as client:
        mixed_health = client.get("/health")
        mixed_ready = client.get("/ready")

        assert mixed_health.status_code == 200
        # Readiness checks snapshot/bootstrap/worker heartbeat only, not cross-component versions.
        assert mixed_ready.status_code == 200
        assert mixed_ready.json()["status"] == "ready"
        mixed_payload = mixed_health.json()
        assert mixed_payload["api"]["version"] == "1.97.10"
        assert mixed_payload["worker"]["version"] == "1.97.9"
        assert mixed_payload["worker"]["git_commit"] == old_build.git_commit
        assert mixed_payload["worker"]["lease_seconds"] == 420

        # Age worker heartbeats past stale threshold.
        stale_at = (datetime.now(UTC) - timedelta(seconds=600)).isoformat()
        with database.transaction(immediate=True) as conn:
            conn.execute("UPDATE worker_heartbeats SET last_seen_at = ?", (stale_at,))

        stale_health = client.get("/health")
        stale_ready = client.get("/ready")

    assert stale_health.status_code == 200
    assert stale_ready.status_code == 200
    assert stale_ready.json()["status"] == "not_ready"
    stale_worker = stale_health.json()["worker"]
    assert stale_worker["healthy"] is False
    # AUD-3.3 invariant: sqlite is omitted once worker heartbeat is stale.
    assert stale_worker["sqlite"] is None
    assert stale_worker["version"] == "1.97.9"
    assert stale_worker["git_commit"] == old_build.git_commit
    assert stale_worker["lease_seconds"] == 420
    assert all(
        lane["healthy"] is False and lane["age_seconds"] >= 595 for lane in stale_worker["lanes"]
    )


def test_legacy_worker_without_runtime_metadata_still_reports_cleanly(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    runtime_root, database, _queue = _seed_api(research_root, tmp_path, typed_fixture, monkeypatch)
    monkeypatch.delenv("TRADING_MAX_BUILD_VERSION", raising=False)
    monkeypatch.delenv("TRADING_MAX_BUILD_COMMIT", raising=False)
    monkeypatch.delenv("TRADING_MAX_BUILD_TIME", raising=False)

    now = datetime.now(UTC).isoformat()
    # Insert legacy heartbeat rows without creating worker-runtime.json.
    with database.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO worker_heartbeats "
            "(worker_id, status, started_at, last_seen_at, worker_version, pid, host) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("legacy-worker", "idle", now, now, "durable-worker-lanes-v1", 4321, "old-host"),
        )
        conn.execute(
            "INSERT INTO worker_heartbeats "
            "(worker_id, status, started_at, last_seen_at, worker_version, pid, host) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("legacy-worker-live", "idle", now, now, "durable-worker-v1", 4321, "old-host"),
        )

    app = create_app(Settings(data_root=runtime_root, api_token="synthetic-secret"))
    with TestClient(app) as client:
        health = client.get("/health")
        ready = client.get("/ready")

    assert health.status_code == 200
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
    worker = health.json()["worker"]
    assert worker["worker_id"] == "legacy-worker"
    assert worker["healthy"] is True
    assert worker["version"] is None
    assert worker["git_commit"] is None
    assert worker["build_time"] is None
    assert worker["lease_seconds"] is None
    assert [lane["lane"] for lane in worker["lanes"]] == ["main", "live"]


def test_release_manager_build_stamps_ignored_build_info_and_propagates_web_env(
    tmp_path: Path, monkeypatch
) -> None:
    from .test_macos_release_manager import SimulatedHost, manager

    host = SimulatedHost(tmp_path)
    (host.active / "apps/web/.next").mkdir(parents=True)
    (host.active / "apps/web/.next/BUILD_ID").write_text("old-build")
    seen_env_during_web_build: dict[str, str | None] = {}

    def fake_run(*args, cwd=None, capture=False, **_kwargs):
        if args == ("git", "status", "--porcelain"):
            return SimpleNamespace(stdout="")
        if args[:3] == ("git", "remote", "get-url"):
            return SimpleNamespace(stdout="https://example.invalid/repo.git\n")
        if args[:2] == ("git", "checkout"):
            (host.candidate / "VERSION").write_text("1.97.10\n", encoding="utf-8")
            return SimpleNamespace(stdout="")
        if args[:2] == ("git", "rev-parse"):
            return SimpleNamespace(stdout="deadbeef00001111222233334444555566667777\n")
        if args[:2] == (str(host.candidate / ".venv/bin/python"), "-I"):
            return SimpleNamespace(
                stdout='{"version":"3.53.1","source_id":"2026-04-09 00:00:00 synthetic-3531"}\n'
            )
        if args == ("npm", "run", "build"):
            seen_env_during_web_build["version"] = host.environment.get("TRADING_MAX_BUILD_VERSION")
            seen_env_during_web_build["commit"] = host.environment.get("TRADING_MAX_BUILD_COMMIT")
            seen_env_during_web_build["time"] = host.environment.get("TRADING_MAX_BUILD_TIME")
            (host.candidate / "apps/web/.next").mkdir(parents=True, exist_ok=True)
            (host.candidate / "apps/web/.next/BUILD_ID").write_text("new-build")
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(host, "run", fake_run)
    monkeypatch.setattr(
        manager, "pin_node_runtime", lambda release, *_args, **_kwargs: release / ".node/node"
    )
    monkeypatch.setattr(manager, "trim_build_dependencies", lambda _release: None)

    manager.Deployment.build(host)
    stamped = json.loads((host.candidate / ".build-info.json").read_text(encoding="utf-8"))
    assert stamped["version"] == "1.97.10"
    assert stamped["git_commit"] == "deadbeef00001111222233334444555566667777"
    assert stamped["build_time"].endswith("Z")
    assert seen_env_during_web_build == {
        "version": "1.97.10",
        "commit": "deadbeef00001111222233334444555566667777",
        "time": stamped["build_time"],
    }

    # Verify the root .gitignore excludes .build-info.json so ServiceRetention clean checks pass.
    repo_root = Path(__file__).resolve().parents[3]
    git_bin = shutil.which("git")
    assert git_bin is not None
    ignored = subprocess.run(
        [git_bin, "check-ignore", ".build-info.json"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ignored.returncode == 0


def test_ready_preserves_baseline_selection_order_and_ignores_historical_corrupt_heartbeat(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    runtime_root, database, queue = _seed_api(research_root, tmp_path, typed_fixture, monkeypatch)

    # Counterexample 1 (P1.1): earlier idle worker + newer stopped worker -> /ready must stay not_ready.
    queue.register_worker(
        "w-older-idle", worker_version="durable-worker-v1", pid=1001, host="host-a"
    )
    queue.heartbeat_worker("w-older-idle", status="idle")
    queue.register_worker(
        "w-newer-stopped", worker_version="durable-worker-v1", pid=1002, host="host-a"
    )
    queue.heartbeat_worker("w-newer-stopped", status="idle")
    queue.unregister_worker("w-newer-stopped")

    t0 = datetime.now(UTC)
    with database.transaction(immediate=True) as conn:
        conn.execute(
            "UPDATE worker_heartbeats SET last_seen_at = ? WHERE worker_id = ?",
            ((t0 - timedelta(seconds=10)).isoformat(), "w-older-idle"),
        )
        conn.execute(
            "UPDATE worker_heartbeats SET last_seen_at = ? WHERE worker_id = ?",
            ((t0 - timedelta(seconds=2)).isoformat(), "w-newer-stopped"),
        )

    app = create_app(Settings(data_root=runtime_root, api_token="synthetic-secret"))
    with TestClient(app) as client:
        ready_resp = client.get("/ready")
        assert ready_resp.status_code == 200
        assert ready_resp.json()["status"] == "not_ready"
        assert ready_resp.json()["worker"]["worker_id"] == "w-newer-stopped"

        # Counterexample 2 (P1.1): moving the stopped worker's heartbeat to 2020 with
        # started_at='unknown' makes /ready recover to ready via the idle worker while
        # neither /ready nor /health ever returns HTTP 500.
        with database.transaction(immediate=True) as conn:
            conn.execute(
                "UPDATE worker_heartbeats SET started_at = 'unknown', last_seen_at = ? "
                "WHERE worker_id = ?",
                ("2020-01-01T00:00:00+00:00", "w-newer-stopped"),
            )
        ready_with_2020_stopped = client.get("/ready")
        health_with_2020_stopped = client.get("/health")
        assert ready_with_2020_stopped.status_code == 200
        assert ready_with_2020_stopped.json()["status"] == "ready"
        assert ready_with_2020_stopped.json()["worker"]["worker_id"] == "w-older-idle"
        assert health_with_2020_stopped.status_code == 200

        with database.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO worker_heartbeats "
                "(worker_id, status, started_at, last_seen_at, worker_version, pid, host) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "w-legacy-2020",
                    "stopped",
                    "unknown",
                    "2020-01-01T00:00:00+00:00",
                    "durable-worker-v1",
                    999,
                    "old-host",
                ),
            )
            conn.execute(
                "UPDATE worker_heartbeats SET status = 'idle', last_seen_at = ? WHERE worker_id = ?",
                (t0.isoformat(), "w-newer-stopped"),
            )

        ready_ok = client.get("/ready")
        health_ok = client.get("/health")
        assert ready_ok.status_code == 200
        assert ready_ok.json()["status"] == "ready"
        assert health_ok.status_code == 200

        # Even if only the corrupt stopped 2020 row remains, diagnostics /health returns unknown started_at (not 500).
        with database.transaction(immediate=True) as conn:
            conn.execute("DELETE FROM worker_heartbeats WHERE worker_id != 'w-legacy-2020'")
        health_legacy_only = client.get("/health")
        ready_legacy_only = client.get("/ready")
        assert health_legacy_only.status_code == 200
        assert health_legacy_only.json()["workers"][0]["started_at"] is None
        assert ready_legacy_only.status_code == 200
        assert ready_legacy_only.json()["status"] == "not_ready"


def test_worker_registration_skips_corrupt_or_naive_existing_heartbeat_and_keeps_db_errors(
    tmp_path: Path,
    caplog,
) -> None:
    import logging
    import sqlite3

    import pytest

    database = SqliteDatabase(tmp_path / "trading_max.db", migrations_dir=MIGRATIONS)
    queue = SqliteJobQueue(database)

    # Counterexample (P1.2): existing idle rows with invalid ('unknown') or naive timestamps
    # must not abort new worker registration.
    with database.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO worker_heartbeats "
            "(worker_id, status, started_at, last_seen_at, worker_version, pid, host) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("w-corrupt-time", "idle", "unknown", "unknown", "durable-worker-v1", 111, "host-a"),
        )
        conn.execute(
            "INSERT INTO worker_heartbeats "
            "(worker_id, status, started_at, last_seen_at, worker_version, pid, host) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "w-naive-time",
                "idle",
                "2026-12-03T08:00:00",
                "2026-12-03T08:00:00",
                "durable-worker-v1",
                112,
                "host-a",
            ),
        )

    build = RuntimeBuildInfo(
        version="1.97.10",
        git_commit="1111222233334444555566667777888899990000",
        build_time="2026-12-03T07:00:00Z",
    )
    caplog.set_level(logging.WARNING)
    queue.register_worker(
        "w-recovered",
        worker_version=LIVE_LANE_WORKER_VERSION,
        pid=2222,
        host="host-a",
        lease_seconds=300,
        build_info=build,
    )
    queue.heartbeat_worker("w-recovered", status="idle")
    queue.register_worker(
        "w-recovered-live",
        worker_version="durable-worker-v1",
        pid=2222,
        host="host-a",
        lease_seconds=300,
        build_info=build,
    )
    queue.heartbeat_worker("w-recovered-live", status="idle")

    # Verify the newly registered worker and its subsequent heartbeat are persisted and healthy.
    assert "ignoring invalid worker heartbeat timestamp" in caplog.text
    with database.read() as conn:
        row = conn.execute(
            "SELECT worker_id, status, pid FROM worker_heartbeats WHERE worker_id = ?",
            ("w-recovered",),
        ).fetchone()
    assert row is not None and row["status"] == "idle" and row["pid"] == 2222

    # Diagnostics workers_health() sorts valid timestamps ahead of unparseable ones;
    # 1.97.10 worker_health() must not raise even if the SQL LIMIT 1 row has 'unknown'.
    workers = queue.workers_health()
    assert workers[0]["worker_id"] == "w-recovered"
    assert workers[0]["healthy"] is True
    assert queue.worker_health() is not None

    sqlite_map = json.loads(
        (tmp_path / "runtime" / "worker-sqlite.json").read_text(encoding="utf-8")
    )
    assert "w-recovered" in sqlite_map["workers"]
    runtime_map = json.loads(
        (tmp_path / "runtime" / "worker-runtime.json").read_text(encoding="utf-8")
    )
    assert runtime_map["workers"]["w-recovered"]["version"] == "1.97.10"

    # Real database errors must still propagate.
    with database.transaction(immediate=True) as conn:
        conn.execute("DROP TABLE worker_heartbeats")
    with pytest.raises(sqlite3.OperationalError):
        queue.register_worker("w-should-fail", worker_version="durable-worker-v1")
    database.close()


def test_api_health_exposes_running_web_runtime_and_unknown_semantics(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    import os
    import socket

    runtime_root, _database, _queue = _seed_api(research_root, tmp_path, typed_fixture, monkeypatch)
    monkeypatch.setenv("TRADING_MAX_BUILD_VERSION", "1.97.10")
    monkeypatch.setenv("TRADING_MAX_BUILD_COMMIT", "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111")
    monkeypatch.setenv("TRADING_MAX_BUILD_TIME", "2026-12-03T08:00:00Z")

    app = create_app(Settings(data_root=runtime_root, api_token="synthetic-secret"))
    web_runtime_file = runtime_root / "runtime" / "web-runtime.json"
    web_runtime_file.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)

    with TestClient(app) as client:
        # Missing -> unknown (web: null)
        assert client.get("/health").json()["web"] is None

        # Live running Web process -> exposed on FastAPI /health
        live_record = {
            "schema": 1,
            "status": "running",
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "started_at": (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
            "last_seen_at": now.isoformat().replace("+00:00", "Z"),
            "version": "1.97.9",
            "git_commit": "bbbb2222bbbb2222bbbb2222bbbb2222bbbb2222",
            "build_time": "2026-12-03T07:00:00Z",
            "build_id": "web-build-1979",
        }
        web_runtime_file.write_text(json.dumps(live_record), encoding="utf-8")
        resp = client.get("/health")
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["api"]["version"] == "1.97.10"
        assert payload["web"] == {
            "version": "1.97.9",
            "gitCommit": "bbbb2222bbbb2222bbbb2222bbbb2222bbbb2222",
            "buildTime": "2026-12-03T07:00:00Z",
            "startedAt": live_record["started_at"],
            "buildId": "web-build-1979",
        }

        # Clean exit (status != 'running') -> unknown (web: null)
        web_runtime_file.write_text(
            json.dumps({**live_record, "status": "stopped"}), encoding="utf-8"
        )
        assert client.get("/health").json()["web"] is None

        # Stale heartbeat (>120s) -> unknown (web: null)
        web_runtime_file.write_text(
            json.dumps(
                {
                    **live_record,
                    "last_seen_at": (now - timedelta(seconds=300))
                    .isoformat()
                    .replace("+00:00", "Z"),
                }
            ),
            encoding="utf-8",
        )
        assert client.get("/health").json()["web"] is None

        # Dead PID on same host (e.g. SIGKILL) -> unknown (web: null)
        dead_pid = 2_000_000_001
        web_runtime_file.write_text(json.dumps({**live_record, "pid": dead_pid}), encoding="utf-8")
        assert client.get("/health").json()["web"] is None

        # Corrupt JSON / naive timestamp / symlink -> unknown (web: null), never 500
        web_runtime_file.write_text("{corrupt", encoding="utf-8")
        assert client.get("/health").json()["web"] is None
        web_runtime_file.write_text(
            json.dumps({**live_record, "last_seen_at": "2026-12-03T08:00:00"}), encoding="utf-8"
        )
        assert client.get("/health").json()["web"] is None
        web_runtime_file.unlink()
        outside = tmp_path / "outside.json"
        outside.write_text(json.dumps(live_record), encoding="utf-8")
        web_runtime_file.symlink_to(outside)
        assert client.get("/health").json()["web"] is None


def test_worker_overflowing_utc_timestamps_never_fail_ready_health_or_registration(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
    caplog,
) -> None:
    import logging

    runtime_root, database, queue = _seed_api(research_root, tmp_path, typed_fixture, monkeypatch)
    build = RuntimeBuildInfo(
        version="1.97.10",
        git_commit="1111222233334444555566667777888899990000",
        build_time="2026-12-03T07:00:00Z",
    )
    queue.register_worker(
        "w-overflow",
        worker_version="durable-worker-v1",
        pid=3001,
        host="host-a",
        lease_seconds=300,
        build_info=build,
    )
    queue.heartbeat_worker("w-overflow", status="idle")

    app = create_app(Settings(data_root=runtime_root, api_token="synthetic-secret"))
    with TestClient(app) as client:
        for boundary_started_at in (
            "0001-01-01T00:00:00+01:00",
            "9999-12-31T23:59:59.999999-01:00",
        ):
            with database.transaction(immediate=True) as conn:
                conn.execute(
                    "UPDATE worker_heartbeats SET started_at = ? WHERE worker_id = ?",
                    (boundary_started_at, "w-overflow"),
                )
            ready = client.get("/ready")
            health = client.get("/health")
            assert ready.status_code == 200
            assert ready.json()["status"] == "ready"
            assert ready.json()["worker"]["healthy"] is True
            assert ready.json()["worker"]["started_at"] is None
            assert health.status_code == 200
            payload = health.json()
            assert payload["worker"]["healthy"] is True
            assert payload["worker"]["started_at"] is None
            assert payload["workers"][0]["started_at"] is None
            assert payload["workers"][0]["lanes"][0]["started_at"] is None

        # Overflowing last_seen_at in existing rows and queued jobs must also degrade cleanly.
        with database.transaction(immediate=True) as conn:
            conn.execute(
                "UPDATE worker_heartbeats SET last_seen_at = ? WHERE worker_id = ?",
                ("0001-01-01T00:00:00+01:00", "w-overflow"),
            )
            conn.execute(
                "INSERT INTO jobs (job_id, scope, trigger, skip_sync, tickers_json, status, "
                "attempts, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "job-overflow-created",
                    "all",
                    "on_demand",
                    0,
                    "[]",
                    "queued",
                    0,
                    "9999-12-31T23:59:59-01:00",
                ),
            )
        health_bad_last_seen = client.get("/health")
        ready_bad_last_seen = client.get("/ready")
        assert health_bad_last_seen.status_code == 200
        assert health_bad_last_seen.json()["worker"]["last_seen_at"] is None
        assert health_bad_last_seen.json()["worker"]["healthy"] is False
        main_lane = next(
            lane for lane in health_bad_last_seen.json()["queueLanes"] if lane["lane"] == "main"
        )
        assert main_lane["queued"] == 1
        assert main_lane["oldestQueuedAt"] is None
        assert main_lane["oldestQueuedAgeSeconds"] is None
        assert ready_bad_last_seen.status_code == 200
        assert ready_bad_last_seen.json()["status"] == "not_ready"

        caplog.set_level(logging.WARNING)
        queue.register_worker(
            "w-after-overflow",
            worker_version="durable-worker-v1",
            pid=3002,
            host="host-a",
            lease_seconds=300,
            build_info=build,
        )
        queue.heartbeat_worker("w-after-overflow", status="idle")
        assert "ignoring invalid worker heartbeat timestamp" in caplog.text
        assert client.get("/ready").json()["status"] == "ready"
        assert client.get("/health").status_code == 200


def test_web_runtime_boundary_pid_overflowing_timestamps_and_future_heartbeats_degrade_to_null(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    import os
    import socket

    runtime_root, _database, queue = _seed_api(research_root, tmp_path, typed_fixture, monkeypatch)
    monkeypatch.setenv("TRADING_MAX_BUILD_VERSION", "1.97.10")
    monkeypatch.setenv("TRADING_MAX_BUILD_COMMIT", "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111")
    monkeypatch.setenv("TRADING_MAX_BUILD_TIME", "2026-12-03T08:00:00Z")

    queue.register_worker("w-healthy", worker_version="durable-worker-v1", pid=4101, host="host-a")
    queue.heartbeat_worker("w-healthy", status="idle")

    app = create_app(Settings(data_root=runtime_root, api_token="synthetic-secret"))
    web_runtime_file = runtime_root / "runtime" / "web-runtime.json"
    web_runtime_file.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)

    live_record = {
        "schema": 1,
        "status": "running",
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "started_at": (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
        "last_seen_at": now.isoformat().replace("+00:00", "Z"),
        "version": "1.97.9",
        "git_commit": "bbbb2222bbbb2222bbbb2222bbbb2222bbbb2222",
        "build_time": "2026-12-03T07:00:00Z",
        "build_id": "web-build-1979",
    }

    bad_records = [
        # Oversized PID on same host and different host -> must never raise OverflowError in os.kill.
        {**live_record, "pid": 2**40},
        {**live_record, "pid": 2**31},
        {**live_record, "pid": 2**40, "host": "old-host.example"},
        # Unrepresentable UTC conversions on last_seen_at and started_at.
        {**live_record, "last_seen_at": "0001-01-01T00:00:00+01:00"},
        {**live_record, "last_seen_at": "9999-12-31T23:59:59-01:00"},
        {**live_record, "started_at": "0001-01-01T00:00:00+01:00"},
        {**live_record, "started_at": "9999-12-31T23:59:59-01:00"},
        # Future heartbeat beyond clock skew tolerance on an old host -> must not count as fresh.
        {
            **live_record,
            "host": "old-host.example",
            "last_seen_at": (now + timedelta(days=300)).isoformat().replace("+00:00", "Z"),
        },
        {
            **live_record,
            "host": "old-host.example",
            "last_seen_at": (now + timedelta(seconds=60)).isoformat().replace("+00:00", "Z"),
        },
    ]

    with TestClient(app) as client:
        for bad_record in bad_records:
            web_runtime_file.write_text(json.dumps(bad_record), encoding="utf-8")
            health = client.get("/health")
            ready = client.get("/ready")
            assert health.status_code == 200
            payload = health.json()
            assert payload["web"] is None
            assert payload["api"]["version"] == "1.97.10"
            assert payload["worker"]["worker_id"] == "w-healthy"
            assert ready.status_code == 200
            assert ready.json()["status"] == "ready"

        # Small future clock skew within tolerance remains valid.
        web_runtime_file.write_text(
            json.dumps(
                {
                    **live_record,
                    "last_seen_at": (now + timedelta(seconds=2)).isoformat().replace("+00:00", "Z"),
                }
            ),
            encoding="utf-8",
        )
        ok_health = client.get("/health")
        assert ok_health.status_code == 200
        assert ok_health.json()["web"]["version"] == "1.97.9"
