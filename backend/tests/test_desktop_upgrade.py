"""Recovery must survive interruption without losing either state generation."""

import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from trading_max import __version__
from trading_max.desktop_upgrade import WorkspaceUpgrade, recover_interrupted
from trading_max.desktop_workspace import MANIFEST, WorkspaceError, create_workspace
from trading_max.infrastructure import SnapshotStore, SqliteDatabase
from trading_max.infrastructure.durable_files import exclusive_lock


@pytest.fixture
def older(tmp_path):
    workspace = create_workspace(tmp_path, "真实路径 空格 synthetic")
    root = Path(workspace["path"])
    manifest = json.loads((root / MANIFEST).read_text())
    manifest["app_version"] = "1.9.0"
    (root / MANIFEST).write_text(json.dumps(manifest))
    database = SqliteDatabase(root / "trading_max.db")
    database.connection.execute("CREATE TABLE recovery_test (amount INTEGER)")
    database.connection.execute("INSERT INTO recovery_test VALUES (123)")
    database.close()
    (root / "workspace-confirmation.json").write_text('{"confirmed":"synthetic"}')
    (root / "imports").mkdir()
    (root / "imports/original.csv").write_text("synthetic-original")
    (root / "logs").mkdir()
    (root / "logs/launcher.log").write_text("preserved-diagnostic")
    (root / "secrets").mkdir()
    (root / "secrets/placeholder").write_text("synthetic-not-a-credential")
    (root / "runtime.lock").touch()
    return WorkspaceUpgrade(root, tmp_path / "recovery", workspace["id"])


def amount(root):
    with closing(sqlite3.connect(root / "trading_max.db")) as connection:
        return connection.execute("SELECT amount FROM recovery_test").fetchone()[0]


def modify(upgrade):
    with closing(sqlite3.connect(upgrade.root / "trading_max.db")) as connection, connection:
        connection.execute("UPDATE recovery_test SET amount=456")
        connection.execute("CREATE TABLE new_version (value TEXT)")
    (upgrade.root / "imports/original.csv").write_text("changed-during-failed-start")
    (upgrade.root / "new-record.json").write_text('{"keep":"failed-start"}')


def test_successful_upgrade_commits_once_and_never_rewinds_later_data(older):
    before = older.prepare()
    assert before["fromVersion"] == "1.9.0"
    assert before["snapshotRunId"] is None
    copy = older.home / before["transactionId"] / "pre-upgrade"
    assert amount(copy) == 123
    assert (copy / "imports/original.csv").read_text() == "synthetic-original"
    assert not (copy / "secrets").exists()
    older.commit()
    assert not copy.exists()
    assert json.loads((older.root / MANIFEST).read_text())["app_version"] == __version__
    modify(older)
    assert older.prepare() is None
    assert not older.rollback()
    assert amount(older.root) == 456


def test_a_published_snapshot_is_recorded_for_the_supervisor_commit_gate(older):
    store = SnapshotStore(older.root)
    item = store.artifacts.put_json(key="synthetic.json", payload={"value": "synthetic"})
    published = store.publish(scope="accounts", source="test", artifacts=[item])
    assert older.prepare()["snapshotRunId"] == published.manifest.run_id


def test_copy_includes_committed_writes_still_in_the_wal(older):
    with closing(sqlite3.connect(older.root / "trading_max.db")) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        with writer:
            writer.execute("UPDATE recovery_test SET amount=789")
        assert (older.root / "trading_max.db-wal").stat().st_size > 0
        before = older.prepare()
    copy = older.home / before["transactionId"] / "pre-upgrade"
    assert (copy / "trading_max.db-wal").stat().st_size > 0
    assert amount(copy) == 789


def test_copy_left_by_a_killed_capture_is_removed_on_the_next_start(older):
    leftover = older.home / str(uuid.uuid4()) / "pre-upgrade"
    (leftover / "imports").mkdir(parents=True)
    orphan_inventory = older.home / str(uuid.uuid4()) / "pre-upgrade.json"
    orphan_inventory.parent.mkdir()
    orphan_inventory.write_text("{}")
    manual = older.home / "manual" / "pre-upgrade"
    manual.mkdir(parents=True)
    (manual / "keep.txt").write_text("synthetic")
    outside = older.home.parent / "outside"
    (outside / "pre-upgrade").mkdir(parents=True)
    (older.home / "linked").symlink_to(outside, target_is_directory=True)
    before = older.prepare()
    assert not leftover.exists()
    assert not orphan_inventory.exists()
    assert (manual / "keep.txt").read_text() == "synthetic"
    assert (outside / "pre-upgrade").is_dir()
    assert (older.home / before["transactionId"] / "pre-upgrade").is_dir()


