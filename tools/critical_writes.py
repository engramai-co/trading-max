"""Exercise Hub write paths against a disposable, migrated synthetic database."""

import argparse
import json
import math
import sqlite3
import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import Response
from trading_max.infrastructure import SqliteDatabase, SqliteJobQueue
from trading_max.ingestion.brokers.trading212 import _publish_export
from trading_max_api.alert_monitor import LiveAlertStore
from trading_max_api.models import UserProfilePatch
from trading_max_api.routes.device_sessions import DeviceRegistration, enroll_device, revoke_session
from trading_max_api.settings import SettingsRepository

_current = threading.local()


class TimedConnection(sqlite3.Connection):
    def execute(self, sql, *args):
        if sql != "BEGIN IMMEDIATE" or not hasattr(_current, "waits"):
            return super().execute(sql, *args)
        started = monotonic()
        try:
            result = super().execute(sql, *args)
        finally:
            _current.waits.append((monotonic() - started) * 1000)
        if (
            self.execute("PRAGMA synchronous").fetchone()[0] != 2
            or not self.execute("PRAGMA fullfsync").fetchone()[0]
        ):
            _current.durable = False
        return result


def measure(name, write, sample):
    _current.waits = []
    _current.durable = True
    error = None
    started = monotonic()
    try:
        write(sample)
    except Exception as exc:
        cause = exc.__cause__ or exc
        error = getattr(cause, "sqlite_errorname", type(cause).__name__)
    return {
        "name": name,
        "sample": sample,
        "ms": (monotonic() - started) * 1000,
        "waits_ms": _current.waits,
        "durable": _current.durable,
        "error": error,
    }


def export(sample):
    return (
        "Action,Time (UTC),ID,Total,Currency (Total)\n"
        f"Deposit,2026-01-01 00:00:00,synthetic-{sample},1.00,GBP\n"
    ).encode()


def actions(root, settings, database):
    queue = SqliteJobQueue(database)
    state = SimpleNamespace(settings=SimpleNamespace(data_root=root), settings_repository=settings)
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    alerts = LiveAlertStore(root)

    def profile(i):
        settings.update_profile(UserProfilePatch(display_name=f"sample-{i}"), actor=str(i))

    def session(i):
        body = DeviceRegistration(client="web", label=f"sample-{i}")
        issued = enroll_device(request, body, Response())
        revoke_session(request, issued.id)

    def job(i):
        queue.enqueue("accounts", job_id=f"sample-{i}")
        queue.cancel(f"sample-{i}")

    def broker(i):
        path = root / f"{i}.part"
        path.write_bytes(export(i))
        _publish_export(path, path.with_suffix(".csv"))

    def alert(i):
        alerts.save({"schemaVersion": 2, "alerts": {"synthetic": i}})

    return {"profile": profile, "session": session, "job": job, "broker": broker, "alert": alert}


def reconcile(root, samples, initial_revision, history):
    expected = {f"sample-{i}" for i in samples}
    with closing(sqlite3.connect(root / "trading_max.db")) as db:
        audit = db.execute("SELECT actor, revision FROM settings_audit ORDER BY audit_id")
        sessions = db.execute("SELECT label, revoked_at FROM device_sessions").fetchall()
        jobs = db.execute("SELECT job_id, status FROM jobs WHERE job_id LIKE 'sample-%'").fetchall()
        return {
            "integrity": db.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
            "foreign_keys": not db.execute("PRAGMA foreign_key_check").fetchall(),
            "profile": db.execute("SELECT display_name, revision FROM user_profile").fetchall()
            == [(f"sample-{samples[-1]}", len(samples) + initial_revision)],
            "audit": audit.fetchall()
            == [(str(i), j) for j, i in enumerate(samples, initial_revision + 1)],
            "sessions": len(sessions) == len(samples)
            and {label for label, revoked in sessions if revoked is not None} == expected,
            "history": db.execute("SELECT count(*) FROM jobs WHERE status='succeeded'").fetchone()[
                0
            ]
            == history,
            "jobs": set(jobs) == {(key, "interrupted") for key in expected},
            "broker": all(
                (root / f"{i}.csv").is_file() and (root / f"{i}.csv").read_bytes() == export(i)
                for i in samples
            ),
            "alert": LiveAlertStore(root).load()
            == {"schemaVersion": 2, "alerts": {"synthetic": samples[-1]}},
        }


