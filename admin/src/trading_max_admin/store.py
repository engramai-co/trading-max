"""One probe writer, snapshot transactions for read-only dashboard requests."""

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

DAY = 86400
FRESH = 360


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
            cursor TEXT, fault TEXT, visible INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS issues (
            id TEXT PRIMARY KEY, code TEXT NOT NULL, subject TEXT NOT NULL,
            impact TEXT NOT NULL, started INTEGER NOT NULL, confirmed INTEGER NOT NULL,
            ended INTEGER, lost INTEGER
        );
        CREATE TABLE IF NOT EXISTS gaps (
            started INTEGER PRIMARY KEY, fault TEXT NOT NULL, ended INTEGER
        );
    """)
    return conn


def latest(db):
    return db.execute("SELECT * FROM rounds ORDER BY id DESC LIMIT 1").fetchone()


def record(db, now, *, batch=None, fault=None, resync=False):
    previous = latest(db)
    with db:
        if batch:
            db.executemany(
                "INSERT OR REPLACE INTO issues VALUES (?,?,?,?,?,?,?,NULL)",
                batch.updates.values(),
            )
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
        if previous and now - previous["observed"] > FRESH and not previous["fault"]:
            db.execute(
                "INSERT INTO gaps VALUES (?, 'silent', NULL)", (previous["observed"] + FRESH,)
            )
        if fault:
            db.execute(
                "INSERT OR IGNORE INTO gaps SELECT ?, ?, NULL WHERE NOT EXISTS "
                "(SELECT 1 FROM gaps WHERE ended IS NULL)",
                (now, fault),
            )
        else:
            db.execute("UPDATE gaps SET ended=? WHERE ended IS NULL", (now,))
        db.execute("DELETE FROM gaps WHERE ended < ?", (now - 30 * DAY,))
        db.execute("DELETE FROM issues WHERE coalesce(ended,lost) < ?", (now - 30 * DAY,))
        seq = db.execute(
            "INSERT INTO rounds(observed,evaluated,cursor,fault) VALUES (?,?,?,?)",
            (
                now,
                batch.evaluated if batch else previous and previous["evaluated"],
                batch.cursor if batch else previous and previous["cursor"],
                fault,
            ),
        ).lastrowid
        db.execute("DELETE FROM rounds WHERE observed < ? AND id != ?", (now - 30 * DAY, seq))
    return seq


def snapshot(path: Path, now: datetime):
    with closing(reader(path)) as db:
        last = latest(db)
        issues = list(
            db.execute(
                "SELECT * FROM issues WHERE ended IS NULL OR ended >= ? ORDER BY started DESC",
                (int(now.timestamp()) - 30 * DAY,),
            )
        )
        gaps = list(
            db.execute(
                "SELECT * FROM gaps WHERE ended IS NULL OR ended >= ? ORDER BY started DESC",
                (int(now.timestamp()) - 30 * DAY,),
            )
        )
    return last, issues, gaps
