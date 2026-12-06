from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from trading_max.application import StageRegistry, StageResult
from trading_max.infrastructure import SqliteDatabase, SqliteJobQueue
from trading_max.infrastructure.sqlite_version import SqliteRuntimeInfo, evaluate_sqlite_version

from services.api.trading_max_api import app as app_module
from services.api.trading_max_api import worker_main
from services.api.trading_max_api.app import create_app
from services.api.trading_max_api.artifacts import ArtifactStore
from services.api.trading_max_api.config import Settings
from services.api.trading_max_api.logging_setup import managed_process_output
from services.api.trading_max_api.routes import system as system_routes
from services.api.trading_max_api.settings import MIGRATIONS

AFFECTED_SOURCE_ID = "2025-07-30 19:33:53 synthetic-3504-source-id"
SAFE_SOURCE_ID = "2026-04-09 00:00:00 synthetic-3531-source-id"
OFFICIAL_3446_BACKPORT_ID = (
    "2026-03-05 01:38:19 863c171b76cd36e0c71662d4a50d84da531cc7fbead893d02459577febdf6396"
)
OFFICIAL_3507_BACKPORT_ID = (
    "2026-03-05 01:44:06 c7facf7ac58d2cdac619a2da838c5fd5c5270f52b3458c7881b5a4fca1ca4791"
)


def _api_sqlite_payload(info: SqliteRuntimeInfo) -> dict[str, object]:
    return {
        "version": info.version,
        "sourceId": info.source_id,
        "status": info.status,
        "allowed": info.allowed,
        "reason": info.reason,
    }


@pytest.mark.parametrize(
    ("info", "expected_level"),
    [
        (evaluate_sqlite_version("3.53.1", SAFE_SOURCE_ID), "INFO"),
        (evaluate_sqlite_version("3.50.4", AFFECTED_SOURCE_ID), "WARNING"),
        (evaluate_sqlite_version("3.44.6", OFFICIAL_3446_BACKPORT_ID), "INFO"),
        (evaluate_sqlite_version("3.50.7", OFFICIAL_3507_BACKPORT_ID), "INFO"),
        (evaluate_sqlite_version("not-a-version", SAFE_SOURCE_ID), "WARNING"),
    ],
)
def test_api_health_readiness_and_startup_log_report_sqlite_without_refusing(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
    caplog,
    info: SqliteRuntimeInfo,
    expected_level: str,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    monkeypatch.setattr(app_module, "get_sqlite_runtime_info", lambda: info)
    monkeypatch.setattr(system_routes, "get_sqlite_runtime_info", lambda: info)
    monkeypatch.setattr(
        "trading_max.infrastructure.job_queue.get_sqlite_runtime_info",
        lambda: info,
    )

    caplog.set_level(logging.INFO)
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="synthetic-secret",
            embedded_worker=True,
        )
    )
    caplog.clear()
    with TestClient(app) as client:
        startup_records = [
            record for record in caplog.records if record.getMessage() == "api sqlite runtime"
        ]
        assert len(startup_records) == 1
        assert startup_records[0].levelname == expected_level
        assert startup_records[0].sqlite_version == info.version
        assert startup_records[0].sqlite_source_id == info.source_id

        health = client.get("/health")
        ready = client.get("/ready")

    assert health.status_code == 200
    assert ready.status_code == 200
    health_json = health.json()
    ready_json = ready.json()
    assert health_json["status"] == "ok"
    assert ready_json["status"] == "ready"
    expected_api_sqlite = _api_sqlite_payload(info)
    assert health_json["sqlite"] == expected_api_sqlite
    assert ready_json["sqlite"] == expected_api_sqlite
    assert health_json["worker"]["sqlite"] == expected_api_sqlite
    assert ready_json["worker"]["sqlite"] == expected_api_sqlite


def test_api_logs_sqlite_even_when_store_is_empty(tmp_path: Path, monkeypatch, caplog) -> None:
    info = evaluate_sqlite_version("3.50.4", AFFECTED_SOURCE_ID)
    monkeypatch.setattr(app_module, "get_sqlite_runtime_info", lambda: info)
    monkeypatch.setattr(system_routes, "get_sqlite_runtime_info", lambda: info)

    app = create_app(Settings(data_root=tmp_path / "empty", api_token="synthetic-secret"))
    caplog.set_level(logging.INFO)
    caplog.clear()
    with TestClient(app) as client:
        startup_records = [
            record for record in caplog.records if record.getMessage() == "api sqlite runtime"
        ]
        assert len(startup_records) == 1
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "degraded"
        assert health.json()["sqlite"]["version"] == "3.50.4"
        assert health.json()["sqlite"]["allowed"] is False


