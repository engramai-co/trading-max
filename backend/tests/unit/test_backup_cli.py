from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest
from trading_max.backup_repository import exclusive_lock

SCRIPT = Path(__file__).resolve().parents[3] / "tools/manage_backups.py"
spec = importlib.util.spec_from_file_location("manage_backups", SCRIPT)
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


def arguments(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE synthetic(value TEXT)")
    return [
        str(SCRIPT),
        "--repository",
        str(tmp_path / "backups"),
        "create",
        "--state-root",
        str(state),
    ]


def test_cli_keeps_final_json_on_stdout_and_reports_phases_on_stderr(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", arguments(tmp_path))
    assert cli.main() == 0
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    events = [json.loads(line) for line in captured.err.splitlines()]
    assert [event["phase"] for event in events] == ["capturing", "verifying", "backup-published"]
    assert events[-1]["backupId"] == result["id"]


def test_cli_deadline_fails_before_publication_and_releases_lock(tmp_path, monkeypatch):
    args = arguments(tmp_path)
    args[1:1] = ["--max-seconds", "0.000000001"]
    monkeypatch.setattr("sys.argv", args)
    with pytest.raises(TimeoutError, match="time budget"):
        cli.main()
    assert not list((tmp_path / "backups/snapshots").iterdir())
    with exclusive_lock(tmp_path / "backups/.repository.lock"):
        pass


@pytest.mark.parametrize("maximum", ["0", "-1", "nan", "inf"])
def test_cli_rejects_invalid_deadlines(tmp_path, monkeypatch, maximum):
    args = arguments(tmp_path)
    args[1:1] = ["--max-seconds", maximum]
    monkeypatch.setattr("sys.argv", args)
    with pytest.raises(SystemExit):
        cli.main()
    assert not (tmp_path / "backups").exists()


def test_cli_background_adaptive_budget_recovers_on_second_run(tmp_path, monkeypatch, capsys):
    from trading_max import background_backup
    from trading_max.backup_repository import BackupRepository
    from trading_max.recovery_checkpoint import checkpoint

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE synthetic(value TEXT)")
    for n in range(260):
        (state / f"fixture-{n}.txt").write_text(f"synthetic-{n}")
    repo_root = tmp_path / "backups"
    captured = checkpoint(BackupRepository(repo_root), state)

    clock = [0.0]
    monkeypatch.setattr(background_backup.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])

    original_report = cli.report_progress
    mode = ["defer"]

    def scripted_report(details):
        original_report(details)
        if details["phase"] == "verifying-physical-bytes":
            if mode[0] == "defer":
                clock[0] += 1801.0
            elif mode[0] == "recover":
                mode[0] = "done"
                clock[0] += 2400.0

    monkeypatch.setattr(cli, "report_progress", scripted_report)
    argv = [
        str(SCRIPT),
        "--repository",
        str(repo_root),
        "--max-seconds",
        "1800",
        "background",
        "--state-root",
        str(state),
    ]
    monkeypatch.setattr("sys.argv", argv)
    assert cli.main() == 0
    first = json.loads(capsys.readouterr().out)
    assert first["status"] == "deferred"
    assert first["reason"] == "time-budget"
    assert first["budgetSeconds"] == 1800.0
    assert first["budgetDeferral"]["checkpointId"] == captured["id"]
    assert first["budgetDeferral"]["count"] == 1
    assert first["timeBudgetRuns"]["count"] == 1

    clock[0] = 5000.0
    mode[0] = "recover"
    assert cli.main() == 0
    second = json.loads(capsys.readouterr().out)
    assert second["status"] == "succeeded"
    assert second["budgetSeconds"] == 3600.0
    assert second["budgetDeferral"] is None
    assert second["timeBudgetRuns"] is None
    assert second["lastBackupId"] == captured["id"]


def test_cli_predeploy_checkpoint_skips_vanished_pending_export_and_verifies(
    tmp_path, monkeypatch, capsys
):
    from trading_max import recovery_checkpoint as checkpoints
    from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE synthetic(value TEXT)")
    store = ContentAddressedArtifactStore(state / "artifacts", storage_mode="chunked")
    item = store.put_json(key="synthetic.json", payload={"value": 1})
    run_id = (
        SnapshotStore(state, artifacts=store)
        .publish(scope="accounts", source="synthetic", artifacts=[item])
        .manifest.run_id
    )
    pending_path = state / "trading212/isa/pending_export.json"
    pending_path.parent.mkdir(parents=True)
    pending_path.write_text('{"report_id": 1}', encoding="utf-8")

    original_included = checkpoints._included_files

    def list_then_delete_pending(root: Path):
        items = list(original_included(root))
        if pending_path.exists():
            pending_path.unlink()
        return iter(items)

    monkeypatch.setattr(checkpoints, "_included_files", list_then_delete_pending)
    repo_root = tmp_path / "backups"
    monkeypatch.setattr(
        "sys.argv",
        [
            str(SCRIPT),
            "--repository",
            str(repo_root),
            "checkpoint",
            "--state-root",
            str(state),
            "--label",
            "deploy-tx",
        ],
    )
    assert cli.main() == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["snapshotRunId"] == run_id
    assert captured["skippedFiles"] == 1
    metadata = json.loads(Path(captured["checkpoint"]).read_bytes())
    assert metadata["skippedFiles"] == {
        "trading212/isa/pending_export.json": {"reason": "source disappeared before copy"}
    }

    monkeypatch.setattr(
        "sys.argv",
        [str(SCRIPT), "--repository", str(repo_root), "archive-checkpoint", captured["id"]],
    )
    assert cli.main() == 0
    archived = json.loads(capsys.readouterr().out)
    assert archived["archiveStatus"] == "verified"
    assert json.loads(Path(captured["checkpoint"]).read_bytes())["skippedFiles"] == {
        "trading212/isa/pending_export.json": {"reason": "source disappeared before copy"}
    }

    monkeypatch.setattr(
        "sys.argv",
        [str(SCRIPT), "--repository", str(repo_root), "verify", captured["id"]],
    )
    assert cli.main() == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["snapshotRunId"] == run_id


def test_cli_predeploy_rejects_vanished_csv_and_keeps_consistent_concurrent_export(
    tmp_path, monkeypatch, capsys
):
    from datetime import UTC, datetime, timedelta

    from trading_max import recovery_checkpoint as checkpoints
    from trading_max.background_backup import pending
    from trading_max.backup_repository import BackupRepository
    from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore
    from trading_max.ingestion.brokers.trading212 import ManagedAccountStore, latest_export_path

    def init_state(root: Path) -> tuple[str, ManagedAccountStore, Path]:
        root.mkdir()
        with sqlite3.connect(root / "trading_max.db") as connection:
            connection.execute("CREATE TABLE synthetic(value TEXT)")
        store = ContentAddressedArtifactStore(root / "artifacts", storage_mode="chunked")
        item = store.put_json(key="synthetic.json", payload={"value": 1})
        run_id = (
            SnapshotStore(root, artifacts=store)
            .publish(scope="accounts", source="synthetic", artifacts=[item])
            .manifest.run_id
        )
        broker = ManagedAccountStore("isa", data_root=root / "trading212")
        now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
        start, end = (now - timedelta(days=30)).date(), now.date()
        csv_100 = broker.export_destination(report_id=100, start=start, end=end)
        csv_100.write_text(
            "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
            "Exchange rate,Total,Currency conversion fee,Currency (Total)\n"
            "Deposit,2026-12-01 10:00:00,,,,dep-100,,,,10.00,0.00,GBP\n",
            encoding="utf-8",
        )
        broker.register_export(
            path=csv_100,
            environment="live",
            report={"reportId": 100, "componentReportIds": [100], "status": "Finished"},
            account_summary={"id": 1001, "currency": "GBP"},
            reconciliation={"status": "verified"},
        )
        broker.save_pending(
            report_id=101,
            environment="live",
            time_from=now - timedelta(days=30),
            time_to=now,
        )
        return run_id, broker, csv_100

    def register_export(broker: ManagedAccountStore, *, report_id: int, dep_id: str) -> Path:
        now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
        csv_path = broker.export_destination(
            report_id=report_id,
            start=(now - timedelta(days=30)).date(),
            end=now.date(),
        )
        csv_path.write_text(
            "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
            "Exchange rate,Total,Currency conversion fee,Currency (Total)\n"
            f"Deposit,2026-12-03 10:00:00,,,,{dep_id},,,,25.00,0.00,GBP\n",
            encoding="utf-8",
        )
        broker.register_export(
            path=csv_path,
            environment="live",
            report={"reportId": report_id, "componentReportIds": [report_id], "status": "Finished"},
            account_summary={"id": 1001, "currency": "GBP"},
            reconciliation={"status": "verified"},
        )
        return csv_path

    # 1. Referenced CSV vanishing aborts the pre-deploy checkpoint CLI.
    bad_state = tmp_path / "bad-state"
    _, _, csv_100 = init_state(bad_state)
    original_included = checkpoints._included_files

    def list_then_delete_csv(root: Path):
        items = list(original_included(root))
        if csv_100.exists():
            csv_100.unlink()
        return iter(items)

    bad_repo_root = tmp_path / "bad-backups"
    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_included_files", list_then_delete_csv)
        patch.setattr(
            "sys.argv",
            [
                str(SCRIPT),
                "--repository",
                str(bad_repo_root),
                "checkpoint",
                "--state-root",
                str(bad_state),
                "--label",
                "deploy-tx",
            ],
        )
        with pytest.raises(checkpoints.CheckpointSourceError):
            cli.main()
    assert pending(BackupRepository(bad_repo_root)) == []

    # 2. Export 101 finishing after pointer staging/enumeration keeps the staged 100 pointer
    # consistent with 100.csv, records the vanished pending marker, and restores 100 cleanly.
    pinned_state = tmp_path / "pinned-state"
    run_id, broker, pinned_100 = init_state(pinned_state)
    completed = False

    def list_then_finish_101(root: Path):
        nonlocal completed
        items = list(original_included(root))
        if not completed:
            completed = True
            register_export(broker, report_id=101, dep_id="dep-cli-101")
        return iter(items)

    pinned_repo_root = tmp_path / "pinned-backups"
    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_included_files", list_then_finish_101)
        patch.setattr(
            "sys.argv",
            [
                str(SCRIPT),
                "--repository",
                str(pinned_repo_root),
                "checkpoint",
                "--state-root",
                str(pinned_state),
                "--label",
                "deploy-tx",
            ],
        )
        assert cli.main() == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["snapshotRunId"] == run_id
    assert captured["skippedFiles"] == 1

    for command_args in (
        ["archive-checkpoint", captured["id"]],
        ["verify", captured["id"]],
        ["restore", captured["id"], str(tmp_path / "restored-pinned")],
    ):
        monkeypatch.setattr(
            "sys.argv",
            [str(SCRIPT), "--repository", str(pinned_repo_root), *command_args],
        )
        assert cli.main() == 0
        capsys.readouterr()

    restored_pinned_csv = latest_export_path(
        "isa", data_root=tmp_path / "restored-pinned/trading212"
    )
    assert restored_pinned_csv is not None and restored_pinned_csv.name.endswith("_100.csv")
    assert restored_pinned_csv.read_bytes() == pinned_100.read_bytes()

    # 3. Export 101 finishing after DB copy and before pointer staging restores 101 as latest
    # (register-then-ingest order) while preserving historical 100.csv.
    early_state = tmp_path / "early-state"
    early_run_id, early_broker, early_100 = init_state(early_state)
    original_copy_db = checkpoints.copy_database
    early_done = False

    def finish_101_after_db(source: Path, target: Path, progress=None) -> None:
        nonlocal early_done
        original_copy_db(source, target, progress)
        if not early_done and source == early_state / "trading_max.db":
            early_done = True
            register_export(early_broker, report_id=101, dep_id="dep-cli-early-101")

    early_repo_root = tmp_path / "early-backups"
    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "copy_database", finish_101_after_db)
        patch.setattr(
            "sys.argv",
            [
                str(SCRIPT),
                "--repository",
                str(early_repo_root),
                "checkpoint",
                "--state-root",
                str(early_state),
                "--label",
                "deploy-tx",
            ],
        )
        assert cli.main() == 0
    early_captured = json.loads(capsys.readouterr().out)
    assert early_captured["snapshotRunId"] == early_run_id

    for command_args in (
        ["archive-checkpoint", early_captured["id"]],
        ["verify", early_captured["id"]],
        ["restore", early_captured["id"], str(tmp_path / "restored-early")],
    ):
        monkeypatch.setattr(
            "sys.argv",
            [str(SCRIPT), "--repository", str(early_repo_root), *command_args],
        )
        assert cli.main() == 0
        capsys.readouterr()

    restored_early = tmp_path / "restored-early"
    restored_early_csv = latest_export_path("isa", data_root=restored_early / "trading212")
    assert restored_early_csv is not None and restored_early_csv.name.endswith("_101.csv")
    assert "dep-cli-early-101" in restored_early_csv.read_text(encoding="utf-8")
    restored_hist_100 = restored_early / early_100.relative_to(early_state)
    assert restored_hist_100.is_file() and restored_hist_100.read_bytes() == early_100.read_bytes()

    # 4. Shared GIA/ISA CSV: concurrent 101 + 102 registrations fail pre-deploy cutover if shared
    # 100 disappears, and otherwise restore both accounts cleanly.
    shared_state = tmp_path / "shared-cli-state"
    _, shared_isa, shared_100 = init_state(shared_state)
    shared_gia = ManagedAccountStore("gia", data_root=shared_state / "trading212")
    shared_gia.register_export(
        path=shared_100,
        environment="live",
        report={"reportId": 100, "componentReportIds": [100], "status": "Finished"},
        account_summary={"id": 2001, "currency": "GBP"},
        reconciliation={"status": "verified"},
    )

    def advance_shared_and_drop_100(root: Path):
        register_export(shared_isa, report_id=101, dep_id="dep-shared-101")
        register_export(shared_gia, report_id=102, dep_id="dep-shared-102")
        shared_100.unlink()
        return original_included(root)

    shared_repo_root = tmp_path / "shared-cli-backups"
    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_included_files", advance_shared_and_drop_100)
        patch.setattr(
            "sys.argv",
            [
                str(SCRIPT),
                "--repository",
                str(shared_repo_root),
                "checkpoint",
                "--state-root",
                str(shared_state),
                "--label",
                "deploy-tx",
            ],
        )
        with pytest.raises(checkpoints.CheckpointSourceError, match="missing from checkpoint"):
            cli.main()
    assert pending(BackupRepository(shared_repo_root)) == []


def test_cli_background_suppresses_routine_stderr_progress_while_updating_status_json(
    tmp_path, monkeypatch, capsys
):
    from trading_max.backup_repository import BackupRepository
    from trading_max.recovery_checkpoint import checkpoint

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE synthetic(value TEXT)")
    (state / "fixture.txt").write_text("synthetic", encoding="utf-8")
    repo_root = tmp_path / "backups"
    checkpoint(BackupRepository(repo_root), state)

    monkeypatch.delenv("TRADING_MAX_BACKUP_STDERR_PROGRESS", raising=False)
    monkeypatch.setattr(
        "sys.argv",
        [
            str(SCRIPT),
            "--repository",
            str(repo_root),
            "background",
            "--state-root",
            str(state),
        ],
    )
    assert cli.main() == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    result = json.loads(captured.out)
    assert result["status"] == "succeeded"
    persisted = json.loads((repo_root / "background-status.json").read_bytes())
    assert persisted["status"] == "succeeded"
    assert persisted["lastBackupId"] == result["lastBackupId"]
