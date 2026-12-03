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