def test_mixed_api_and_worker_sqlite_versions_stay_distinct_in_health_and_ready(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    api_info = evaluate_sqlite_version("3.53.1", SAFE_SOURCE_ID)
    worker_info = evaluate_sqlite_version("3.50.4", AFFECTED_SOURCE_ID)

    db = SqliteDatabase(tmp_path / "runtime" / "trading_max.db", migrations_dir=MIGRATIONS)
    queue = SqliteJobQueue(db)
    queue.register_worker(
        "separate-worker",
        worker_version="durable-worker-v1",
        sqlite_info=worker_info,
    )
    queue.heartbeat_worker("separate-worker", status="idle")
    db.close()

    monkeypatch.setattr(app_module, "get_sqlite_runtime_info", lambda: api_info)
    monkeypatch.setattr(system_routes, "get_sqlite_runtime_info", lambda: api_info)
    app = create_app(
        Settings(
            data_root=tmp_path / "runtime",
            api_token="synthetic-secret",
            embedded_worker=False,
        )
    )
    with TestClient(app) as client:
        health = client.get("/health").json()
        ready = client.get("/ready").json()

    assert ready["status"] == "ready"
    assert health["sqlite"] == _api_sqlite_payload(api_info)
    assert ready["sqlite"] == _api_sqlite_payload(api_info)
    assert health["worker"]["sqlite"] == _api_sqlite_payload(worker_info)
    assert ready["worker"]["sqlite"] == _api_sqlite_payload(worker_info)
    assert "source_id" not in health["worker"]["sqlite"]


def test_worker_health_reports_unknown_when_state_file_missing_stale_or_unwritable(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    runtime_root = tmp_path / "runtime"
    store = ArtifactStore(runtime_root)
    typed_fixture(research_root, store)
    api_info = evaluate_sqlite_version("3.53.1", SAFE_SOURCE_ID)
    worker_info = evaluate_sqlite_version("3.50.4", AFFECTED_SOURCE_ID)
    monkeypatch.setattr(app_module, "get_sqlite_runtime_info", lambda: api_info)
    monkeypatch.setattr(system_routes, "get_sqlite_runtime_info", lambda: api_info)

    db = SqliteDatabase(runtime_root / "trading_max.db", migrations_dir=MIGRATIONS)
    queue = SqliteJobQueue(db)
    queue.register_worker(
        "worker-main",
        worker_version="durable-worker-v1",
        pid=1001,
        sqlite_info=worker_info,
    )
    queue.heartbeat_worker("worker-main", status="idle")
    queue.register_worker(
        "worker-main-live",
        worker_version="durable-worker-v1",
        pid=1001,
        sqlite_info=worker_info,
    )
    queue.heartbeat_worker("worker-main-live", status="idle")

    state_file = runtime_root / "runtime" / "worker-sqlite.json"
    assert state_file.is_file()
    assert state_file.stat().st_mode & 0o777 == 0o600
    assert not list(state_file.parent.glob(".pending-*"))
    written = json.loads(state_file.read_text(encoding="utf-8"))
    assert set(written["workers"]) == {"worker-main", "worker-main-live"}
    assert queue.worker_health()["sqlite"] == worker_info.to_dict()

    # Stale PID mismatch -> unknown, never falls back to API SQLite.
    stale_pid = json.loads(state_file.read_text(encoding="utf-8"))
    stale_pid["workers"]["worker-main"]["pid"] = 9999
    state_file.write_text(json.dumps(stale_pid), encoding="utf-8")
    assert queue.worker_health()["sqlite"] is None

    # Stale start-time mismatch -> unknown.
    stale_started = json.loads(state_file.read_text(encoding="utf-8"))
    stale_started["workers"]["worker-main"]["pid"] = 1001
    stale_started["workers"]["worker-main"]["started_at"] = "2020-01-01T00:00:00+00:00"
    state_file.write_text(json.dumps(stale_started), encoding="utf-8")
    assert queue.worker_health()["sqlite"] is None

    # Corrupt file -> unknown, does not raise.
    state_file.write_text("{corrupt", encoding="utf-8")
    assert queue.worker_health()["sqlite"] is None

    # Missing file -> unknown, API stays ready.
    state_file.unlink()
    assert queue.worker_health()["sqlite"] is None

    # Unwritable directory (even if holding an earlier valid file) -> registration succeeds,
    # stale prior record does not match new registration, and API reports unknown without failing.
    queue.register_worker(
        "worker-main",
        worker_version="durable-worker-v1",
        pid=1002,
        sqlite_info=api_info,
    )
    assert queue.worker_health()["sqlite"] == api_info.to_dict()
    state_dir = state_file.parent
    state_dir.chmod(0o500)
    try:
        queue.register_worker(
            "worker-main",
            worker_version="durable-worker-v1",
            pid=1003,
            sqlite_info=worker_info,
        )
        queue.heartbeat_worker("worker-main", status="idle")
        assert queue.worker_health()["sqlite"] is None

        app = create_app(
            Settings(
                data_root=runtime_root,
                api_token="synthetic-secret",
                embedded_worker=False,
            )
        )
        with TestClient(app) as client:
            health = client.get("/health")
            ready = client.get("/ready")
        assert health.status_code == 200
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"
        assert health.json()["sqlite"] == _api_sqlite_payload(api_info)
        assert health.json()["worker"]["sqlite"] is None
        assert ready.json()["worker"]["sqlite"] is None
    finally:
        state_dir.chmod(0o700)
        db.close()


def test_worker_health_returns_sqlite_only_while_live_and_fresh(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    from trading_max.infrastructure import job_queue

    runtime_root = tmp_path / "runtime"
    store = ArtifactStore(runtime_root)
    typed_fixture(research_root, store)
    api_info = evaluate_sqlite_version("3.53.1", SAFE_SOURCE_ID)
    worker_info = evaluate_sqlite_version("3.50.4", AFFECTED_SOURCE_ID)
    monkeypatch.setattr(app_module, "get_sqlite_runtime_info", lambda: api_info)
    monkeypatch.setattr(system_routes, "get_sqlite_runtime_info", lambda: api_info)

    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(job_queue, "_now", lambda: now)

    db = SqliteDatabase(runtime_root / "trading_max.db", migrations_dir=MIGRATIONS)
    queue = SqliteJobQueue(db)
    queue.register_worker(
        "separate-worker",
        worker_version="durable-worker-v1",
        pid=2001,
        sqlite_info=worker_info,
    )
    queue.heartbeat_worker("separate-worker", status="idle")
    state_file = runtime_root / "runtime" / "worker-sqlite.json"
    assert state_file.is_file()
    saved_state = state_file.read_bytes()

    app = create_app(
        Settings(
            data_root=runtime_root,
            api_token="synthetic-secret",
            embedded_worker=False,
        )
    )
    with TestClient(app) as client:
        live_health = client.get("/health").json()
        live_ready = client.get("/ready").json()
        assert live_health["worker"]["healthy"] is True
        assert live_health["worker"]["sqlite"] == _api_sqlite_payload(worker_info)
        assert live_ready["status"] == "ready"
        assert live_ready["worker"]["sqlite"] == _api_sqlite_payload(worker_info)

        # Real expiry past the 120s window while the matching state file stays intact.
        now = now + timedelta(seconds=121)
        assert state_file.read_bytes() == saved_state
        expired = queue.worker_health()
        assert expired is not None
        assert expired["healthy"] is False
        assert expired["sqlite"] is None
        stale_health = client.get("/health").json()
        stale_ready = client.get("/ready").json()
        assert stale_health["worker"]["healthy"] is False
        assert stale_health["worker"]["sqlite"] is None
        assert stale_ready["status"] == "not_ready"
        assert stale_ready["worker"]["sqlite"] is None

        # Refresh back inside the freshness window, then test normal unregister.
        queue.heartbeat_worker("separate-worker", status="idle")
        assert queue.worker_health()["sqlite"] == worker_info.to_dict()
        assert client.get("/ready").json()["status"] == "ready"

        queue.unregister_worker("separate-worker")
        assert state_file.read_bytes() == saved_state
        stopped = queue.worker_health()
        assert stopped is not None
        assert stopped["status"] == "stopped"
        assert stopped["healthy"] is False
        assert stopped["sqlite"] is None
        stopped_health = client.get("/health").json()
        stopped_ready = client.get("/ready").json()
        assert stopped_health["worker"]["status"] == "stopped"
        assert stopped_health["worker"]["healthy"] is False
        assert stopped_health["worker"]["sqlite"] is None
        assert stopped_ready["status"] == "not_ready"
        assert stopped_ready["worker"]["sqlite"] is None
    db.close()


def test_worker_health_real_wall_clock_expiry_returns_null_sqlite(tmp_path: Path) -> None:
    db = SqliteDatabase(tmp_path / "trading_max.db", migrations_dir=MIGRATIONS)
    queue = SqliteJobQueue(db)
    worker_info = evaluate_sqlite_version("3.50.4", AFFECTED_SOURCE_ID)
    queue.register_worker(
        "wall-clock-worker",
        worker_version="durable-worker-v1",
        pid=2002,
        sqlite_info=worker_info,
    )
    queue.heartbeat_worker("wall-clock-worker", status="idle")
    assert queue.worker_health(max_age_seconds=10)["sqlite"] == worker_info.to_dict()
    time.sleep(0.02)
    expired = queue.worker_health(max_age_seconds=0)
    db.close()
    assert expired is not None
    assert expired["healthy"] is False
    assert expired["sqlite"] is None


def test_worker_sqlite_state_prunes_stopped_history_and_preserves_primary_past_limit(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from trading_max.infrastructure import job_queue

    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
    monkeypatch.setattr(job_queue, "_now", lambda: now)

    db = SqliteDatabase(tmp_path / "trading_max.db", migrations_dir=MIGRATIONS)
    queue = SqliteJobQueue(db)
    primary_info = evaluate_sqlite_version("3.53.1", SAFE_SOURCE_ID)
    secondary_info = evaluate_sqlite_version("3.50.4", AFFECTED_SOURCE_ID)
    state_file = tmp_path / "runtime" / "worker-sqlite.json"

    # Simulate 120 worker lifecycles with fresh 3-lane IDs (> 64 KiB if retained unpruned).
    for round_idx in range(120):
        base = f"ephemeral-run-{round_idx:03d}"
        for suffix in ("", "-live", "-analysis"):
            queue.register_worker(
                base + suffix,
                worker_version=(
                    job_queue.LIVE_LANE_WORKER_VERSION if not suffix else "durable-worker-v1"
                ),
                pid=3000 + round_idx,
                sqlite_info=primary_info,
            )
            queue.heartbeat_worker(base + suffix, status="idle")
        for suffix in ("", "-live", "-analysis"):
            queue.unregister_worker(base + suffix)

    # Also register an expired (un-unregistered) worker to ensure expiry pruning works.
    queue.register_worker(
        "abandoned-worker",
        worker_version="durable-worker-v1",
        pid=4000,
        sqlite_info=secondary_info,
    )
    now = now + timedelta(seconds=121)

    # Now start the active primary worker and verify its identity survives across secondary lanes
    # and even when > 350 simultaneous live workers push total size past 64 KiB.
    queue.register_worker(
        "worker-primary",
        worker_version=job_queue.LIVE_LANE_WORKER_VERSION,
        pid=5000,
        sqlite_info=primary_info,
    )
    queue.heartbeat_worker("worker-primary", status="idle")
    assert state_file.stat().st_size <= job_queue._MAX_WORKER_SQLITE_BYTES
    written_workers = json.loads(state_file.read_text(encoding="utf-8"))["workers"]
    assert set(written_workers) == {"worker-primary"}

    for idx in range(340):
        queue.register_worker(
            f"concurrent-{idx:03d}-live",
            worker_version="durable-worker-v1",
            pid=6000 + idx,
            sqlite_info=secondary_info,
        )
        assert state_file.stat().st_size <= job_queue._MAX_WORKER_SQLITE_BYTES

    queue.register_worker(
        "worker-primary-live",
        worker_version="durable-worker-v1",
        pid=5000,
        sqlite_info=primary_info,
    )
    queue.heartbeat_worker("worker-primary-live", status="idle")

    assert state_file.stat().st_size <= job_queue._MAX_WORKER_SQLITE_BYTES
    final_workers = json.loads(state_file.read_text(encoding="utf-8"))["workers"]
    assert "worker-primary" in final_workers
    assert "worker-primary-live" in final_workers
    assert "abandoned-worker" not in final_workers
    health = queue.worker_health()
    assert health is not None
    assert health["worker_id"] == "worker-primary"
    assert health["healthy"] is True
    assert health["sqlite"] == primary_info.to_dict()
    with db.read() as conn:
        heartbeat_rows = conn.execute("SELECT COUNT(*) FROM worker_heartbeats").fetchone()[0]
    assert heartbeat_rows >= 360
    db.close()


def test_worker_telemetry_decode_and_parse_failures_degrade_to_unknown_without_hiding_sqlite_errors(
    research_root: Path,
    tmp_path: Path,
    typed_fixture,
    monkeypatch,
) -> None:
    from trading_max.infrastructure import job_queue

    runtime_root = tmp_path / "runtime"
    store = ArtifactStore(runtime_root)
    typed_fixture(research_root, store)
    api_info = evaluate_sqlite_version("3.53.1", SAFE_SOURCE_ID)
    worker_info = evaluate_sqlite_version("3.50.4", AFFECTED_SOURCE_ID)
    monkeypatch.setattr(app_module, "get_sqlite_runtime_info", lambda: api_info)
    monkeypatch.setattr(system_routes, "get_sqlite_runtime_info", lambda: api_info)

    db = SqliteDatabase(runtime_root / "trading_max.db", migrations_dir=MIGRATIONS)
    queue = SqliteJobQueue(db)
    queue.register_worker(
        "worker-main",
        worker_version="durable-worker-v1",
        pid=7001,
        sqlite_info=worker_info,
    )
    queue.heartbeat_worker("worker-main", status="idle")
    state_file = runtime_root / "runtime" / "worker-sqlite.json"

    # 1. Real deeply nested JSON triggering RecursionError in json.loads (< 64 KiB).
    state_file.write_text("[" * 2000 + "]" * 2000, encoding="utf-8")
    assert queue.worker_health()["sqlite"] is None

    # 2. Overlong numeric integer field triggering int_max_str_digits ValueError in json.loads.
    state_file.write_text(
        '{"schema":1,"workers":{"worker-main":{"pid":' + "9" * 5000 + "}}}",
        encoding="utf-8",
    )
    assert queue.worker_health()["sqlite"] is None

    # 3. Overlong numeric version field inside matching entry -> unknown, never raises.
    valid_row = queue.worker_health()
    state_file.write_text(
        json.dumps(
            {
                "schema": 1,
                "workers": {
                    "worker-main": {
                        "worker_id": "worker-main",
                        "pid": 7001,
                        "started_at": valid_row["started_at"].isoformat(),
                        "version": "3." + "0" * 5000 + ".1",
                        "source_id": SAFE_SOURCE_ID,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert queue.worker_health()["sqlite"] is None

    # 4. Fault-injected RecursionError on job_queue.json.loads at read, startup/register,
    # health and /ready (without mutating stdlib json for unrelated callers).
    real_json = json
    with monkeypatch.context() as patched:
        patched.setattr(
            job_queue,
            "json",
            SimpleNamespace(
                loads=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                    RecursionError("json depth limit")
                ),
                dumps=real_json.dumps,
            ),
        )
        assert queue.worker_health()["sqlite"] is None

        app = create_app(
            Settings(
                data_root=runtime_root,
                api_token="synthetic-secret",
                embedded_worker=False,
            )
        )
        with TestClient(app) as client:
            health = client.get("/health")
            ready = client.get("/ready")
        assert health.status_code == 200
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"
        assert health.json()["sqlite"] == _api_sqlite_payload(api_info)
        assert health.json()["worker"]["sqlite"] is None
        assert ready.json()["worker"]["sqlite"] is None

        # Registration succeeds and writes worker_heartbeats even when existing file fails decode.
        queue.register_worker(
            "worker-second",
            worker_version="durable-worker-v1",
            pid=7002,
            sqlite_info=worker_info,
        )
        queue.heartbeat_worker("worker-second", status="idle")
        with db.read() as conn:
            row = conn.execute(
                "SELECT worker_id, pid FROM worker_heartbeats WHERE worker_id = 'worker-second'"
            ).fetchone()
        assert row is not None and row["pid"] == 7002

    # Once decoder fault clears, the newly written file is valid and readable again.
    assert queue.worker_health()["worker_id"] == "worker-second"
    assert queue.worker_health()["sqlite"] == worker_info.to_dict()

    # 5. Fault-injected RecursionError during job_queue.json.dumps at write -> registration commits.
    with monkeypatch.context() as patched:
        patched.setattr(
            job_queue,
            "json",
            SimpleNamespace(
                loads=real_json.loads,
                dumps=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                    RecursionError("encode depth limit")
                ),
            ),
        )
        queue.register_worker(
            "worker-third",
            worker_version="durable-worker-v1",
            pid=7003,
            sqlite_info=worker_info,
        )
        queue.heartbeat_worker("worker-third", status="idle")
    assert queue.worker_health()["worker_id"] == "worker-third"
    assert queue.worker_health()["sqlite"] is None

    # 6. Fault-injected error inside evaluate_sqlite_version at read -> unknown, not 500.
    state_file.write_text(
        json.dumps(
            {
                "schema": 1,
                "workers": {
                    "worker-third": {
                        "worker_id": "worker-third",
                        "pid": 7003,
                        "started_at": queue.worker_health()["started_at"].isoformat(),
                        "version": "3.53.1",
                        "source_id": SAFE_SOURCE_ID,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    with monkeypatch.context() as patched:
        patched.setattr(
            job_queue,
            "evaluate_sqlite_version",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("bad version field")),
        )
        assert queue.worker_health()["sqlite"] is None

    # 7. Real SQLite business errors must still surface rather than being hidden.
    with db.transaction(immediate=True) as conn:
        conn.execute("DROP TABLE worker_heartbeats")
    with pytest.raises(sqlite3.OperationalError):
        queue.register_worker("worker-broken-db", worker_version="durable-worker-v1")
    with pytest.raises(sqlite3.OperationalError):
        queue.worker_health()
    db.close()


def test_worker_health_handles_legacy_heartbeat_without_state_file(tmp_path: Path) -> None:
    db = SqliteDatabase(tmp_path / "trading_max.db", migrations_dir=MIGRATIONS)
    with db.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO worker_heartbeats "
            "(worker_id, status, started_at, last_seen_at, worker_version, pid, host) "
            "VALUES ('legacy', 'idle', '2026-12-01T00:00:00+00:00', "
            "'2099-01-01T00:00:00+00:00', 'durable-worker-v1', 1, 'synthetic-host')"
        )
    health = SqliteJobQueue(db).worker_health()
    db.close()
    assert health is not None
    assert health["sqlite"] is None


@pytest.mark.parametrize(
    ("info", "expected_level"),
    [
        (evaluate_sqlite_version("3.53.1", SAFE_SOURCE_ID), "INFO"),
        (evaluate_sqlite_version("3.50.4", AFFECTED_SOURCE_ID), "WARNING"),
        (evaluate_sqlite_version("3.44.6", OFFICIAL_3446_BACKPORT_ID), "INFO"),
        (evaluate_sqlite_version("3.50.7", OFFICIAL_3507_BACKPORT_ID), "INFO"),
        (evaluate_sqlite_version("not-a-version", SAFE_SOURCE_ID), "WARNING"),
    ],
)
def test_worker_main_logs_sqlite_once_at_start_and_continues(
    tmp_path: Path,
    monkeypatch,
    caplog,
    info: SqliteRuntimeInfo,
    expected_level: str,
) -> None:
    class _StubStage:
        name = "synthetic.stage"
        version = "v1"
        required_for = frozenset({"accounts"})
        dependencies: tuple[str, ...] = ()

        def run(self, _context):
            return StageResult()

    class _StubRuntime:
        def __init__(self, *_args, **_kwargs):
            pass

        def registry(self) -> StageRegistry:
            return StageRegistry([_StubStage()])

    stop_handlers = []
    monkeypatch.setattr("trading_max.application.TypedWorkerRuntime", _StubRuntime)
    monkeypatch.setattr(worker_main, "get_sqlite_runtime_info", lambda: info)
    monkeypatch.setattr(
        "trading_max.infrastructure.job_queue.get_sqlite_runtime_info",
        lambda: info,
    )
    monkeypatch.setattr(
        worker_main.signal,
        "signal",
        lambda _sig, handler: stop_handlers.append(handler),
    )

    def stop_soon():
        db_check = SqliteDatabase(tmp_path / "trading_max.db", migrations_dir=MIGRATIONS)
        queue_check = SqliteJobQueue(db_check)
        try:
            while True:
                if stop_handlers:
                    live_health = queue_check.worker_health()
                    if live_health is not None and live_health["healthy"]:
                        assert live_health["sqlite"] == info.to_dict()
                        break
                threading.Event().wait(0.01)
        finally:
            db_check.close()
        stop_handlers[0](None, None)

    stopper = threading.Thread(target=stop_soon, daemon=True)
    stopper.start()
    caplog.set_level(logging.INFO)
    caplog.clear()
    worker_main._run_typed_worker(
        Settings(
            data_root=tmp_path,
            worker_poll_seconds=0.05,
            llm_analysis_enabled=False,
            llm_provider="fake",
        )
    )
    stopper.join(timeout=5)

    worker_logs = [
        record for record in caplog.records if record.getMessage() == "worker sqlite runtime"
    ]
    assert len(worker_logs) == 1
    assert worker_logs[0].levelname == expected_level
    assert worker_logs[0].sqlite_version == info.version
    assert worker_logs[0].sqlite_source_id == info.source_id

    db = SqliteDatabase(tmp_path / "trading_max.db", migrations_dir=MIGRATIONS)
    recorded = SqliteJobQueue(db).worker_health()
    db.close()
    assert recorded is not None
    assert recorded["status"] == "stopped"
    assert recorded["healthy"] is False
    assert recorded["sqlite"] is None


def test_worker_main_starts_even_when_telemetry_file_triggers_recursion_error(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class _StubStage:
        name = "synthetic.stage"
        version = "v1"
        required_for = frozenset({"accounts"})
        dependencies: tuple[str, ...] = ()

        def run(self, _context):
            return StageResult()

    class _StubRuntime:
        def __init__(self, *_args, **_kwargs):
            pass

        def registry(self) -> StageRegistry:
            return StageRegistry([_StubStage()])

    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(parents=True)
    (runtime_dir / "worker-sqlite.json").write_text("[" * 2000 + "]" * 2000, encoding="utf-8")

    info = evaluate_sqlite_version("3.53.1", SAFE_SOURCE_ID)
    stop_handlers = []
    monkeypatch.setattr("trading_max.application.TypedWorkerRuntime", _StubRuntime)
    monkeypatch.setattr(worker_main, "get_sqlite_runtime_info", lambda: info)
    monkeypatch.setattr(
        "trading_max.infrastructure.job_queue.get_sqlite_runtime_info",
        lambda: info,
    )
    monkeypatch.setattr(
        worker_main.signal,
        "signal",
        lambda _sig, handler: stop_handlers.append(handler),
    )

    observed_live: list[dict[str, object] | None] = []

    def stop_soon():
        db_check = SqliteDatabase(tmp_path / "trading_max.db", migrations_dir=MIGRATIONS)
        queue_check = SqliteJobQueue(db_check)
        try:
            while True:
                if stop_handlers:
                    live_health = queue_check.worker_health()
                    if live_health is not None and live_health["healthy"]:
                        observed_live.append(live_health)
                        break
                threading.Event().wait(0.01)
        finally:
            db_check.close()
        stop_handlers[0](None, None)

    stopper = threading.Thread(target=stop_soon, daemon=True)
    stopper.start()
    worker_main._run_typed_worker(
        Settings(
            data_root=tmp_path,
            worker_poll_seconds=0.05,
            llm_analysis_enabled=False,
            llm_provider="fake",
        )
    )
    stopper.join(timeout=5)
    assert len(observed_live) == 1
    assert observed_live[0] is not None
    assert observed_live[0]["sqlite"] == info.to_dict()


def test_worker_main_entrypoint_configures_worker_jsonl_log(tmp_path: Path, monkeypatch) -> None:
    info = evaluate_sqlite_version("3.53.1", SAFE_SOURCE_ID)
    monkeypatch.setattr(worker_main, "get_sqlite_runtime_info", lambda: info)
    monkeypatch.setattr(
        worker_main,
        "_run_typed_worker",
        lambda _settings: worker_main.LOGGER.info(
            "worker sqlite runtime",
            extra={"sqlite_version": info.version, "sqlite_source_id": info.source_id},
        ),
    )
    monkeypatch.setenv("TRADING_MAX_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("TRADING_MAX_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("TRADING_MAX_ENV", "development")

    with managed_process_output(service_name=worker_main.WORKER_SERVICE_NAME):
        worker_main.main()
    log_path = tmp_path / "logs" / "trading-max-worker.jsonl"
    assert log_path.is_file()
    entries = [
        json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line
    ]
    assert any(
        entry["service"] == "trading-max-worker"
        and entry["message"] == "worker sqlite runtime"
        and entry["sqlite_version"] == "3.53.1"
        for entry in entries
    )