def run(peak, seconds, *, replay=None, hold_writer=False, history=50000):
    rate = peak * 3
    samples = range(seconds * rate) if replay is None else range(replay, replay + 1)
    results = []
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        path = root / "trading_max.db"
        wal = root / "trading_max.db-wal"
        with (
            patch.object(sqlite3, "connect", partial(sqlite3.connect, factory=TimedConnection)),
            closing(SettingsRepository(root)) as settings,
            closing(SqliteDatabase(path)) as database,
            closing(sqlite3.connect(path)) as reader,
            ThreadPoolExecutor(max_workers=5) as pool,
        ):
            with database.durable_write() as conn:
                conn.executemany(
                    "INSERT INTO jobs(job_id,scope,trigger,status,created_at,finished_at) "
                    "VALUES (?, 'accounts', 'nightly', 'succeeded', '2026-01-01', '2026-01-01')",
                    ((f"history-{i}",) for i in range(history)),
                )
            initial_revision = settings.get_profile().revision
            writes = actions(root, settings, database)
            started = monotonic()
            for offset, sample in enumerate(samples):
                if offset == max(0, len(samples) - 60 * rate):
                    reader.execute("BEGIN IMMEDIATE" if hold_writer else "BEGIN")
                    reader.execute("SELECT revision FROM user_profile").fetchone()
                futures = [
                    pool.submit(measure, name, write, sample) for name, write in writes.items()
                ]
                results.extend(f.result() for f in futures)
                if replay is None:
                    sleep(max(0, started + (offset + 1) / rate - monotonic()))
            elapsed = monotonic() - started
            _, frames, flushed = database.connection.execute(
                "PRAGMA wal_checkpoint(PASSIVE)"
            ).fetchone()
            before = wal.stat().st_size
            released = monotonic()
            reader.rollback()
            checkpoint = tuple(reader.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
            recovery = monotonic() - released
            after = wal.stat().st_size
        checks = reconcile(root, samples, initial_revision, history)

    waits = sorted(ms for r in results for ms in r["waits_ms"])
    p99 = waits[math.ceil(len(waits) * 0.99) - 1] if waits else None
    failures = [r for r in results if r["error"]]
    checks.update(
        durability=all(r["durable"] for r in results),
        coverage=len(waits) == len(samples) * 5,
        latency=p99 is not None and p99 < 100,
        pace=replay is not None or elapsed <= seconds + 1 / rate,
        pinned=frames > flushed,
        checkpoint=checkpoint == (0, 0, 0) and after == 0 and recovery <= 120,
    )
    return {
        "platform": sys.platform,
        "history_jobs": history,
        "hold_writer": hold_writer,
        "sqlite": sqlite3.sqlite_version,
        "peak_batches_per_second": peak,
        "target_batches_per_second": rate,
        "batches": len(samples),
        "elapsed_seconds": elapsed,
        "attempts": len(results),
        "lock_samples": len(waits),
        "lock_p99_ms": p99,
        "lock_max_ms": max(waits, default=None),
        "slowest": max(results, key=lambda r: r["ms"]),
        "errors": Counter(r["error"] for r in failures),
        "first_failure": failures[0] if failures else None,
        "pinned_frames": frames - flushed,
        "wal_before": before,
        "wal_after": after,
        "checkpoint_seconds": recovery,
        "checks": checks,
        "passed": all(checks.values()) and not failures,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--peak", type=int, required=True, help="baseline batches per second")
    parser.add_argument("--history", type=int, default=50000, help="completed jobs to seed")
    parser.add_argument("--seconds", type=int, default=1800)
    parser.add_argument("--replay", type=int, help="run one numbered batch on fresh state")
    parser.add_argument("--hold-writer", action="store_true", help="force lock timeouts on replay")
    args = parser.parse_args()
    if (
        args.peak < 1
        or args.seconds < 1
        or args.history < 0
        or (args.replay is not None and args.replay < 0)
    ):
        parser.error("peak and seconds must be positive and history and replay nonnegative")
    if args.hold_writer and args.replay is None:
        parser.error("--hold-writer requires --replay")
    report = run(**vars(args))
    print(json.dumps(report, indent=2))
    return int(not report["passed"])


if __name__ == "__main__":
    sys.exit(main())
