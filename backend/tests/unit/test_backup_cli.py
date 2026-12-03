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


def test_cli_background_unexpected_exception_writes_status_record(tmp_path, monkeypatch, capsys):
    from trading_max.backup_repository import BackupRepository, atomic_json

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE synthetic(value TEXT)")
    repo_root = tmp_path / "backups"
    argv = [
        str(SCRIPT),
        "--repository",
        str(repo_root),
        "background",
        "--state-root",
        str(state),
    ]

    # 1. Unexpected exception raised from run_background writes both background-status.json
    # and the stdout JSON record (backup.log).
    with monkeypatch.context() as patch:
        patch.setattr(
            cli,
            "run_background",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("synthetic cli failure")),
        )
        patch.setattr("sys.argv", argv)
        with pytest.raises(RuntimeError, match="synthetic cli failure"):
            cli.main()
    logged = json.loads(capsys.readouterr().out)
    assert logged["status"] == "failed"
    assert logged["error"] == "RuntimeError: synthetic cli failure"
    assert logged["lastError"] == "RuntimeError: synthetic cli failure"

    # 2. Real exception inside run_background (e.g. corrupt queue) updates background-status.json
    # and emits the matching full record on stdout.
    BackupRepository(repo_root)
    bad_checkpoints = repo_root / "checkpoints"
    bad_checkpoints.symlink_to(tmp_path / "symlinked-queue")
    with monkeypatch.context() as patch:
        patch.setattr("sys.argv", argv)
        with pytest.raises(ValueError, match="symlink"):
            cli.main()
    stdout_record = json.loads(capsys.readouterr().out)
    persisted = json.loads((repo_root / "background-status.json").read_bytes())
    assert stdout_record == persisted
    assert stdout_record["status"] == "failed"
    assert stdout_record["error"] == "ValueError: backup queue must not be a symlink"
    assert stdout_record["lastError"] == "ValueError: backup queue must not be a symlink"
    bad_checkpoints.unlink()

    # 3. Lock contention emits a failed stdout status record without overwriting the lock holder's
    # running status file.
    atomic_json(repo_root / "background-status.json", {"status": "running", "phase": "archiving"})
    with exclusive_lock(repo_root / ".background.lock"), monkeypatch.context() as patch:
        patch.setattr("sys.argv", argv)
        with pytest.raises(RuntimeError, match="holds the lock"):
            cli.main()
    lock_record = json.loads(capsys.readouterr().out)
    assert lock_record["status"] == "failed"
    assert lock_record["runId"]
    assert lock_record["error"] == "RuntimeError: another maintenance operation holds the lock"
    assert json.loads((repo_root / "background-status.json").read_bytes()) == {
        "status": "running",
        "phase": "archiving",
    }

    # 4. Pre-repository failure also writes a failed stdout status record.
    bad_repo = tmp_path / "bad-repo"
    bad_repo.mkdir()
    (bad_repo / "blobs").symlink_to(tmp_path / "nowhere")
    with monkeypatch.context() as patch:
        patch.setattr(
            "sys.argv",
            [
                str(SCRIPT),
                "--repository",
                str(bad_repo),
                "background",
                "--state-root",
                str(state),
            ],
        )
        with pytest.raises(ValueError, match="symlinks"):
            cli.main()
    repo_record = json.loads(capsys.readouterr().out)
    assert repo_record["status"] == "failed"
    assert repo_record["error"].startswith("ValueError: ")

    # 5. KeyboardInterrupt writes deferred status on stdout and re-raises.
    def interrupt_bg(*args, **kwargs):
        atomic_json(
            repo_root / "background-status.json",
            {
                "status": "deferred",
                "reason": "interrupted",
                "updatedAt": "2999-01-01T00:00:00+00:00",
                "error": "KeyboardInterrupt",
                "lastError": "KeyboardInterrupt",
            },
        )
        raise KeyboardInterrupt()

    with monkeypatch.context() as patch:
        patch.setattr(cli, "run_background", interrupt_bg)
        patch.setattr("sys.argv", argv)
        with pytest.raises(KeyboardInterrupt):
            cli.main()
    interrupt_record = json.loads(capsys.readouterr().out)
    assert interrupt_record["status"] == "deferred"
    assert interrupt_record["reason"] == "interrupted"
    assert interrupt_record["error"] == "KeyboardInterrupt"


def test_cli_background_yielded_to_deployment_writes_deferred_status_record(
    tmp_path, monkeypatch, capsys
):
    import os

    from trading_max.backup_repository import BackupRepository
    from trading_max.recovery_checkpoint import checkpoint

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE synthetic(value TEXT)")
    for n in range(140):
        (state / f"fixture-{n}.txt").write_text(f"synthetic-{n}")
    service = tmp_path / "service"
    service.mkdir()
    repo_root = service / "backups/repository"
    captured = checkpoint(BackupRepository(repo_root), state)
    request = service / ".deployment-request-cli.json"

    original_report = cli.report_progress

    def trigger_deployment_request(details):
        original_report(details)
        if details["phase"] == "archiving-physical":
            request.write_text(json.dumps({"pid": os.getpid()}))

    monkeypatch.setattr(cli, "report_progress", trigger_deployment_request)
    argv = [
        str(SCRIPT),
        "--repository",
        str(repo_root),
        "background",
        "--state-root",
        str(state),
        "--service-root",
        str(service),
    ]
    monkeypatch.setattr("sys.argv", argv)
    assert cli.main() == 0
    deferred = json.loads(capsys.readouterr().out)
    assert deferred["status"] == "deferred"
    assert deferred["reason"] == "interrupted"
    assert "yielded" in deferred["error"] and "deployment" in deferred["error"]
    assert deferred["lastError"] == deferred["error"]
    assert not (repo_root / f"snapshots/{captured['id']}.json").exists()

    request.unlink()
    monkeypatch.setattr(cli, "report_progress", original_report)
    assert cli.main() == 0
    succeeded = json.loads(capsys.readouterr().out)
    assert succeeded["status"] == "succeeded"
    assert succeeded["lastBackupId"] == captured["id"]


