import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from trading_max.diagnostics.store import default_diagnostics_migrations_dir
from trading_max.infrastructure.migration_lock import HUB, verified_scripts
from trading_max.infrastructure.sqlite import SqliteDatabase, default_migrations_dir


@pytest.mark.parametrize(
    "directory", [default_migrations_dir(), default_diagnostics_migrations_dir()]
)
def test_checksums_are_verified_before_any_sql(tmp_path, directory):
    copy = shutil.copytree(directory, tmp_path / "migrations")
    db = tmp_path / "state.db"
    SqliteDatabase(db, copy).close()
    first = copy / "0001_initial.sql"
    first.write_text("DROP TABLE schema_migrations;")
    with pytest.raises(ValueError, match="checksum"):
        SqliteDatabase(db, copy)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == len(
            list(directory.glob("*.sql"))
        )


def test_unrecoverable_migration_blocked_even_with_new_checksum(tmp_path, monkeypatch):
    directory = shutil.copytree(default_migrations_dir(), tmp_path / "migrations")
    extra = directory / f"{len(HUB) + 1:04d}_drop.sql"
    extra.write_text("CREATE INDEX x ON jobs(status); DROP TABLE jobs;")
    monkeypatch.setitem(HUB, extra.name, hashlib.sha256(extra.read_bytes()).hexdigest())
    with pytest.raises(ValueError, match="recovery plan"):
        verified_scripts(directory, require_complete=True)


def _readers():
    root = os.environ.get("TRADING_MAX_PREVIOUS_RELEASES")
    if not root:
        return ["local"]
    versions = sorted(p.name for p in Path(root).iterdir() if p.is_dir())
    if len(versions) != 2:
        raise ValueError("Expected two previous releases")
    return versions


@pytest.mark.parametrize("previous", _readers())
def test_release_compatibility_and_interrupted_backfill(tmp_path: Path, monkeypatch, previous):
    original = default_migrations_dir()
    database = tmp_path / "trading_max.db"
    previous_root = os.environ.get("TRADING_MAX_PREVIOUS_RELEASES")

    def prior(action):
        source = Path(previous_root) / previous / "hub/backend/src"
        subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-I",
                "-c",
                "import sys; sys.path.insert(0,sys.argv[1]); from pathlib import Path; "
                "from trading_max.infrastructure.sqlite import SqliteDatabase; "
                "db=SqliteDatabase(Path(sys.argv[2])); " + action + "; db.close()",
                str(source),
                str(database),
            ],
            check=True,
        )

    if previous_root:
        prior("assert db.connection.execute('SELECT count(*) FROM jobs').fetchone()[0]==0")
    old = SqliteDatabase(database, original)
    old.connection.executemany(
        "INSERT INTO jobs(job_id,scope,trigger,status,created_at) VALUES(?, 'all','system','queued','2026-12-13')",
        [(f"{previous}-{i}",) for i in range(3)],
    )
    old.close()

    expanded = shutil.copytree(original, tmp_path / "expanded")
    extra = expanded / f"{len(HUB) + 1:04d}_external_ref.sql"
    extra.write_text("ALTER TABLE jobs ADD COLUMN external_ref TEXT;")
    monkeypatch.setitem(HUB, extra.name, hashlib.sha256(extra.read_bytes()).hexdigest())
    with monkeypatch.context() as env:
        env.setenv("TRADING_MAX_VERIFY_MIGRATIONS", "1")
        with pytest.raises(RuntimeError, match="deployment migration"):
            SqliteDatabase(database, expanded)

    for interrupt in (True, False):
        db = SqliteDatabase(database, expanded)
        try:
            while True:
                with db.transaction(immediate=True) as conn:
                    changed = conn.execute(
                        "UPDATE jobs SET external_ref=job_id WHERE rowid IN (SELECT rowid FROM jobs WHERE external_ref IS NULL ORDER BY rowid LIMIT 1)"
                    ).rowcount
                if interrupt or not changed:
                    break
        finally:
            db.close()
        if previous_root:
            prior("assert db.connection.execute('SELECT count(*) FROM jobs').fetchone()[0]==3")
        with sqlite3.connect(database) as reader:
            assert (
                reader.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0] == 3
            )
            assert reader.execute("SELECT COUNT(*) FROM jobs WHERE external_ref=job_id").fetchone()[
                0
            ] == (1 if interrupt else 3)
            assert reader.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_managed_service_can_recreate_independent_diagnostics_store(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_MAX_VERIFY_MIGRATIONS", "1")
    db = SqliteDatabase(
        tmp_path / "diagnostics.db", default_diagnostics_migrations_dir(), synchronous="FULL"
    )
    assert db.connection.execute("PRAGMA synchronous").fetchone()[0] == 2
    assert db.connection.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == 4
    db.close()


def test_migration_preserves_trigger_and_literal_semicolons(tmp_path, monkeypatch):
    directory = shutil.copytree(default_migrations_dir(), tmp_path / "migrations")
    extra = directory / f"{len(HUB) + 1:04d}_notes.sql"
    extra.write_text(
        "CREATE TABLE notes(value TEXT DEFAULT 'one;two'); CREATE TABLE log(value TEXT);"
    )
    monkeypatch.setitem(HUB, extra.name, hashlib.sha256(extra.read_bytes()).hexdigest())
    db = SqliteDatabase(tmp_path / "state.db", directory)
    try:
        trigger = """
            CREATE TRIGGER record_note AFTER INSERT ON notes BEGIN
                INSERT INTO log VALUES (NEW.value);
                INSERT INTO log VALUES ('three;four');
            END;
            INSERT INTO notes DEFAULT VALUES;
        """
        with pytest.raises(sqlite3.OperationalError, match="syntax error"):
            db._migrate({"trigger.sql": trigger + "BROKEN;"})
        assert db.connection.execute("SELECT count(*) FROM notes").fetchone()[0] == 0
        db._migrate({"trigger.sql": trigger})
        assert [row[0] for row in db.connection.execute("SELECT value FROM log")] == [
            "one;two",
            "three;four",
        ]
    finally:
        db.close()
