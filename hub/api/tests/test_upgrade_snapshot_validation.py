import json
import runpy
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from trading_max.infrastructure import SnapshotStore, SqliteDatabase
from trading_max_api.artifacts import ArtifactStore

from .conftest import seed_typed_snapshot_from_fixture
from .test_device_sessions import enroll, hub

ROOT = Path(__file__).resolve().parents[3]
UPGRADE = (ROOT / "deploy/local/upgrade.sh").read_text()


def _script(marker: str) -> str:
    return UPGRADE.split(marker, 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]


@pytest.fixture
def state(tmp_path):
    return create_state(tmp_path)


def create_state(tmp_path):
    (tmp_path / "tm_fp_lib.py").write_text(_script("_write_fingerprint_lib() {"))
    root = tmp_path / "state"
    (root / "secrets").mkdir(parents=True)
    (root / "secrets/trading_max.env").write_text(f"TRADING_MAX_STATE_ROOT='{root}'\n")
    SqliteDatabase(root / "trading_max.db", migrations_dir=ROOT / "hub/backend/migrations").close()
    return SnapshotStore(root)


def _run(tmp_path, marker, *args, stdin="", target=None):
    return subprocess.run(
        [sys.executable, "-c", _script(marker), ROOT, target or tmp_path / "state", *args],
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


def _validate(tmp_path, *, target=None):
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
        target=target,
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
    before = _publish(state)
    unacknowledged = _swap(tmp_path, info, supervisor_signal="")
    assert unacknowledged.returncode != 0
    assert "restore supervisor exited" in unacknowledged.stderr
    assert not (tmp_path / "swap").exists()
    assert SnapshotStore(state.root).latest() == before
    _swap(tmp_path, info)
    assert SnapshotStore(state.root).latest() == expected


def _swap(tmp_path, info, *, target=None, supervisor_signal="ready\n"):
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
        stdin=supervisor_signal,
        target=target,
    )
    if supervisor_signal:
        assert swap.returncode == 0, swap.stderr
    return swap


def account_history(client, headers):
    summary = client.get("/v2/dashboard/lens/overview?detail=summary", headers=headers).json()
    accounts = {a["code"]: a["totalValueGbp"] for a in summary["accounts"]}
    assert (accounts["A"], accounts["B"], summary["totalValueGbp"]) == (1200, 800, 2000)
    return {
        scope: client.get(f"/v1/dashboard/history?range=ALL&scope={scope}", headers=headers).json()[
            "nav"
        ]
        for scope in ("total", "invest", "isa")
    }


def capture_accounts(tmp_path, state, research_root):
    for code, values in (("a", (1100, 1150, 1200)), ("b", (700, 750, 800))):
        next(research_root.rglob(f"daily_nav_{code}.csv")).write_text(
            "Date,CashGBP,MarketValueGBP,SyntheticNAVGBP\n"
            + "".join(
                f"{day},100,{nav - 100},{nav}\n"
                for day, nav in zip(("2026-07-30", "2026-07-31", "2026-08-01"), values, strict=True)
            )
        )
    seed_typed_snapshot_from_fixture(research_root, ArtifactStore(state.root))

    with hub(state.root) as client:
        _, old = enroll(client)
        expected = account_history(client, old)
        assert [row["total"] for row in expected["total"]] == [1800, 1900, 2000]
        assert all(len(rows) == 3 for rows in expected.values())

    captured = datetime.now(UTC)
    backup = _backup(tmp_path)
    assert backup.returncode == 0, backup.stderr
    return captured, old, expected


def restore_accounts(home, target, old, expected):
    (home / "tm_fp_lib.py").write_text(_script("_write_fingerprint_lib() {"))
    refused = _validate(home)
    assert refused.returncode != 0 and "does not match target state root" in refused.stderr
    validation = _validate(home, target=target)
    assert validation.returncode == 0, validation.stderr
    _swap(home, json.loads(validation.stdout), target=target)
    shutil.rmtree(target / "runtime/history-query-cache-v1")
    with hub(target) as client:
        assert client.get("/v1/profile", headers=old).status_code == 401
        _, new = enroll(client, "ios")
        assert account_history(client, new) == expected


def test_copied_backup_recovers_accounts_in_a_fresh_home(
    tmp_path, state, research_root, monkeypatch
):
    _, old, expected = capture_accounts(tmp_path, state, research_root)
    home = tmp_path / "recipient"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    shutil.copytree(tmp_path / "backups", home / "backups")
    state.root.rename(tmp_path / "offline")
    state.root.mkdir(mode=0o700)
    restore_accounts(home, state.root, old, expected)