def test_cli_background_status_write_and_stdout_failures_preserve_original_exception(
    tmp_path, monkeypatch, capsys
):
    import errno
    import os
    import sys

    from trading_max import background_backup
    from trading_max.backup_repository import BackupRepository

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE synthetic(value TEXT)")
    repo_root = tmp_path / "backups"
    BackupRepository(repo_root)
    argv = [
        str(SCRIPT),
        "--repository",
        str(repo_root),
        "background",
        "--state-root",
        str(state),
    ]

    # 1. Status file write failure (ENOSPC) after queue scan RuntimeError:
    #    RuntimeError is preserved and stdout carries both original error and statusWriteError.
    with monkeypatch.context() as patch:
        patch.setattr(
            background_backup,
            "_queued_checkpoints",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                RuntimeError("synthetic queue scan fault")
            ),
        )
        patch.setattr(
            background_backup,
            "atomic_json",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            ),
        )
        patch.setattr("sys.argv", argv)
        with pytest.raises(RuntimeError, match="synthetic queue scan fault"):
            cli.main()
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["status"] == "failed"
    assert record["error"] == "RuntimeError: synthetic queue scan fault"
    assert record["lastError"] == "RuntimeError: synthetic queue scan fault"
    assert "OSError" in record["statusWriteError"]

    # 2. Stdout write failure (BrokenPipeError) while disk status succeeds:
    #    RuntimeError is preserved, disk status holds original fault, stderr holds stdoutWriteError.
    def fail_stdout_write(*args, **kwargs):
        raise BrokenPipeError("broken stdout pipe")

    with monkeypatch.context() as patch:
        patch.setattr(
            background_backup,
            "_queued_checkpoints",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                RuntimeError("synthetic queue scan fault")
            ),
        )
        patch.setattr(sys.stdout, "write", fail_stdout_write)
        patch.setattr("sys.argv", argv)
        with pytest.raises(RuntimeError, match="synthetic queue scan fault"):
            cli.main()
    captured = capsys.readouterr()
    assert captured.out == ""
    persisted = json.loads((repo_root / "background-status.json").read_bytes())
    assert persisted["status"] == "failed"
    assert persisted["error"] == "RuntimeError: synthetic queue scan fault"
    stderr_events = [json.loads(line) for line in captured.err.splitlines()]
    assert any(
        event.get("phase") == "status-write-error"
        and "RuntimeError: synthetic queue scan fault" in event.get("error", "")
        and "BrokenPipeError" in event.get("stdoutWriteError", "")
        for event in stderr_events
    )

    # 3. Both disk write and stdout write (and even stderr) fail:
    #    original RuntimeError is still preserved.
    def fail_all_io(*args, **kwargs):
        raise BrokenPipeError("all outputs closed")

    with monkeypatch.context() as patch:
        patch.setattr(
            background_backup,
            "_queued_checkpoints",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                RuntimeError("synthetic queue scan fault")
            ),
        )
        patch.setattr(
            background_backup,
            "atomic_json",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            ),
        )
        patch.setattr(sys.stdout, "write", fail_all_io)
        patch.setattr(sys.stderr, "write", fail_all_io)
        patch.setattr("sys.argv", argv)
        with pytest.raises(RuntimeError, match="synthetic queue scan fault"):
            cli.main()
    capsys.readouterr()


def test_cli_background_system_exit_and_argument_errors_emit_single_json(
    tmp_path, monkeypatch, capsys
):
    from trading_max import background_backup
    from trading_max.backup_repository import BackupRepository

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE synthetic(value TEXT)")
    repo_root = tmp_path / "backups"
    BackupRepository(repo_root)
    argv = [
        str(SCRIPT),
        "--repository",
        str(repo_root),
        "background",
        "--state-root",
        str(state),
    ]

    # 1. SystemExit(23) inside real background run updates status file, writes 1 stdout JSON line,
    #    and preserves exit code 23.
    with monkeypatch.context() as patch:
        patch.setattr(
            background_backup,
            "archive_checkpoint",
            lambda *args, **kwargs: (_ for _ in ()).throw(SystemExit(23)),
        )
        patch.setattr("sys.argv", argv)
        with pytest.raises(SystemExit) as sysexit:
            cli.main()
    assert sysexit.value.code == 23
    out_lines = capsys.readouterr().out.splitlines()
    assert len(out_lines) == 1
    persisted = json.loads((repo_root / "background-status.json").read_bytes())
    assert json.loads(out_lines[0]) == persisted
    assert persisted["status"] == "failed"
    assert persisted["error"] == "SystemExit: 23"

    # 2. Invalid --max-seconds for background emits 1 JSON line and preserves exit code 2.
    for bad_max in ("0", "-1", "nan", "inf", "not-a-number"):
        with monkeypatch.context() as patch:
            patch.setattr(
                "sys.argv",
                [
                    str(SCRIPT),
                    "--repository",
                    str(repo_root),
                    "--max-seconds",
                    bad_max,
                    "background",
                    "--state-root",
                    str(state),
                ],
            )
            with pytest.raises(SystemExit) as arg_exit:
                cli.main()
        assert arg_exit.value.code == 2
        captured = capsys.readouterr()
        lines = captured.out.splitlines()
        assert len(lines) == 1
        payload = json.loads(lines[0])
        assert payload["status"] == "failed"
        assert payload["error"].startswith("SystemExit: 2")

    # 3. Missing required --state-root for background also emits 1 JSON line and preserves code 2.
    with monkeypatch.context() as patch:
        patch.setattr("sys.argv", [str(SCRIPT), "--repository", str(repo_root), "background"])
        with pytest.raises(SystemExit) as missing_exit:
            cli.main()
    assert missing_exit.value.code == 2
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["status"] == "failed"

    # 4. --help exits 0 without emitting a failure JSON record.
    with monkeypatch.context() as patch:
        patch.setattr(
            "sys.argv", [str(SCRIPT), "--repository", str(repo_root), "background", "--help"]
        )
        with pytest.raises(SystemExit) as help_exit:
            cli.main()
    assert help_exit.value.code == 0
    assert '"status": "failed"' not in capsys.readouterr().out


