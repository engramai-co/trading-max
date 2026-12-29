import sqlite3
from contextlib import closing
from functools import partial
from types import SimpleNamespace

from fastapi import Response
from trading_max.infrastructure import SqliteJobQueue
from trading_max_api.models import UserProfilePatch
from trading_max_api.routes.device_sessions import DeviceRegistration, enroll_device, revoke_session
from trading_max_api.settings import SettingsRepository

from tools import critical_writes


def test_user_commands_commit_with_full_sync(tmp_path, monkeypatch):
    writes = []

    class Probe(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.lstrip().startswith(("INSERT INTO", "UPDATE")):
                writes.append(
                    (
                        sql.split("SET")[0].split("(")[0].strip(),
                        self.in_transaction,
                        self.execute("PRAGMA synchronous").fetchone()[0],
                        self.execute("PRAGMA fullfsync").fetchone()[0],
                    )
                )
            return super().execute(sql, *args)

    monkeypatch.setattr(sqlite3, "connect", partial(sqlite3.connect, factory=Probe))
    with closing(SettingsRepository(tmp_path)) as settings:
        writes.clear()
        settings.update_profile(UserProfilePatch(display_name="Synthetic"))
        settings.save_integration(
            provider="trading212",
            profile="A",
            enabled=False,
            model=None,
            base_url=None,
            credential_fingerprint=None,
            test_status="untested",
        )
        queue = SqliteJobQueue(settings.database)
        job = queue.enqueue("research")
        assert queue.enqueue_watchlist_research(ticker="ABC", stages=(), logs_root=tmp_path) is None
        assert ("INSERT INTO job_events", True, 2, 1) in writes
        queue.cancel(job.job_id)
        state = SimpleNamespace(
            settings=SimpleNamespace(data_root=tmp_path), settings_repository=settings
        )
        request = SimpleNamespace(app=SimpleNamespace(state=state))
        session = enroll_device(
            request, DeviceRegistration(client="web", label="Synthetic"), Response()
        )
        revoke_session(request, session.id)
        assert {
            "UPDATE user_profile",
            "INSERT INTO integration_settings",
            "INSERT INTO jobs",
            "UPDATE jobs",
            "INSERT INTO device_sessions",
            "UPDATE device_sessions",
        } <= {row[0] for row in writes}
        assert not [row for row in writes if row[1:] != (True, 2, 1)]
        assert settings.database.connection.execute("PRAGMA synchronous").fetchone()[0] == 1


def test_write_probe_reopens_and_reconciles():
    report = critical_writes.run(peak=1, seconds=1, history=2)
    assert report["attempts"] == 15
    assert report["errors"] == {}
    assert report["lock_samples"] == 15
    assert report["wal_before"] > 0
    assert report["wal_after"] == 0
    checks = report["checks"]
    assert checks["latency"] == (report["lock_p99_ms"] < 100)
    assert all(ok for key, ok in checks.items() if key not in {"latency", "pace"})
    assert report["passed"] == (checks["latency"] and checks["pace"])


def test_replay_reports_sqlite_busy_including_wrapped_session_failures(monkeypatch):
    execute = critical_writes.TimedConnection.execute

    def short_wait(self, sql, *args):
        if sql == "BEGIN IMMEDIATE":
            execute(self, "PRAGMA busy_timeout=1")
        return execute(self, sql, *args)

    monkeypatch.setattr(critical_writes.TimedConnection, "execute", short_wait)
    report = critical_writes.run(peak=1, seconds=1, history=2, replay=7, hold_writer=True)
    assert not report["passed"]
    assert report["errors"] == {"SQLITE_BUSY": 3}
    assert report["first_failure"]["sample"] == 7
    assert report["checks"]["broker"]
    assert report["checks"]["alert"]
