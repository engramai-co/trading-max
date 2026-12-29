import json
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from trading_max.infrastructure import SnapshotStore, SqliteDatabase

ROOT = Path(__file__).resolve().parents[3]
UPGRADE = (ROOT / "deploy/local/upgrade.sh").read_text()


def _script(marker: str) -> str:
    return UPGRADE.split(marker, 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]


@pytest.fixture
def state(tmp_path):
    (tmp_path / "tm_fp_lib.py").write_text(_script("_write_fingerprint_lib() {"))
    root = tmp_path / "state"
    (root / "secrets").mkdir(parents=True)
    (root / "secrets/trading_max.env").write_text(f"TRADING_MAX_STATE_ROOT='{root}'\n")
    SqliteDatabase(root / "trading_max.db", migrations_dir=ROOT / "hub/backend/migrations").close()
    return SnapshotStore(root)


def _run(tmp_path, marker, *args, stdin=""):
    return subprocess.run(
        [sys.executable, "-c", _script(marker), ROOT, tmp_path / "state", *args],
        input=stdin,
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=30,
    )


def _backup(tmp_path, *, supervisor_signal="ready\n"):
    return _run(
        tmp_path,
        "backup_state_root() {",
        tmp_path / "backups",
        "0",
        "copy",
        "30",
        tmp_path / "fingerprint",
        tmp_path / "result",
        tmp_path,
        "upgrade",
        "fixture",
        stdin=supervisor_signal,
    )


def test_backup_refuses_to_scan_without_journal_acknowledgement(tmp_path, state):
    result = _backup(tmp_path, supervisor_signal="")
    assert result.returncode != 0
    assert "backup supervisor exited" in result.stderr
    assert not (tmp_path / "backups").exists()


def _validate(tmp_path):
    standalone = ("0", "", "", "HEAD", "0")
    no_recorded_fingerprints = ("",) * 4
    no_swap_or_journals = ("",) * 3
    return _run(
        tmp_path,
        "local validated_info\n",
        tmp_path / "backups/copy",
        *standalone,
        *no_recorded_fingerprints,
        tmp_path,
        *no_swap_or_journals,
    )


def _publish(store):
    artifact = store.artifacts.put_json(key="fixture.json", payload={"value": 1})
    return store.publish(scope="accounts", source="fixture", artifacts=[artifact])


@pytest.fixture(
    params=[
        ("missing_pointer", "missing snapshot pointer latest.json"),
        ("missing_manifest", "snapshot manifest missing"),
        ("missing_digest", "missing manifest_sha256"),
        ("empty_digest", "missing manifest_sha256"),
        ("wrong_digest", "snapshot manifest sha256 mismatch"),
        ("wrong_run", "snapshot manifest run_id mismatch"),
        ("pending", "incomplete publication marker"),
    ]
)
def snapshot_error(request, state):
    damage, reason = request.param
    snapshot = _publish(state)
    pointer = json.loads(state.latest_path.read_bytes())
    if damage == "missing_pointer":
        state.latest_path.unlink()
    elif damage == "missing_manifest":
        snapshot.path.unlink()
    elif damage == "pending":
        state.receipt_path.rename(snapshot.path.with_name(".pending-publication"))
    else:
        if damage == "missing_digest":
            del pointer["manifest_sha256"]
        elif damage == "wrong_run":
            snapshot.path.parent.rename(state.snapshots_root / "different")
            pointer["run_id"] = "different"
        else:
            pointer["manifest_sha256"] = "" if damage == "empty_digest" else "0" * 64
        state.latest_path.write_text(json.dumps(pointer))
    return reason


def test_reject_invalid_snapshot_before_backup_commit(tmp_path, snapshot_error):
    result = _backup(tmp_path)
    assert result.returncode != 0
    assert snapshot_error in result.stderr
    assert not (tmp_path / "fingerprint").exists()
    assert not list((tmp_path / "backups").iterdir())


def test_reject_invalid_snapshot_with_matching_backup_fingerprint(tmp_path, state, snapshot_error):
    copy = shutil.copytree(state.root, tmp_path / "backups/copy")
    fingerprint = runpy.run_path(str(tmp_path / "tm_fp_lib.py"))["compute_backup_fingerprint"](copy)
    fingerprint["backup_kind"] = "upgrade"
    (copy.parent / ".copy.manifest.json").write_text(json.dumps(fingerprint))
    validation = _validate(tmp_path)
    assert validation.returncode != 0
    assert snapshot_error in validation.stderr


@pytest.mark.parametrize("published", [False, True])
def test_restore_backup_reopens_same_snapshot(tmp_path, state, published):
    expected = _publish(state) if published else None
    result = _backup(tmp_path)
    assert result.returncode == 0, result.stderr
    validation = _validate(tmp_path)
    assert validation.returncode == 0, validation.stderr
    info = json.loads(validation.stdout)
    assert not (Path(info["backup_dir"]) / ".publication.lock").exists()
    _publish(state)
    swap = _run(
        tmp_path,
        'cat >"$swap_script"',
        info["backup_dir"],
        info["manifest_path"],
        tmp_path / "swap",
        "",
        "fixture",
        "synthetic-secret",
        "foreground",
        tmp_path,
        tmp_path / "restored",
        "HEAD",
        "",
        "",
        "",
    )
    assert swap.returncode == 0, swap.stderr
    assert SnapshotStore(state.root).latest() == expected