def test_cli_background_init_read_failure_preserves_last_success_and_logs_stdout(
    tmp_path, monkeypatch, capsys
):
    import errno
    import os

    from trading_max import background_backup

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE synthetic(value TEXT)")
    repo_root = tmp_path / "backups"
    argv = [
        str(SCRIPT),
        "--repository",
        str(repo_root),
        "background",
        "--state-root",
        str(state),
    ]

    with monkeypatch.context() as patch:
        patch.setattr("sys.argv", argv)
        assert cli.main() == 0
    baseline = json.loads(capsys.readouterr().out)
    assert baseline["status"] == "succeeded"
    status_path = repo_root / "background-status.json"
    before_bytes = status_path.read_bytes()

    with monkeypatch.context() as patch:
        patch.setattr(
            background_backup,
            "read_background_status",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                OSError(errno.EIO, os.strerror(errno.EIO))
            ),
        )
        patch.setattr("sys.argv", argv)
        with pytest.raises(OSError) as eio_exc:
            cli.main()
    assert eio_exc.value.errno == errno.EIO
    assert status_path.read_bytes() == before_bytes
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    logged = json.loads(lines[0])
    assert logged["status"] == "failed"
    assert "OSError" in logged["error"]
    assert json.loads(status_path.read_bytes())["lastBackupId"] == baseline["lastBackupId"]


def test_cli_background_deferral_write_failure_preserves_exit_zero_and_stdout_reason(
    tmp_path, monkeypatch, capsys
):
    import errno
    import os

    from trading_max import background_backup
    from trading_max import physical_recovery as physical
    from trading_max.backup_repository import BackupRepository
    from trading_max.recovery_checkpoint import checkpoint

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE synthetic(value TEXT)")
    for n in range(260):
        (state / f"fixture-{n}.txt").write_text(f"synthetic-{n}")
    service = tmp_path / "service"
    service.mkdir()
    repo_root = service / "backups/repository"
    repo = BackupRepository(repo_root)
    captured = checkpoint(repo, state)
    status_path = repo_root / "background-status.json"
    real_atomic_json = background_backup.atomic_json

    def fail_deferred_write(path, value):
        if path == status_path and value.get("status") == "deferred":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return real_atomic_json(path, value)

    argv = [
        str(SCRIPT),
        "--repository",
        str(repo_root),
        "--max-seconds",
        "1800",
        "background",
        "--state-root",
        str(state),
        "--service-root",
        str(service),
    ]

    # 1. Cooperative deployment yield -> exit 0, stdout deferred/interrupted + statusWriteError.
    request = service / ".deployment-request-cli-enospc.json"
    original_report = cli.report_progress

    def yield_on_verify(details):
        original_report(details)
        if details["phase"] == "verifying-physical-bytes":
            request.write_text(json.dumps({"pid": os.getpid()}))

    with monkeypatch.context() as patch:
        patch.setattr(cli, "report_progress", yield_on_verify)
        patch.setattr(background_backup, "atomic_json", fail_deferred_write)
        patch.setattr("sys.argv", argv)
        assert cli.main() == 0
    request.unlink()
    yield_lines = capsys.readouterr().out.splitlines()
    assert len(yield_lines) == 1
    yield_payload = json.loads(yield_lines[0])
    assert yield_payload["status"] == "deferred"
    assert yield_payload["reason"] == "interrupted"
    assert "OSError" in yield_payload["statusWriteError"]

    # 2. Upstream I/O TimeoutError -> exit 0, stdout deferred/timeout + statusWriteError.
    staging = Path(captured["checkpoint"]).parent / "state"
    real_digest = physical.digest_file

    def raise_etimedout(path):
        if path.is_relative_to(staging):
            raise TimeoutError(errno.ETIMEDOUT, os.strerror(errno.ETIMEDOUT))
        return real_digest(path)

    with monkeypatch.context() as patch:
        patch.setattr(physical, "digest_file", raise_etimedout)
        patch.setattr(background_backup, "atomic_json", fail_deferred_write)
        patch.setattr("sys.argv", argv)
        assert cli.main() == 0
    timeout_lines = capsys.readouterr().out.splitlines()
    assert len(timeout_lines) == 1
    timeout_payload = json.loads(timeout_lines[0])
    assert timeout_payload["status"] == "deferred"
    assert timeout_payload["reason"] == "timeout"
    assert "OSError" in timeout_payload["statusWriteError"]

    # 3. Time-budget exhaustion -> exit 0, stdout deferred/time-budget + statusWriteError.
    clock = [100.0]

    def exceed_on_verify(details):
        original_report(details)
        if details["phase"] == "verifying-physical-bytes":
            clock[0] += 1801.0

    with monkeypatch.context() as patch:
        patch.setattr(background_backup.time, "monotonic", lambda: clock[0])
        patch.setattr(cli.time, "monotonic", lambda: clock[0])
        patch.setattr(cli, "report_progress", exceed_on_verify)
        patch.setattr(background_backup, "atomic_json", fail_deferred_write)
        patch.setattr("sys.argv", argv)
        assert cli.main() == 0
    budget_lines = capsys.readouterr().out.splitlines()
    assert len(budget_lines) == 1
    budget_payload = json.loads(budget_lines[0])
    assert budget_payload["status"] == "deferred"
    assert budget_payload["reason"] == "time-budget"
    assert "OSError" in budget_payload["statusWriteError"]