def legacy_journal(upgrade, phase, **extra):
    upgrade.journal.write_text(
        json.dumps(
            {
                "schema": 1,
                "workspaceId": upgrade.workspace_id,
                "root": str(upgrade.root),
                "transactionId": str(uuid.uuid4()),
                "fromVersion": "1.9.0",
                "toVersion": "1.97.15",
                "backupId": "synthetic-backup",
                "snapshotRunId": "synthetic-run",
                "phase": phase,
                **extra,
            }
        )
    )


@pytest.mark.parametrize("phase", ["prepared", "evacuating", "restoring"])
def test_unfinished_upgrade_from_an_older_app_stops_before_moving_anything(older, phase):
    entries = sorted(path.name for path in older.root.iterdir())
    legacy_journal(older, phase, entries=[name for name in entries if name != "logs"])
    with pytest.raises(WorkspaceError, match="更早的 App"):
        recover_interrupted(older.root, older.home.parent)
    with pytest.raises(WorkspaceError, match="更早的 App"):
        older.prepare()
    assert sorted(path.name for path in older.root.iterdir()) == entries
    assert amount(older.root) == 123
    assert older.journal.exists()


def test_finished_upgrade_from_an_older_app_does_not_block_the_next_one(older):
    legacy_journal(older, "committed")
    assert older.prepare()["fromVersion"] == "1.9.0"


