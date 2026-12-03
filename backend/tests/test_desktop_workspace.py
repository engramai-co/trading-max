"""Desktop folders must never adopt another installation's state implicitly."""

import importlib.util
import json
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
from trading_max.desktop_workspace import (
    MANIFEST,
    WorkspaceError,
    create_workspace,
    inspect_workspace,
)
from trading_max.infrastructure import SqliteDatabase, SqliteJobQueue


def test_create_and_reopen_preserve_identity(tmp_path):
    workspace = create_workspace(tmp_path, "我的投资记录 with spaces")
    root = Path(workspace["path"])
    original = (root / MANIFEST).read_bytes()
    assert inspect_workspace(root) == workspace
    assert (root / MANIFEST).read_bytes() == original
    assert root.stat().st_mode & 0o777 == 0o700
    assert (root / MANIFEST).stat().st_mode & 0o777 == 0o600
    assert list(root.iterdir()) == [root / MANIFEST]
    with pytest.raises(WorkspaceError, match="已存在"):
        create_workspace(tmp_path, root.name)


@pytest.mark.parametrize("name", ["../oops", "nested/folder", "..", "", "x:y", "a\n"])
def test_bad_names_do_not_create_directories(tmp_path, name):
    with pytest.raises(WorkspaceError):
        create_workspace(tmp_path, name)
    assert not list(tmp_path.iterdir())


def test_unknown_future_demo_and_symlink_workspaces_are_rejected(tmp_path):
    with pytest.raises(WorkspaceError, match="不是桌面工作区"):
        inspect_workspace(tmp_path)
    value = create_workspace(tmp_path, "valid")
    root = Path(value["path"])
    original = (root / MANIFEST).read_text()
    data = json.loads(original)
    data["app_version"] = "999.0.0"
    (root / MANIFEST).write_text(json.dumps(data))
    with pytest.raises(WorkspaceError, match="较新"):
        inspect_workspace(root)
    (root / MANIFEST).write_text(original)
    (root / "DESKTOP_PREVIEW_ONLY").touch()
    with pytest.raises(WorkspaceError, match="演示"):
        inspect_workspace(root)
    (root / "DESKTOP_PREVIEW_ONLY").unlink()
    (root / "foreign-data").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(WorkspaceError, match="符号链接"):
        inspect_workspace(root)


def test_newer_database_is_rejected_without_migration(tmp_path):
    value = create_workspace(tmp_path, "database")
    root = Path(value["path"])
    with sqlite3.connect(root / "trading_max.db") as database:
        database.execute("CREATE TABLE schema_migrations (version TEXT)")
        database.execute("INSERT INTO schema_migrations VALUES ('999_future.sql')")
    before = (root / "trading_max.db").read_bytes()
    with pytest.raises(WorkspaceError, match="数据库来自较新"):
        inspect_workspace(root)
    assert (root / "trading_max.db").read_bytes() == before


def test_cannot_nest_in_workspace_or_checkout(tmp_path):
    value = create_workspace(tmp_path, "parent")
    with pytest.raises(WorkspaceError):
        create_workspace(Path(value["path"]), "nested")
    checkout = tmp_path / "source"
    checkout.mkdir()
    (checkout / ".git").touch()
    with pytest.raises(WorkspaceError):
        create_workspace(checkout, "data")


def test_1_97_6_style_entry_opens_database_used_by_new_code_while_keeping_guard(tmp_path):
    workspace = create_workspace(tmp_path, "rollback-compat")
    root = Path(workspace["path"])

    migrations_dir = Path(__file__).resolve().parents[1] / "migrations"
    db = SqliteDatabase(root / "trading_max.db", migrations_dir=migrations_dir)
    queue = SqliteJobQueue(db)
    queue.register_worker("worker-main", worker_version="durable-worker-lanes-v1")
    queue.heartbeat_worker("worker-main", status="idle")
    assert queue.worker_health() is not None
    assert (root / "runtime" / "worker-sqlite.json").is_file()
    with closing(sqlite3.connect(root / "trading_max.db")) as conn:
        applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
        heartbeat_cols = {row[1] for row in conn.execute("PRAGMA table_info(worker_heartbeats)")}
    db.close()

    assert not any(name >= "0031" for name in applied)
    assert "0030_assistant_model_tiers.sql" in applied
    assert heartbeat_cols == {
        "worker_id",
        "status",
        "started_at",
        "last_seen_at",
        "current_job_id",
        "worker_version",
        "pid",
        "host",
    }

    legacy_root = tmp_path / "entry-1.97.6"
    legacy_pkg = legacy_root / "src" / "trading_max"
    legacy_migrations = legacy_root / "migrations"
    legacy_pkg.mkdir(parents=True)
    legacy_migrations.mkdir(parents=True)
    (legacy_pkg / "__init__.py").write_text('__version__ = "1.97.6"\n', encoding="utf-8")
    shutil.copy2(
        Path(__file__).resolve().parents[1] / "src" / "trading_max" / "desktop_workspace.py",
        legacy_pkg / "desktop_workspace.py",
    )
    for migration in sorted(migrations_dir.glob("*.sql")):
        if migration.name <= "0030_assistant_model_tiers.sql":
            shutil.copy2(migration, legacy_migrations / migration.name)

    spec = importlib.util.spec_from_file_location(
        "trading_max_1976.desktop_workspace",
        legacy_pkg / "desktop_workspace.py",
    )
    assert spec and spec.loader
    legacy_pkg_spec = importlib.util.spec_from_file_location(
        "trading_max_1976",
        legacy_pkg / "__init__.py",
    )
    assert legacy_pkg_spec and legacy_pkg_spec.loader
    legacy_pkg_mod = importlib.util.module_from_spec(legacy_pkg_spec)
    sys.modules["trading_max_1976"] = legacy_pkg_mod
    legacy_pkg_spec.loader.exec_module(legacy_pkg_mod)
    legacy_entry = importlib.util.module_from_spec(spec)
    sys.modules["trading_max_1976.desktop_workspace"] = legacy_entry
    spec.loader.exec_module(legacy_entry)
    try:
        assert legacy_entry.inspect_workspace(root) == workspace
        assert inspect_workspace(root) == workspace
        with sqlite3.connect(root / "trading_max.db") as conn:
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) "
                "VALUES ('0031_future_only.sql', '2026-12-03T00:00:00Z')"
            )
        with pytest.raises(legacy_entry.WorkspaceError, match="数据库来自较新"):
            legacy_entry.inspect_workspace(root)
    finally:
        sys.modules.pop("trading_max_1976.desktop_workspace", None)
        sys.modules.pop("trading_max_1976", None)