def test_cli_broken_stdout_pipe_and_flush_failures_preserve_exit_code(
    tmp_path, monkeypatch, capsys
):
    import subprocess
    import sys

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE synthetic(value TEXT)")
    repo_root = tmp_path / "backups"

    # 1. Real subprocess with closed stdout pipe and invalid --max-seconds keeps exit code 2
    #    (never CPython shutdown exit 120).
    bad_budget_proc = subprocess.Popen(  # noqa: S603 - execute local manage_backups.py with synthetic paths
        [
            sys.executable,
            str(SCRIPT),
            "--repository",
            str(repo_root),
            "--max-seconds",
            "0",
            "background",
            "--state-root",
            str(state),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert bad_budget_proc.stdout is not None
    assert bad_budget_proc.stderr is not None
    bad_budget_proc.stdout.close()
    bad_budget_err = bad_budget_proc.stderr.read().decode()
    assert bad_budget_proc.wait() == 2
    assert "--max-seconds must be finite and positive" in bad_budget_err
    assert "BrokenPipeError" in bad_budget_err
    assert "Exception ignored" not in bad_budget_err

    # 2. Real subprocess with closed stdout pipe and missing --state-root also keeps exit code 2.
    missing_arg_proc = subprocess.Popen(  # noqa: S603 - execute local manage_backups.py with synthetic paths
        [
            sys.executable,
            str(SCRIPT),
            "--repository",
            str(repo_root),
            "background",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert missing_arg_proc.stdout is not None
    assert missing_arg_proc.stderr is not None
    missing_arg_proc.stdout.close()
    missing_arg_err = missing_arg_proc.stderr.read().decode()
    assert missing_arg_proc.wait() == 2
    assert "Exception ignored" not in missing_arg_err

    # 3. Real subprocess with closed stdout pipe on healthy background run keeps exit code 0.
    ok_proc = subprocess.Popen(  # noqa: S603 - execute local manage_backups.py with synthetic paths
        [
            sys.executable,
            str(SCRIPT),
            "--repository",
            str(repo_root),
            "background",
            "--state-root",
            str(state),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert ok_proc.stdout is not None
    assert ok_proc.stderr is not None
    ok_proc.stdout.close()
    ok_err = ok_proc.stderr.read().decode()
    assert ok_proc.wait() == 0
    assert "Exception ignored" not in ok_err
    assert json.loads((repo_root / "background-status.json").read_bytes())["status"] == "succeeded"

    # 4. Explicit stdout flush failure on normal background return still returns 0 and logs stderr.
    with monkeypatch.context() as patch:
        real_stdout_flush = sys.stdout.flush

        def fail_flush():
            raise BrokenPipeError("flush broken pipe")

        patch.setattr(sys.stdout, "flush", fail_flush)
        patch.setattr(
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
        patch.setattr(sys.stdout, "flush", real_stdout_flush)
    err_lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert any(
        event.get("phase") == "status-write-error"
        and "BrokenPipeError" in event.get("stdoutWriteError", "")
        for event in err_lines
    )

    # 5. Non-background commands (e.g. status) preserve their 1.97.10 broken-pipe exit code (120).
    status_pipe_proc = subprocess.Popen(  # noqa: S603 - execute local manage_backups.py with synthetic paths
        [
            sys.executable,
            str(SCRIPT),
            "--repository",
            str(repo_root),
            "status",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert status_pipe_proc.stdout is not None
    assert status_pipe_proc.stderr is not None
    status_pipe_proc.stdout.close()
    status_pipe_err = status_pipe_proc.stderr.read().decode()
    assert status_pipe_proc.wait() == 120
    assert "BrokenPipeError" in status_pipe_err


def test_cli_background_partial_write_failure_emits_no_double_record(tmp_path, monkeypatch, capsys):
    import errno
    import os
    import subprocess
    import sys

    from trading_max import background_backup
    from trading_max.backup_repository import BackupRepository

    assert "TRADING_MAX_STATUS_EMITTED_FILE" not in SCRIPT.read_text(encoding="utf-8")

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE synthetic(value TEXT)")
    repo_root = tmp_path / "backups"
    BackupRepository(repo_root)
    argv = [
        str(SCRIPT),
        "--repository",
        str(repo_root),
        "background",
        "--state-root",
        str(state),
    ]

    # 1. Short or partial raw os.write on stdout must be treated as a write failure,
    #    never write the remainder separately or emit a second record, and keep exit code.
    partial_hook = tmp_path / "partial_stdout_hook"
    partial_hook.mkdir()
    (partial_hook / "sitecustomize.py").write_text(
        "import json, os, sys\n"
        "if sys.argv and sys.argv[0].endswith('manage_backups.py'):\n"
        "    real_os_write = os.write\n"
        "    real_stdout = sys.stdout\n"
        "    trace_file = os.environ.get('PARTIAL_WRITE_TRACE')\n"
        "    mode = os.environ.get('PARTIAL_WRITE_MODE', 'short')\n"
        "    class NoBufferedWriteStdout:\n"
        "        def __init__(self, target):\n"
        "            self._target = target\n"
        "        @property\n"
        "        def closed(self):\n"
        "            return self._target.closed\n"
        "        @property\n"
        "        def encoding(self):\n"
        "            return self._target.encoding\n"
        "        @property\n"
        "        def errors(self):\n"
        "            return self._target.errors\n"
        "        def write(self, text):\n"
        "            raise AssertionError('status record must bypass buffered sys.stdout.write')\n"
        "        def flush(self):\n"
        "            return self._target.flush()\n"
        "        def fileno(self):\n"
        "            return self._target.fileno()\n"
        "        def close(self):\n"
        "            return self._target.close()\n"
        "    sys.stdout = NoBufferedWriteStdout(real_stdout)\n"
        "    def hooked_write(fd, data):\n"
        "        if fd == 1:\n"
        "            if trace_file:\n"
        "                with open(trace_file, 'a', encoding='utf-8') as fh:\n"
        "                    fh.write(json.dumps({'len': len(data), 'nl': data.endswith(b'\\n')}) + '\\n')\n"
        "            if mode == 'short':\n"
        "                return real_os_write(fd, data[:16])\n"
        "            if mode == 'zero':\n"
        "                return 0\n"
        "            if mode == 'broken_after_partial':\n"
        "                real_os_write(fd, data[:16])\n"
        "                raise BrokenPipeError('partial stdout write failed')\n"
        "        return real_os_write(fd, data)\n"
        "    os.write = hooked_write\n",
        encoding="utf-8",
    )
    short_trace = tmp_path / "short_trace.jsonl"
    hook_env = {
        **os.environ,
        "PYTHONPATH": str(partial_hook)
        + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
        "PARTIAL_WRITE_TRACE": str(short_trace),
        "PARTIAL_WRITE_MODE": "short",
    }
    partial_proc = subprocess.run(  # noqa: S603 - execute local manage_backups.py with synthetic paths
        [
            sys.executable,
            str(SCRIPT),
            "--repository",
            str(repo_root),
            "--max-seconds",
            "0",
            "background",
            "--state-root",
            str(state),
        ],
        env=hook_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert partial_proc.returncode == 2
    assert partial_proc.stdout.startswith('{"runId":')
    assert len(partial_proc.stdout) == 16
    assert "\n" not in partial_proc.stdout
    short_calls = [
        json.loads(line) for line in short_trace.read_text(encoding="utf-8").splitlines()
    ]
    assert len(short_calls) == 1
    assert short_calls[0]["nl"] is True and short_calls[0]["len"] > 16
    err_diagnostics = [
        json.loads(line) for line in partial_proc.stderr.splitlines() if line.startswith("{")
    ]
    assert any(
        item.get("phase") == "status-write-error"
        and "OSError" in item.get("stdoutWriteError", "")
        and "short write" in item.get("stdoutWriteError", "")
        for item in err_diagnostics
    )

    zero_trace = tmp_path / "zero_trace.jsonl"
    zero_repo = tmp_path / "zero_backups"
    BackupRepository(zero_repo)
    zero_proc = subprocess.run(  # noqa: S603 - execute local manage_backups.py with synthetic paths
        [
            sys.executable,
            str(SCRIPT),
            "--repository",
            str(zero_repo),
            "background",
            "--state-root",
            str(state),
        ],
        env={**hook_env, "PARTIAL_WRITE_TRACE": str(zero_trace), "PARTIAL_WRITE_MODE": "zero"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert zero_proc.returncode == 0
    assert zero_proc.stdout == ""
    zero_calls = [json.loads(line) for line in zero_trace.read_text(encoding="utf-8").splitlines()]
    assert len(zero_calls) == 1
    assert zero_calls[0]["nl"] is True
    assert any(
        item.get("phase") == "status-write-error"
        and "short write" in item.get("stdoutWriteError", "")
        for item in (
            json.loads(line) for line in zero_proc.stderr.splitlines() if line.startswith("{")
        )
    )

    pipe_trace = tmp_path / "pipe_trace.jsonl"
    pipe_proc = subprocess.run(  # noqa: S603 - execute local manage_backups.py with synthetic paths
        [
            sys.executable,
            str(SCRIPT),
            "--repository",
            str(repo_root),
            "--max-seconds",
            "0",
            "background",
            "--state-root",
            str(state),
        ],
        env={
            **hook_env,
            "PARTIAL_WRITE_TRACE": str(pipe_trace),
            "PARTIAL_WRITE_MODE": "broken_after_partial",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert pipe_proc.returncode == 2
    assert pipe_proc.stdout.startswith('{"runId":')
    assert len(pipe_proc.stdout) == 16
    assert "\n" not in pipe_proc.stdout
    assert len(pipe_trace.read_text(encoding="utf-8").splitlines()) == 1
    assert any(
        item.get("phase") == "status-write-error"
        and "BrokenPipeError" in item.get("stdoutWriteError", "")
        for item in (
            json.loads(line) for line in pipe_proc.stderr.splitlines() if line.startswith("{")
        )
    )

    # 2. Disk status write failing part-way after save('running') still emits exactly one
    #    failed JSON line on stdout with runId, original error, and statusWriteError.
    real_atomic_json = background_backup.atomic_json
    write_calls = [0]

    def fail_on_terminal_write(path, value):
        write_calls[0] += 1
        if value.get("status") == "failed":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return real_atomic_json(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(background_backup, "atomic_json", fail_on_terminal_write)
        patch.setattr(
            background_backup,
            "archive_checkpoint",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("mid-run failure")),
        )
        patch.setattr("sys.argv", argv)
        with pytest.raises(RuntimeError, match="mid-run failure"):
            cli.main()
    assert write_calls[0] >= 2
    out_lines = capsys.readouterr().out.splitlines()
    assert len(out_lines) == 1
    payload = json.loads(out_lines[0])
    assert payload["status"] == "failed"
    assert payload["runId"]
    assert payload["error"] == "RuntimeError: mid-run failure"
    assert "OSError" in payload["statusWriteError"]

    # 3. Serialization failure after run_background returns emits exactly one fallback JSON line.
    with monkeypatch.context() as patch:
        patch.setattr(
            cli,
            "run_background",
            lambda *args, **kwargs: {
                "status": "succeeded",
                "runId": kwargs.get("run_id"),
                "maintenance": object(),
            },
        )
        patch.setattr("sys.argv", argv)
        assert cli.main() == 0
    fallback_lines = capsys.readouterr().out.splitlines()
    assert len(fallback_lines) == 1
    fallback_payload = json.loads(fallback_lines[0])
    assert fallback_payload["status"] == "succeeded"
    assert fallback_payload["runId"]
    assert "TypeError" in fallback_payload["statusRecordError"]


def test_cli_background_concurrent_shared_status_update_keeps_failing_run_record(
    tmp_path, monkeypatch, capsys
):
    from trading_max import background_backup
    from trading_max.backup_repository import BackupRepository, atomic_json

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE synthetic(value TEXT)")
    repo_root = tmp_path / "backups"
    BackupRepository(repo_root)
    argv = [
        str(SCRIPT),
        "--repository",
        str(repo_root),
        "background",
        "--state-root",
        str(state),
    ]

    # 1. Run 1 fails inside run_background, and before _background_failure_record reads disk,
    #    a concurrent Run 2 overwrites background-status.json with its own runId (including with
    #    the same error message). Run 1 must still emit its own record for its own runId.
    observed_run_ids: list[str] = []
    real_run_background = cli.run_background

    def fail_then_concurrent_overwrite(*args, **kwargs):
        observed_run_ids.append(kwargs["run_id"])
        try:
            return real_run_background(*args, **kwargs)
        except RuntimeError:
            atomic_json(
                repo_root / "background-status.json",
                {
                    "runId": "concurrent-other-run",
                    "status": "failed",
                    "reason": None,
                    "startedAt": "2999-01-01T00:00:00+00:00",
                    "updatedAt": "2999-01-01T00:00:01+00:00",
                    "error": "RuntimeError: shared fault",
                    "lastError": "RuntimeError: shared fault",
                },
            )
            raise

    with monkeypatch.context() as patch:
        patch.setattr(
            background_backup,
            "_queued_checkpoints",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("shared fault")),
        )
        patch.setattr(cli, "run_background", fail_then_concurrent_overwrite)
        patch.setattr("sys.argv", argv)
        with pytest.raises(RuntimeError, match="shared fault"):
            cli.main()
    lines_1 = capsys.readouterr().out.splitlines()
    assert len(lines_1) == 1
    rec_1 = json.loads(lines_1[0])
    assert rec_1["runId"] == observed_run_ids[0]
    assert rec_1["runId"] != "concurrent-other-run"
    assert rec_1["status"] == "failed"
    assert rec_1["error"] == "RuntimeError: shared fault"

    # 2. Run 1 fails on lock contention (or pre-lock error) while Run 2 concurrently updates
    #    background-status.json to succeeded: Run 1 still emits its failed record with its runId,
    #    and Run 2's succeeded status on disk remains untouched.
    def concurrent_success_before_fail(*args, **kwargs):
        observed_run_ids.append(kwargs["run_id"])
        atomic_json(
            repo_root / "background-status.json",
            {
                "runId": "concurrent-succeeded-run",
                "status": "succeeded",
                "lastBackupId": "20261203T000000Z-aaaaaaaaaaaa",
                "updatedAt": "2999-01-01T00:00:05+00:00",
            },
        )
        raise RuntimeError("another maintenance operation holds the lock")

    with monkeypatch.context() as patch:
        patch.setattr(cli, "run_background", concurrent_success_before_fail)
        patch.setattr("sys.argv", argv)
        with pytest.raises(RuntimeError, match="holds the lock"):
            cli.main()
    lines_2 = capsys.readouterr().out.splitlines()
    assert len(lines_2) == 1
    rec_2 = json.loads(lines_2[0])
    assert rec_2["runId"] == observed_run_ids[1]
    assert rec_2["runId"] != rec_1["runId"]
    assert rec_2["status"] == "failed"
    assert rec_2["error"] == "RuntimeError: another maintenance operation holds the lock"
    disk_status = json.loads((repo_root / "background-status.json").read_bytes())
    assert disk_status["runId"] == "concurrent-succeeded-run"
    assert disk_status["status"] == "succeeded"

    # 3. Even if a concurrent writer updates background-status.json with the identical error and a
    #    newer timestamp while Run 1's run_background raised without writing status_out, Run 1 never
    #    adopts the other run's record.
    def concurrent_same_error(*args, **kwargs):
        observed_run_ids.append(kwargs["run_id"])
        atomic_json(
            repo_root / "background-status.json",
            {
                "runId": "other-run-same-error",
                "status": "failed",
                "reason": None,
                "startedAt": "2999-01-01T00:00:00+00:00",
                "updatedAt": "2999-01-01T00:00:05+00:00",
                "seconds": 999.0,
                "error": "ValueError: concurrent same fault",
                "lastError": "ValueError: concurrent same fault",
            },
        )
        raise ValueError("concurrent same fault")

    with monkeypatch.context() as patch:
        patch.setattr(cli, "run_background", concurrent_same_error)
        patch.setattr("sys.argv", argv)
        with pytest.raises(ValueError, match="concurrent same fault"):
            cli.main()
    lines_3 = capsys.readouterr().out.splitlines()
    assert len(lines_3) == 1
    rec_3 = json.loads(lines_3[0])
    assert rec_3["runId"] == observed_run_ids[2]
    assert rec_3["runId"] != "other-run-same-error"
    assert rec_3["seconds"] != 999.0
    assert rec_3["error"] == "ValueError: concurrent same fault"

    # 4. Real concurrent subprocesses: Run A holds the lock and succeeds (updating the shared
    #    background-status.json), while Run B concurrently fails on lock contention. Both emit
    #    their own stdout JSON records with distinct runIds and Run B's failed record is kept.
    import os
    import subprocess
    import sys
    import time

    for index in range(400):
        (state / f"concurrent-{index:04d}.txt").write_text(f"data-{index}\n", encoding="utf-8")

    holder_ready = tmp_path / "holder_ready.txt"
    concurrent_hook = tmp_path / "concurrent_hook"
    concurrent_hook.mkdir()
    (concurrent_hook / "sitecustomize.py").write_text(
        "import os, sys, time\n"
        "if os.environ.get('HOLD_LOCK_BRIEF') == '1' and sys.argv and sys.argv[0].endswith('manage_backups.py'):\n"
        "    from trading_max import background_backup\n"
        "    real_save = background_backup.atomic_json\n"
        "    def slow_atomic(path, value):\n"
        "        res = real_save(path, value)\n"
        "        if value.get('status') == 'running' and not os.path.exists(os.environ['HOLDER_READY_FILE']):\n"
        "            with open(os.environ['HOLDER_READY_FILE'], 'w') as fh:\n"
        "                fh.write('ready')\n"
        "            time.sleep(0.5)\n"
        "        return res\n"
        "    background_backup.atomic_json = slow_atomic\n",
        encoding="utf-8",
    )
    proc_a_env = {
        **os.environ,
        "PYTHONPATH": str(concurrent_hook)
        + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
        "HOLD_LOCK_BRIEF": "1",
        "HOLDER_READY_FILE": str(holder_ready),
    }
    proc_a = subprocess.Popen(  # noqa: S603 - execute local manage_backups.py with synthetic paths
        [
            sys.executable,
            str(SCRIPT),
            "--repository",
            str(repo_root),
            "background",
            "--force",
            "--state-root",
            str(state),
        ],
        env=proc_a_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not holder_ready.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("timed out waiting for concurrent holder")
            time.sleep(0.02)
        proc_b = subprocess.run(  # noqa: S603 - execute local manage_backups.py with synthetic paths
            [
                sys.executable,
                str(SCRIPT),
                "--repository",
                str(repo_root),
                "background",
                "--force",
                "--state-root",
                str(state),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        out_a, err_a = proc_a.communicate(timeout=15)
    finally:
        if proc_a.poll() is None:
            proc_a.kill()
            proc_a.wait(timeout=5)

    assert proc_a.returncode == 0, err_a
    assert proc_b.returncode != 0
    lines_a = out_a.splitlines()
    lines_b = proc_b.stdout.splitlines()
    assert len(lines_a) == 1
    assert len(lines_b) == 1
    payload_a = json.loads(lines_a[0])
    payload_b = json.loads(lines_b[0])
    assert payload_a["status"] == "succeeded"
    assert payload_b["status"] == "failed"
    assert "holds the lock" in payload_b["error"]
    assert payload_a["runId"] != payload_b["runId"]
    final_shared = json.loads((repo_root / "background-status.json").read_bytes())
    assert final_shared["runId"] == payload_a["runId"]
    assert final_shared["status"] == "succeeded"


def test_cli_background_concurrent_append_log_keeps_large_records_on_separate_lines(tmp_path):
    import os
    import subprocess
    import sys
    import time

    from trading_max.backup_repository import atomic_json, read_background_status

    state = tmp_path / "state"
    state.mkdir()
    with sqlite3.connect(state / "trading_max.db") as connection:
        connection.execute("CREATE TABLE synthetic(value TEXT)")
    repo_root = tmp_path / "backups"

    # 1. Seed a fresh succeeded baseline, then add synthetic historical checkpointIssues
    #    so Process A's idle status JSON (>46 KiB) exceeds Python's 8 KiB stream buffer.
    init_proc = subprocess.run(  # noqa: S603 - execute local manage_backups.py with synthetic paths
        [
            sys.executable,
            str(SCRIPT),
            "--repository",
            str(repo_root),
            "background",
            "--state-root",
            str(state),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert init_proc.returncode == 0, init_proc.stderr
    status = read_background_status(repo_root)
    status["checkpointIssues"] = {
        f"20261202T{index:06d}Z-deadbeef0000": {
            "kind": "retrying",
            "reason": "synthetic historical diagnostic " + ("x" * 180),
            "recordedAt": "2026-12-02T00:00:00+00:00",
        }
        for index in range(180)
    }
    atomic_json(repo_root / "background-status.json", status)

    # 2. Reviewer's two-process O_APPEND reproduction:
    #    Process A (idle, >46 KiB) and Process B (lock contention, exit 1) append to the
    #    same log opened with O_APPEND. Hook pauses A at the stdout emission boundary
    #    without altering any bytes while B runs against the locked repository.
    hook_dir = tmp_path / "append_hook"
    hook_dir.mkdir()
    (hook_dir / "sitecustomize.py").write_text(
        "import json, os, sys, time\n"
        "if sys.argv and sys.argv[0].endswith('manage_backups.py'):\n"
        "    ready = os.environ.get('HOOK_READY_FILE')\n"
        "    release = os.environ.get('HOOK_RELEASE_FILE')\n"
        "    info_file = os.environ.get('HOOK_INFO_FILE')\n"
        "    info = {'stdoutWriteCalls': 0, 'osWriteCalls': []}\n"
        "    real_stdout = sys.stdout\n"
        "    real_stdout_write = real_stdout.write\n"
        "    def wait_for_release():\n"
        "        if ready and not os.path.exists(ready):\n"
        "            with open(ready, 'w', encoding='utf-8') as fh:\n"
        "                fh.write('ready')\n"
        "        if release:\n"
        "            deadline = time.monotonic() + 10.0\n"
        "            while not os.path.exists(release) and time.monotonic() < deadline:\n"
        "                time.sleep(0.01)\n"
        "    def traced_stdout_write(text):\n"
        "        info['stdoutWriteCalls'] += 1\n"
        "        if info_file:\n"
        "            with open(info_file, 'w', encoding='utf-8') as fh:\n"
        "                json.dump(info, fh)\n"
        "        res = real_stdout_write(text)\n"
        "        if len(text) > 8192:\n"
        "            real_stdout.flush()\n"
        "            wait_for_release()\n"
        "        return res\n"
        "    real_stdout.write = traced_stdout_write\n"
        "    real_os_write = os.write\n"
        "    def traced_os_write(fd, data):\n"
        "        if fd == 1 and len(data) > 40000:\n"
        "            info['osWriteCalls'].append({'len': len(data), 'endsWithNewline': data.endswith(b'\\n')})\n"
        "            if info_file:\n"
        "                with open(info_file, 'w', encoding='utf-8') as fh:\n"
        "                    json.dump(info, fh)\n"
        "            wait_for_release()\n"
        "        return real_os_write(fd, data)\n"
        "    os.write = traced_os_write\n",
        encoding="utf-8",
    )

    log_path = tmp_path / "backup.log"
    ready_file = tmp_path / "a_ready.txt"
    release_file = tmp_path / "a_release.txt"
    info_file = tmp_path / "a_info.json"
    env_a = {
        **os.environ,
        "PYTHONPATH": str(hook_dir)
        + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
        "HOOK_READY_FILE": str(ready_file),
        "HOOK_RELEASE_FILE": str(release_file),
        "HOOK_INFO_FILE": str(info_file),
    }

    fd_a = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        proc_a = subprocess.Popen(  # noqa: S603 - execute local manage_backups.py with synthetic paths
            [
                sys.executable,
                str(SCRIPT),
                "--repository",
                str(repo_root),
                "background",
                "--state-root",
                str(state),
            ],
            env=env_a,
            stdout=fd_a,
            stderr=subprocess.PIPE,
            text=True,
        )
    finally:
        os.close(fd_a)

    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.exists():
            if proc_a.poll() is not None:
                raise AssertionError(f"proc_a exited early: {proc_a.stderr.read()}")
            if time.monotonic() >= deadline:
                raise TimeoutError("timed out waiting for proc_a stdout pause")
            time.sleep(0.01)

        with exclusive_lock(repo_root / ".background.lock"):
            fd_b = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                proc_b = subprocess.run(  # noqa: S603 - execute local manage_backups.py with synthetic paths
                    [
                        sys.executable,
                        str(SCRIPT),
                        "--repository",
                        str(repo_root),
                        "background",
                        "--state-root",
                        str(state),
                    ],
                    stdout=fd_b,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=False,
                )
            finally:
                os.close(fd_b)

        release_file.write_text("go", encoding="utf-8")
        _, err_a = proc_a.communicate(timeout=15)
    finally:
        if proc_a.poll() is None:
            proc_a.kill()
            proc_a.wait(timeout=5)

    assert proc_a.returncode == 0, err_a
    assert proc_b.returncode == 1
    raw_log = log_path.read_text(encoding="utf-8")
    assert raw_log.endswith("\n")
    log_lines = raw_log.splitlines()
    assert len(log_lines) == 2
    assert all(log_lines)
    records = [json.loads(line) for line in log_lines]
    by_status = {record["status"]: record for record in records}
    assert set(by_status) == {"idle", "failed"}
    idle_line = next(line for line in log_lines if json.loads(line)["status"] == "idle")
    assert len(idle_line) > 40000
    assert by_status["idle"]["reason"] == "recovery-point-current"
    assert len(by_status["idle"]["checkpointIssues"]) == 180
    assert "holds the lock" in by_status["failed"]["error"]
    assert by_status["idle"]["runId"] != by_status["failed"]["runId"]

    hook_info = json.loads(info_file.read_text(encoding="utf-8"))
    assert hook_info["stdoutWriteCalls"] == 0
    assert len(hook_info["osWriteCalls"]) == 1
    assert hook_info["osWriteCalls"][0]["endsWithNewline"] is True
    assert hook_info["osWriteCalls"][0]["len"] > 40000

    # 3. Also verify two concurrent processes racing on raw os.write(fd, ...) >40 KiB
    #    at a barrier into the same O_APPEND log produce two cleanly parseable lines.
    import shutil

    repo_root_2 = tmp_path / "backups_2"
    shutil.copytree(repo_root, repo_root_2)
    race_log = tmp_path / "race-backup.log"
    ready_1 = tmp_path / "race_1_ready.txt"
    ready_2 = tmp_path / "race_2_ready.txt"
    go_file = tmp_path / "race_go.txt"

    fd_1 = os.open(race_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    fd_2 = os.open(race_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        race_1 = subprocess.Popen(  # noqa: S603 - execute local manage_backups.py with synthetic paths
            [
                sys.executable,
                str(SCRIPT),
                "--repository",
                str(repo_root),
                "background",
                "--state-root",
                str(state),
            ],
            env={
                **os.environ,
                "PYTHONPATH": env_a["PYTHONPATH"],
                "HOOK_READY_FILE": str(ready_1),
                "HOOK_RELEASE_FILE": str(go_file),
            },
            stdout=fd_1,
            stderr=subprocess.PIPE,
            text=True,
        )
        race_2 = subprocess.Popen(  # noqa: S603 - execute local manage_backups.py with synthetic paths
            [
                sys.executable,
                str(SCRIPT),
                "--repository",
                str(repo_root_2),
                "background",
                "--state-root",
                str(state),
            ],
            env={
                **os.environ,
                "PYTHONPATH": env_a["PYTHONPATH"],
                "HOOK_READY_FILE": str(ready_2),
                "HOOK_RELEASE_FILE": str(go_file),
            },
            stdout=fd_2,
            stderr=subprocess.PIPE,
            text=True,
        )
    finally:
        os.close(fd_1)
        os.close(fd_2)

    try:
        deadline = time.monotonic() + 10.0
        while not (ready_1.exists() and ready_2.exists()):
            if time.monotonic() >= deadline:
                raise TimeoutError("timed out waiting for concurrent writers")
            time.sleep(0.01)
        go_file.write_text("go", encoding="utf-8")
        _, race_err_1 = race_1.communicate(timeout=15)
        _, race_err_2 = race_2.communicate(timeout=15)
    finally:
        for proc in (race_1, race_2):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    assert race_1.returncode == 0, race_err_1
    assert race_2.returncode == 0, race_err_2
    race_raw = race_log.read_text(encoding="utf-8")
    assert race_raw.endswith("\n")
    race_lines = race_raw.splitlines()
    assert len(race_lines) == 2 and all(race_lines)
    race_records = [json.loads(line) for line in race_lines]
    assert all(len(line) > 40000 for line in race_lines)
    assert all(rec["status"] == "idle" for rec in race_records)
    assert len({rec["runId"] for rec in race_records}) == 2
