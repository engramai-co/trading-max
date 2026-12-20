import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from trading_max_api.app import create_app
from trading_max_api.config import Settings
from trading_max_api.credentials import InMemoryCredentialStore

SESSIONS = "/v1/device-sessions"
PROFILE = "/v1/profile"


def hub(root: Path, enforce: bool = True) -> TestClient:
    settings = Settings(
        data_root=root, api_token="synthetic-secret", require_device_sessions=enforce
    )
    return TestClient(create_app(settings, credential_store=InMemoryCredentialStore()))


def enroll(client, kind="web"):
    result = client.post(SESSIONS, json={"client": kind, "label": "Test device"})
    assert result.status_code == 201
    assert "no-store" in result.headers["cache-control"]
    data = result.json()
    assert datetime.fromisoformat(data["expiresAt"]) - datetime.fromisoformat(
        data["createdAt"]
    ) == timedelta(days=90)
    return data["id"], {"Authorization": f"Bearer {data['token']}"}


def test_enrollment_and_staged_cutover(tmp_path):
    with hub(tmp_path, enforce=False) as client:
        for headers in ({"Origin": "https://example.org"}, {"Sec-Fetch-Site": "cross-site"}):
            assert (
                client.post(
                    SESSIONS, json={"client": "ios", "label": "Phone"}, headers=headers
                ).status_code
                == 403
            )
        _, device = enroll(client)
        assert client.get(PROFILE).status_code == 200
        assert client.patch(PROFILE, json={"locale": "en"}, headers=device).status_code == 401
        assert (
            client.patch(
                PROFILE, json={"locale": "en"}, headers={"Authorization": "Bearer synthetic-secret"}
            ).status_code
            == 200
        )
        assert client.get(SESSIONS).status_code == 401


def test_next_request_checks_committed_session(tmp_path):
    with hub(tmp_path) as client:
        a, first = enroll(client)
        b, second = enroll(client, "ios")
        for headers in (
            {},
            {"Authorization": "Bearer forged"},
            {"Authorization": "Bearer synthetic-secret"},
        ):
            assert client.get(PROFILE, headers=headers).status_code == 401
            assert client.delete(f"{SESSIONS}/{a}", headers=headers).status_code == 401
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code != 401
        assert client.patch(PROFILE, json={"locale": "en"}, headers=first).status_code == 200
        listing = client.get(SESSIONS, headers=second).json()
        assert listing["currentId"] == b
        assert {d["id"] for d in listing["sessions"]} == {a, b}
        assert all(
            set(d) == {"id", "client", "label", "createdAt", "expiresAt"}
            for d in listing["sessions"]
        )
        assert client.delete(f"{SESSIONS}/{a}", headers=second).status_code == 204
        assert client.get(PROFILE, headers=first).status_code == 401
        assert client.patch(PROFILE, json={"locale": "zh"}, headers=first).status_code == 401
        assert client.get(PROFILE, headers=second).json()["locale"] == "en"
        with closing(sqlite3.connect(tmp_path / "trading_max.db")) as db:
            db.execute("BEGIN IMMEDIATE")
            assert client.get(PROFILE, headers=second).status_code == 200
            assert client.delete(f"{SESSIONS}/{b}", headers=second).status_code == 503
            db.execute("UPDATE device_sessions SET expires_at=0")
            db.commit()
        assert client.get(PROFILE, headers=second).status_code == 401
        with closing(sqlite3.connect(tmp_path / "trading_max.db")) as db:
            db.execute("DROP TABLE device_sessions")
        assert client.get(PROFILE, headers=second).status_code == 503


def test_restore_and_interrupted_retry_clear_sessions(tmp_path):
    root = tmp_path / "state"
    backup = tmp_path / "backup"
    backup.mkdir()
    with hub(root) as client:
        a, first = enroll(client)
        _, second = enroll(client, "ios")
        with (
            closing(sqlite3.connect(root / "trading_max.db")) as source,
            closing(sqlite3.connect(backup / "trading_max.db")) as target,
        ):
            source.backup(target)
        assert client.delete(f"{SESSIONS}/{a}", headers=second).status_code == 204
    with hub(root) as client:
        assert client.get(PROFILE, headers=second).status_code == 200
    script = (Path(__file__).parents[3] / "deploy/local/upgrade.sh").read_text()
    for anchor, name in (
        ("_write_fingerprint_lib() {", "tm_fp_lib.py"),
        ('cat >"$swap_script"', "swap.py"),
    ):
        code = script.split(anchor, 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        (tmp_path / name).write_text(code)
    swap = (tmp_path / "swap.py").read_text()
    probe = """name='device_sessions'").fetchone():"""
    (tmp_path / "interrupt.py").write_text(
        swap.replace(probe, probe + "\n            os._exit(77)")
    )
    for program in ("interrupt.py", "swap.py"):
        result = subprocess.run(
            [
                sys.executable,
                tmp_path / program,
                tmp_path,
                root,
                backup,
                "",
                tmp_path / "intent",
                "",
                "test",
                "synthetic-secret",
                "local",
                tmp_path,
                tmp_path / "result",
                "",
                "",
                "",
                "",
            ],
            check=False,
            timeout=15,
        )
        if program == "interrupt.py":
            assert result.returncode == 77
            assert (root / "trading_max.db-wal").is_file()
            assert (root / "trading_max.db-shm").is_file()
            continue
        result.check_returncode()
        with closing(sqlite3.connect(root / "trading_max.db")) as db:
            assert db.execute("SELECT COUNT(*) FROM device_sessions").fetchone() == (0,)
    with hub(root) as client:
        for device in first, second:
            assert client.get(PROFILE, headers=device).status_code == 401
        enroll(client)

    with (
        closing(sqlite3.connect(backup / "trading_max.db")) as source,
        closing(sqlite3.connect(root / "trading_max.db")) as target,
    ):
        source.backup(target)
        assert target.execute("SELECT COUNT(*) FROM device_sessions").fetchone() == (2,)
        target.executescript("BEGIN IMMEDIATE; DELETE FROM device_sessions; COMMIT;")
    with hub(root) as client:
        for device in first, second:
            assert client.get(PROFILE, headers=device).status_code == 401


def test_settings_audit_records_only_the_authenticated_session_id_or_local(tmp_path):
    with hub(tmp_path) as client:
        session, headers = enroll(client)
        assert client.patch(PROFILE, json={"locale": "en"}, headers=headers).status_code == 200
    with hub(tmp_path, enforce=False) as client:
        local = {"Authorization": "Bearer synthetic-secret"}
        assert client.patch(PROFILE, json={"locale": "zh"}, headers=local).status_code == 200
    with closing(sqlite3.connect(tmp_path / "trading_max.db")) as db:
        actors = db.execute("SELECT actor FROM settings_audit ORDER BY rowid").fetchall()
        assert actors == [(session,), ("local",)]


def test_write_bodies_reject_unknown_fields(tmp_path):
    with hub(tmp_path) as client:
        invalid = {"client": "web", "label": "Test device", "admin": True}
        assert client.post(SESSIONS, json=invalid).status_code == 422
        _, headers = enroll(client)
        assert client.patch(PROFILE, json={"loclae": "en"}, headers=headers).status_code == 422
        assert (
            client.put("/v1/settings/assistant", json={"visble": True}, headers=headers).status_code
            == 422
        )