def test_rollback_restores_every_file_byte_for_byte(older, tmp_path):
    archive = older.root / "imports/archive.sqlite"
    exported = tmp_path / "exported.sqlite"
    with closing(sqlite3.connect(exported)) as export, export:
        export.execute("CREATE TABLE evidence (value TEXT)")
    evidence = older.root / "imports/evidence.bin"
    evidence.write_bytes(exported.read_bytes())
    for name, text in [
        ("trade-journal", "synthetic journal"),
        ("history-shm", "synthetic history"),
        ("report-wal", "synthetic report"),
    ]:
        (older.root / name).write_text(text)
    with closing(sqlite3.connect(archive)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        with writer:
            writer.execute("CREATE TABLE archive (value INTEGER)")
            writer.execute("INSERT INTO archive VALUES (77)")
        assert Path(str(archive) + "-wal").stat().st_size > 0
        older.prepare()
    modify(older)
    assert older.rollback()
    with closing(sqlite3.connect(archive)) as reader:
        assert reader.execute("SELECT value FROM archive").fetchall() == [(77,)]
    assert (older.root / "trade-journal").read_text() == "synthetic journal"
    assert (older.root / "history-shm").read_text() == "synthetic history"
    assert (older.root / "report-wal").read_text() == "synthetic report"
    assert evidence.read_bytes() == exported.read_bytes()


def test_a_copy_missing_a_file_never_moves_the_live_workspace(older):
    before = older.prepare()
    modify(older)
    (older.home / before["transactionId"] / "pre-upgrade" / "trading_max.db").unlink()
    with pytest.raises(WorkspaceError, match="不完整"):
        older.rollback()
    assert amount(older.root) == 456
    assert older.read()["phase"] == "prepared"


def test_a_corrupt_copy_of_the_same_length_never_moves_the_live_workspace(older):
    before = older.prepare()
    modify(older)
    copied = older.home / before["transactionId"] / "pre-upgrade" / "trading_max.db"
    damaged = bytearray(copied.read_bytes())
    damaged[0] = ord("X")
    copied.write_bytes(bytes(damaged))
    with pytest.raises(WorkspaceError, match="不完整"):
        older.rollback()
    assert amount(older.root) == 456
    assert older.read()["phase"] == "prepared"


def test_resumed_evacuation_checks_the_copy_before_moving_anything(older):
    before = older.prepare()
    modify(older)
    with (
        patch.object(Path, "rename", side_effect=KeyboardInterrupt("killed before the first move")),
        pytest.raises(KeyboardInterrupt),
    ):
        older.rollback()
    assert older.read()["phase"] == "evacuating"
    (older.home / before["transactionId"] / "pre-upgrade" / "trading_max.db").unlink()
    with pytest.raises(WorkspaceError, match="不完整"):
        older.rollback()
    assert amount(older.root) == 456
    assert older.read()["phase"] == "evacuating"


def test_resumed_restore_checks_moved_and_remaining_entries_before_moving_more(older):
    before = older.prepare()
    modify(older)
    copy = older.home / before["transactionId"] / "pre-upgrade"
    real_rename = Path.rename

    def interrupt_first_restore(source, target):
        result = real_rename(source, target)
        if older.read()["phase"] == "restoring":
            raise KeyboardInterrupt("killed after the first entry moved back")
        return result

    with patch.object(Path, "rename", interrupt_first_restore), pytest.raises(KeyboardInterrupt):
        older.rollback()
    remaining = sorted(path.name for path in copy.iterdir())
    assert "trading_max.db" in remaining
    (copy / "trading_max.db").unlink()
    with pytest.raises(WorkspaceError, match="不完整"):
        older.rollback()
    assert older.read()["phase"] == "restoring"
    assert sorted(path.name for path in copy.iterdir()) == [
        name for name in remaining if name != "trading_max.db"
    ]


def test_a_duplicate_path_stops_a_resumed_restore_before_any_move(older):
    before = older.prepare()
    modify(older)
    copy = older.home / before["transactionId"] / "pre-upgrade"
    real_save = older.save

    def stop_after_restoring_is_recorded(value, phase):
        real_save(value, phase)
        if phase == "restoring":
            raise KeyboardInterrupt("killed before the first entry moved back")

    with (
        patch.object(older, "save", stop_after_restoring_is_recorded),
        pytest.raises(KeyboardInterrupt),
    ):
        older.rollback()
    remaining = sorted(path.name for path in copy.iterdir())
    (older.root / "trading_max.db").write_bytes((copy / "trading_max.db").read_bytes())
    with pytest.raises(WorkspaceError, match="新数据"):
        older.rollback()
    assert sorted(path.name for path in copy.iterdir()) == remaining
    assert older.read()["phase"] == "restoring"


def test_failed_start_restores_full_baseline_and_preserves_failed_records(older):
    lock_inode = (older.root / "runtime.lock").stat().st_ino
    older.prepare()
    modify(older)
    assert older.rollback()
    assert amount(older.root) == 123
    assert (older.root / "imports/original.csv").read_text() == "synthetic-original"
    assert (older.root / "workspace-confirmation.json").exists()
    assert not (older.root / "new-record.json").exists()
    journal = older.read()
    failed = older.home / journal["transactionId"] / "failed-start"
    assert amount(failed) == 456
    assert (failed / "new-record.json").exists()
    assert (older.root / "runtime.lock").stat().st_ino == lock_inode
    assert (older.root / "logs/launcher.log").read_text() == "preserved-diagnostic"
    assert (older.root / "secrets/placeholder").read_text() == "synthetic-not-a-credential"
    assert not (failed / "secrets").exists()
    assert not older.rollback()


@pytest.mark.parametrize("fail_phase", ["evacuating", "restoring"])
def test_interrupted_entry_move_resumes_before_manifest_inspection(older, fail_phase):
    older.prepare()
    modify(older)
    real_rename = Path.rename
    did_interrupt = False

    def interrupt(source, target):
        nonlocal did_interrupt
        result = real_rename(source, target)
        phase = older.read()["phase"]
        if phase == fail_phase and not did_interrupt:
            did_interrupt = True
            raise KeyboardInterrupt("simulated process interruption after atomic rename")
        return result

    with patch.object(Path, "rename", interrupt), pytest.raises(KeyboardInterrupt):
        older.rollback()
    assert did_interrupt
    recover_interrupted(older.root, older.home.parent)
    assert older.read()["phase"] == "rolled-back"
    assert amount(older.root) == 123
    assert (older.root / MANIFEST).is_file()


def test_interrupted_upgrade_does_not_touch_an_active_workspace(older):
    older.prepare()
    modify(older)
    with (
        exclusive_lock(older.root / "runtime.lock"),
        pytest.raises(RuntimeError, match="lock"),
    ):
        recover_interrupted(older.root, older.home.parent)
    assert amount(older.root) == 456
    recover_interrupted(older.root, older.home.parent)
    assert amount(older.root) == 123


def test_interrupted_upgrade_never_recreates_a_workspace_removed_during_inspection(older):
    older.prepare()
    read = WorkspaceUpgrade.read
    moved = older.root.with_name("moved-workspace")

    def read_then_move(upgrade):
        journal = read(upgrade)
        upgrade.root.rename(moved)
        return journal

    with (
        patch.object(WorkspaceUpgrade, "read", read_then_move),
        pytest.raises(FileNotFoundError),
    ):
        recover_interrupted(older.root, older.home.parent)
    assert not older.root.exists()
    assert amount(moved) == 123


def test_capture_failure_never_starts_a_transaction_or_changes_original(older):
    original = (older.root / MANIFEST).read_bytes()
    with (
        patch("trading_max.desktop_upgrade._copy_file", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        older.prepare()
    assert older.read() is None
    assert (older.root / MANIFEST).read_bytes() == original
    assert amount(older.root) == 123


def test_copy_time_budget_stops_before_startup(older):
    with (
        patch("trading_max.desktop_upgrade.time.monotonic", side_effect=[0, 301]),
        pytest.raises(WorkspaceError, match="5 分钟"),
    ):
        older.prepare()
    assert older.read() is None
    assert amount(older.root) == 123


def test_missing_copy_leaves_live_state_untouched(older):
    before = older.prepare()
    modify(older)
    (older.home / before["transactionId"] / "pre-upgrade" / MANIFEST).unlink()
    with pytest.raises(WorkspaceError, match="副本缺失"):
        older.rollback()
    assert amount(older.root) == 456
    assert older.read()["phase"] == "prepared"


@pytest.mark.parametrize("name", ["../outside", "/outside", "secrets", "runtime.lock"])
def test_tampered_journal_never_escapes_workspace(older, name):
    older.prepare()
    value = older.read()
    value["entries"] = [name]
    older.journal.write_text(json.dumps(value))
    with pytest.raises(WorkspaceError):
        older.rollback()
    assert amount(older.root) == 123


def test_completed_workspace_can_move_without_reviving_old_transaction(older):
    older.prepare()
    older.commit()
    new_root = older.root.with_name("moved")
    older.root.rename(new_root)
    moved = WorkspaceUpgrade(new_root, older.home.parent, older.workspace_id)
    assert moved.prepare() is None
    assert amount(new_root) == 123


def test_new_empty_workspace_needs_no_copy(tmp_path):
    workspace = create_workspace(tmp_path, "empty")
    upgrade = WorkspaceUpgrade(Path(workspace["path"]), tmp_path / "recovery", workspace["id"])
    assert upgrade.prepare() is None
    assert list(upgrade.home.iterdir()) == []


def test_failed_sql_migration_restores_original_schema(older, tmp_path):
    older.prepare()
    migrations = tmp_path / "failed-migrations"
    migrations.mkdir()
    (migrations / "9999_failure.sql").write_text(
        "CREATE TABLE halfway (value TEXT); INSERT INTO missing_table VALUES (1);"
    )
    with pytest.raises(sqlite3.OperationalError):
        SqliteDatabase(older.root / "trading_max.db", migrations_dir=migrations)
    assert older.rollback()
    with closing(sqlite3.connect(older.root / "trading_max.db")) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    assert "halfway" not in tables
    assert amount(older.root) == 123


def test_no_space_for_the_copy_stops_before_startup(older):
    with (
        patch("trading_max.desktop_upgrade.shutil.disk_usage") as disk,
        pytest.raises(WorkspaceError, match="空间不足"),
    ):
        disk.return_value.free = 0
        older.prepare()
    assert older.read() is None
    assert list(older.home.iterdir()) == []
    assert amount(older.root) == 123


def test_crash_between_manifest_and_commit_restores_old_version(older):
    older.prepare()
    original_save = older.save

    def crash(value, phase):
        if phase == "committed":
            raise KeyboardInterrupt("simulated crash before commit journal")
        return original_save(value, phase)

    with patch.object(older, "save", crash), pytest.raises(KeyboardInterrupt):
        older.commit()
    assert json.loads((older.root / MANIFEST).read_text())["app_version"] == __version__
    recover_interrupted(older.root, older.home.parent)
    assert json.loads((older.root / MANIFEST).read_text())["app_version"] == "1.9.0"


def test_replaced_workspace_identity_cannot_receive_an_old_rollback(older):
    older.prepare()
    manifest = json.loads((older.root / MANIFEST).read_text())
    manifest["id"] = str(uuid.uuid4())
    (older.root / MANIFEST).write_text(json.dumps(manifest))
    with pytest.raises(WorkspaceError, match="另一工作区"):
        recover_interrupted(older.root, older.home.parent)
    assert json.loads((older.root / MANIFEST).read_text())["id"] == manifest["id"]


@pytest.mark.parametrize("recovering", [False, True])
def test_cross_volume_recovery_stops_before_migration_or_moves(older, recovering):
    if recovering:
        older.prepare()
        modify(older)
    original_stat = Path.stat

    def different_volume(path, *args, **kwargs):
        result = original_stat(path, *args, **kwargs)
        return SimpleNamespace(st_dev=result.st_dev + 1) if path == older.home else result

    with (
        patch.object(Path, "stat", different_volume),
        pytest.raises(WorkspaceError, match="同一磁盘卷"),
    ):
        older.rollback() if recovering else older.prepare()
    assert amount(older.root) == (456 if recovering else 123)
    if recovering:
        assert older.read()["phase"] == "prepared"
    else:
        assert older.read() is None
        assert list(older.home.iterdir()) == []
