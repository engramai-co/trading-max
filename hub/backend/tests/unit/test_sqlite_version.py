from __future__ import annotations

import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
from trading_max.infrastructure import sqlite_version
from trading_max.infrastructure.sqlite_version import (
    FIXED_BACKPORT_SOURCE_IDS,
    SQLITE_PROBE_SNIPPET,
    SqliteGateError,
    SqliteProbeError,
    check_python_sqlite,
    evaluate_sqlite_version,
    get_sqlite_runtime_info,
    parse_sqlite_version,
    probe_python_sqlite,
)

AFFECTED_VERSION = "3.50.4"
AFFECTED_SOURCE_ID = "2025-07-30 19:33:53 synthetic-3504-source-id"
SAFE_SOURCE_ID = "2026-03-13 10:38:09 synthetic-3513-source-id"
OFFICIAL_3446_BACKPORT_ID = (
    "2026-03-05 01:38:19 863c171b76cd36e0c71662d4a50d84da531cc7fbead893d02459577febdf6396"
)
OFFICIAL_3507_BACKPORT_ID = (
    "2026-03-05 01:44:06 c7facf7ac58d2cdac619a2da838c5fd5c5270f52b3458c7881b5a4fca1ca4791"
)


def _write_fake_python(
    path: Path,
    output: str,
    *,
    exit_code: int = 0,
    stderr: str = "",
) -> Path:
    path.write_text(
        "#!/bin/sh\n"
        + (f"printf '%s\\n' {stderr!r} >&2\n" if stderr else "")
        + f"printf '%s\\n' {output!r}\n"
        + f"exit {exit_code}\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def test_parse_sqlite_version() -> None:
    assert parse_sqlite_version("3.51.3") == (3, 51, 3, 0)
    assert parse_sqlite_version("3.53.1") == (3, 53, 1, 0)
    assert parse_sqlite_version("3.51.3.2") == (3, 51, 3, 2)
    for bad in (
        "",
        "3.51",
        "3.51.x",
        "3.51.3-beta",
        "not-a-version",
        "3.51." + "0" * 5000,
        "9" * 5000 + ".0.0",
        "3.51.3." + "1" * 20,
        None,
    ):
        assert parse_sqlite_version(bad) is None


def test_evaluate_sqlite_version_handles_overlong_numeric_fields_without_raising() -> None:
    overlong = evaluate_sqlite_version("3.51." + "0" * 5000, SAFE_SOURCE_ID)
    assert overlong.allowed is False
    assert overlong.status == "unparsable"
    assert overlong.reason == "unparsable_version"
    assert overlong.version == "unknown"
    assert "\n" not in overlong.format_gate_error()


def test_evaluate_sqlite_version_default_policy_cases() -> None:
    assert OFFICIAL_3446_BACKPORT_ID in FIXED_BACKPORT_SOURCE_IDS
    assert OFFICIAL_3507_BACKPORT_ID in FIXED_BACKPORT_SOURCE_IDS

    passed = evaluate_sqlite_version("3.51.3", SAFE_SOURCE_ID)
    assert passed.allowed is True
    assert passed.status == "ok"
    assert passed.reason == "minimum_version_met"

    newer = evaluate_sqlite_version("3.53.1", SAFE_SOURCE_ID)
    assert newer.allowed is True
    assert newer.status == "ok"

    affected = evaluate_sqlite_version(AFFECTED_VERSION, AFFECTED_SOURCE_ID)
    assert affected.allowed is False
    assert affected.status == "affected"
    assert affected.reason == "affected_version"
    assert AFFECTED_VERSION in affected.format_gate_error()
    assert "\n" not in affected.format_gate_error()

    boundary = evaluate_sqlite_version("3.51.2", SAFE_SOURCE_ID)
    assert boundary.allowed is False
    assert boundary.status == "affected"

    for version, official_id in (
        ("3.44.6", OFFICIAL_3446_BACKPORT_ID),
        ("3.50.7", OFFICIAL_3507_BACKPORT_ID),
    ):
        backport = evaluate_sqlite_version(version, official_id)
        assert backport.allowed is True
        assert backport.status == "backport"
        assert backport.reason == "official_backport"

        unknown = evaluate_sqlite_version(version, "unlisted-source-id")
        assert unknown.allowed is False
        assert unknown.status == "affected"
        assert unknown.reason == "affected_version"

        unparsable_with_official_id = evaluate_sqlite_version("not-a-version", official_id)
        assert unparsable_with_official_id.allowed is False
        assert unparsable_with_official_id.status == "unparsable"
        assert unparsable_with_official_id.reason == "unparsable_version"
        assert "\n" not in unparsable_with_official_id.format_gate_error()

    missing_source = evaluate_sqlite_version("3.53.1", "")
    assert missing_source.allowed is False
    assert missing_source.status == "unparsable"


def test_probe_runs_in_real_python_subprocess_and_matches_direct_query() -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        direct_source_id = conn.execute("select sqlite_source_id()").fetchone()[0]
    direct_version = sqlite3.sqlite_version

    probed_version, probed_source_id = probe_python_sqlite(sys.executable)
    assert probed_version == direct_version
    assert probed_source_id == direct_source_id

    expected = evaluate_sqlite_version(direct_version, direct_source_id)
    if expected.allowed:
        assert check_python_sqlite(sys.executable) == expected
    else:
        with pytest.raises(SqliteGateError) as exc_info:
            check_python_sqlite(sys.executable)
        assert type(exc_info.value) is SqliteGateError
        assert direct_version in str(exc_info.value)
        assert "\n" not in str(exc_info.value)


def test_check_python_sqlite_gates_fail_closed(tmp_path: Path) -> None:
    safe_python = _write_fake_python(
        tmp_path / "safe-python",
        '{"version":"3.53.1","source_id":"' + SAFE_SOURCE_ID + '"}',
    )
    info = check_python_sqlite(safe_python)
    assert info.allowed is True
    assert info.version == "3.53.1"

    affected_python = _write_fake_python(
        tmp_path / "affected-python",
        '{"version":"3.50.4","source_id":"' + AFFECTED_SOURCE_ID + '"}',
    )
    with pytest.raises(SqliteGateError) as exc_info:
        check_python_sqlite(affected_python)
    message = str(exc_info.value)
    assert "3.50.4" in message
    assert AFFECTED_SOURCE_ID in message
    assert "\n" not in message

    for version, official_id in (
        ("3.44.6", OFFICIAL_3446_BACKPORT_ID),
        ("3.50.7", OFFICIAL_3507_BACKPORT_ID),
    ):
        backport_python = _write_fake_python(
            tmp_path / f"backport-{version}",
            '{"version":"' + version + '","source_id":"' + official_id + '"}',
        )
        backport_info = check_python_sqlite(backport_python)
        assert backport_info.allowed is True
        assert backport_info.status == "backport"

        unknown_same_version = _write_fake_python(
            tmp_path / f"unknown-{version}",
            '{"version":"' + version + '","source_id":"unknown-backport-id"}',
        )
        with pytest.raises(SqliteGateError):
            check_python_sqlite(unknown_same_version)

    for name, payload, exit_code in (
        ("unparsable", '{"version":"bad","source_id":"' + OFFICIAL_3507_BACKPORT_ID + '"}', 0),
        ("invalid-json", "not-json", 0),
        ("empty", "", 0),
        ("nonzero", '{"version":"3.53.1","source_id":"' + SAFE_SOURCE_ID + '"}', 1),
    ):
        broken = _write_fake_python(tmp_path / name, payload, exit_code=exit_code)
        with pytest.raises((SqliteGateError, SqliteProbeError)) as err:
            check_python_sqlite(broken)
        assert "\n" not in str(err.value)


def test_probe_error_retains_reason_without_echoing_probe_source(tmp_path: Path) -> None:
    failing = _write_fake_python(
        tmp_path / "failing-python",
        "",
        exit_code=2,
        stderr="synthetic sqlite init failure",
    )
    with pytest.raises(SqliteProbeError) as exc_info:
        probe_python_sqlite(failing)
    message = str(exc_info.value)
    assert "exit status 2" in message
    assert "synthetic sqlite init failure" in message
    assert "sqlite_source_id" not in message
    assert SQLITE_PROBE_SNIPPET not in message
    assert "\n" not in message

    with pytest.raises(SqliteProbeError) as missing_exc:
        probe_python_sqlite(tmp_path / "missing-python")
    missing_message = str(missing_exc.value)
    assert "No such file" in missing_message or "FileNotFoundError" in missing_message
    assert "sqlite_source_id" not in missing_message
    assert "\n" not in missing_message


def test_runtime_info_reports_live_sqlite_without_raising(monkeypatch) -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        expected_source = conn.execute("select sqlite_source_id()").fetchone()[0]
    live = get_sqlite_runtime_info()
    assert live.version == sqlite3.sqlite_version
    assert live.source_id == expected_source
    assert live == evaluate_sqlite_version(sqlite3.sqlite_version, expected_source)

    monkeypatch.setattr(
        sqlite_version,
        "read_linked_sqlite_identity",
        lambda: (_ for _ in ()).throw(sqlite3.OperationalError("probe failed")),
    )
    degraded = get_sqlite_runtime_info()
    assert degraded.allowed is False
    assert degraded.status == "unparsable"
    assert degraded.version == "unknown"
