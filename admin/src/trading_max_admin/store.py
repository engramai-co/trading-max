"""One probe writer, snapshot transactions for read-only dashboard requests."""

import sqlite3
from contextlib import closing
from datetime import datetime
from itertools import chain
from pathlib import Path

from .performance import read_performance, save
from .storage import read_storage

DAY = 86400
FRESH = 360
CHANGE_LABELS = {
    "broker_connected": "券商或行情凭据已连接",
    "broker_replaced": "券商或行情凭据已替换",
    "broker_disconnected": "券商或行情凭据已断开",
    "model_connected": "模型凭据已连接",
    "model_replaced": "模型凭据已替换",
    "model_disconnected": "模型凭据已断开",
    "model_route_changed": "模型路由已变更",
    "chatgpt_login_started": "ChatGPT 登录开始",
    "chatgpt_login_succeeded": "ChatGPT 登录成功",
    "chatgpt_logged_out": "ChatGPT 已登出",
    "device_enrolled": "设备会话已登记",
    "device_revoked": "设备会话已撤销",
}
SAFETY_COLUMNS = ("host_guard", "api_sqlite", "worker_sqlite")


def reader(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    conn.row_factory = sqlite3.Row
    conn.execute("BEGIN")
    return conn


def writer(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=3)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        PRAGMA max_page_count=16384;
        CREATE TABLE IF NOT EXISTS rounds (
            id INTEGER PRIMARY KEY, observed INTEGER NOT NULL, evaluated INTEGER,
            cursor TEXT, fault TEXT, visible INTEGER NOT NULL DEFAULT 0,
            host_guard TEXT NOT NULL DEFAULT 'unknown',
            api_sqlite TEXT NOT NULL DEFAULT 'unknown',
            worker_sqlite TEXT NOT NULL DEFAULT 'unknown'
        );
        CREATE TABLE IF NOT EXISTS weekly_reports (
            week TEXT PRIMARY KEY, attempts INTEGER NOT NULL, sent INTEGER
        );
        CREATE TABLE IF NOT EXISTS installation_sizes (
            measured INTEGER PRIMARY KEY, received INTEGER NOT NULL,
            data INTEGER NOT NULL, research INTEGER NOT NULL, deployment INTEGER NOT NULL,
            logs INTEGER NOT NULL, backups INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS api_hours (
            observed INTEGER, name TEXT, instance TEXT, count INTEGER, failed INTEGER, bins TEXT,
            PRIMARY KEY(observed,name,instance)
        );
        CREATE TABLE IF NOT EXISTS job_hours (
            observed INTEGER, name TEXT, count INTEGER, failed INTEGER, queue TEXT, run TEXT,
            PRIMARY KEY(observed,name)
        );
        CREATE TABLE IF NOT EXISTS model_days (
            observed INTEGER, provider TEXT, model TEXT, requests INTEGER,
            inputs INTEGER, outputs INTEGER, cost INTEGER, PRIMARY KEY(observed,provider,model)
        );
        CREATE TABLE IF NOT EXISTS disk_samples (
            observed INTEGER PRIMARY KEY, available INTEGER NOT NULL, capacity INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings_changes (
            at REAL NOT NULL, code TEXT NOT NULL, PRIMARY KEY(at,code)
        );
        CREATE TABLE IF NOT EXISTS stale_prices (
            id TEXT PRIMARY KEY, stale_price_count INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS stale_price_history (
            id TEXT NOT NULL, confirmed INTEGER NOT NULL, stale_price_count INTEGER,
            PRIMARY KEY(id, confirmed)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS issues (
            id TEXT PRIMARY KEY, code TEXT NOT NULL, subject TEXT NOT NULL,
            impact TEXT NOT NULL, started INTEGER NOT NULL, confirmed INTEGER NOT NULL,
            ended INTEGER, lost INTEGER
        );
    """)
    existing = {row[1] for row in conn.execute("PRAGMA table_info(rounds)")}
    with conn:
        if "recovery_at" not in existing:
            conn.execute("ALTER TABLE rounds ADD COLUMN recovery_at INTEGER")
        if "settings_known" not in existing:
            conn.execute("ALTER TABLE rounds ADD COLUMN settings_known INTEGER NOT NULL DEFAULT 0")
        for column in SAFETY_COLUMNS:
            if column not in existing:
                conn.execute(
                    f"ALTER TABLE rounds ADD COLUMN {column} TEXT NOT NULL DEFAULT 'unknown'"
                )
    return conn


def latest(db):
    return db.execute("SELECT * FROM rounds ORDER BY id DESC LIMIT 1").fetchone()


def record(db, now, *, batch=None, fault=None, resync=False):
    previous = latest(db)
    with db:
        if batch:
            for key, row in batch.updates.items():
                if row is None:
                    db.execute("DELETE FROM issues WHERE id=?", (key,))
                    continue
                *fields, count, end = row
                if fields[2] == "source:performance":
                    db.execute(
                        """INSERT OR REPLACE INTO stale_price_history
                           SELECT id, confirmed, stale_price_count
                           FROM issues LEFT JOIN stale_prices USING (id) WHERE id=?""",
                        (key,),
                    )
                db.execute(
                    "INSERT OR REPLACE INTO issues VALUES (?,?,?,?,?,?,?,NULL)", (*fields, end)
                )
                if count is None:
                    db.execute("DELETE FROM stale_prices WHERE id=?", (key,))
                else:
                    db.execute("INSERT OR REPLACE INTO stale_prices VALUES (?,?)", (key, count))
            current = {
                row[0]
                for row in db.execute("SELECT id FROM issues WHERE ended IS NULL AND lost IS NULL")
            }
            if resync:
                missing = current - batch.active
                db.executemany(
                    "UPDATE issues SET lost=? WHERE id=?", ((now, key) for key in missing)
                )
                current -= missing
            if current != batch.active:
                raise ValueError("inconsistent diagnostics")
            save(db, batch.performance)
            if batch.changes:
                db.executemany("INSERT OR IGNORE INTO settings_changes VALUES (?,?)", batch.changes)
            if batch.volume:
                db.execute(
                    "INSERT OR REPLACE INTO disk_samples VALUES (?,?,?)", (now, *batch.volume)
                )
            if batch.inventory:
                db.execute(
                    "INSERT OR IGNORE INTO installation_sizes VALUES (?,?,?,?,?,?,?)",
                    (batch.inventory.measured, now, *batch.inventory.sizes),
                )
        db.execute("DELETE FROM api_hours WHERE observed < ?", (now - 30 * DAY,))
        db.execute("DELETE FROM job_hours WHERE observed < ?", (now - 30 * DAY,))
        db.execute("DELETE FROM model_days WHERE observed < ?", (now - 30 * DAY,))
        db.execute("DELETE FROM disk_samples WHERE observed < ?", (now - 30 * DAY,))
        db.execute("DELETE FROM installation_sizes WHERE measured < ?", (now - 30 * DAY,))
        db.execute("DELETE FROM settings_changes WHERE at < ?", (now - 30 * DAY,))
        db.execute("DELETE FROM issues WHERE coalesce(ended,lost) < ?", (now - 30 * DAY,))
        db.execute("DELETE FROM stale_price_history WHERE confirmed < ?", (now - 30 * DAY,))
        db.execute("DELETE FROM stale_prices WHERE id NOT IN (SELECT id FROM issues)")
        prev_map = dict(previous) if previous else {}
        host_guard, api_sqlite, worker_sqlite = (
            batch.runtime_safety
            if batch
            else tuple(prev_map.get(column, "unknown") for column in SAFETY_COLUMNS)
        )
        seq = db.execute(
            "INSERT INTO rounds("
            "observed,evaluated,cursor,fault,host_guard,api_sqlite,worker_sqlite,settings_known,recovery_at"
            ") VALUES (?,?,?,?,?,?,?,?,?)",
            (
                now,
                batch.evaluated if batch else previous and previous["evaluated"],
                batch.cursor if batch else previous and previous["cursor"],
                fault,
                host_guard,
                api_sqlite,
                worker_sqlite,
                batch is not None and batch.changes is not None,
                batch.recovery_at if batch else None,
            ),
        ).lastrowid
        if resync:
            db.execute("PRAGMA user_version=1")
        db.execute("DELETE FROM rounds WHERE observed < ? AND id != ?", (now - 30 * DAY, seq))
    return seq


def recovered_gaps(db, *, window=None):
    recovered = []
    gap = None
    expires = None
    reason = "silent"
    query = "SELECT observed, coalesce(evaluated, observed), fault, visible FROM rounds"
    if window:
        start, end = window
        rows = db.execute(query + " WHERE observed < ? ORDER BY id", (end,))
        rounds = chain(rows, [(end, end, None, True)])
    else:
        rounds = db.execute(query + " ORDER BY id")
    for observed, evaluated, fault, visible in rounds:
        if window and expires is None and observed > start + FRESH:
            gap = {"started": start, "fault": "silent"}
        if gap is None and expires is not None and observed > expires:
            gap = {"started": expires, "fault": reason}
        expires = min(observed, evaluated) + FRESH
        reason = "stale" if evaluated < observed else "silent"
        if fault == "partial" and not window:
            fault = None
        if not visible and not fault:
            fault = "readback"
        if fault:
            if gap is None:
                gap = {"started": observed, "fault": fault}
        elif gap is not None:
            recovered.append({**gap, "ended": observed})
            gap = None
    return recovered


def snapshot(path: Path, now: datetime, week_start: int):
    with closing(reader(path)) as db:
        last = latest(db)
        source = (
            "SELECT * FROM issues LEFT JOIN stale_prices USING (id) "
            if db.execute("PRAGMA table_info(stale_prices)").fetchone()
            else "SELECT *, NULL AS stale_price_count FROM issues "
        )
        issues = list(
            db.execute(
                source + "WHERE ended IS NULL OR ended >= ? ORDER BY started DESC",
                (int(now.timestamp()) - 30 * DAY,),
            )
        )
        gaps = recovered_gaps(db)
        current = int(now.timestamp())
        coverage = recovered_gaps(db, window=(current - 7 * DAY, current + 1))
        storage = read_storage(db, week_start, current + 1)
        perf = read_performance(db, current // 3600 * 3600 - 167 * 3600, current + 1)
        changes = None
        successful = db.execute(
            "SELECT * FROM rounds WHERE fault IS NULL OR fault = 'partial' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if successful and dict(successful).get("settings_known"):
            changes = db.execute(
                "SELECT at,code FROM settings_changes WHERE at >= ? ORDER BY at DESC LIMIT 8",
                (current - 30 * DAY,),
            ).fetchall()
    return last, issues, gaps, coverage, storage, perf, changes
