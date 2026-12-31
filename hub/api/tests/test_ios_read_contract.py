import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from trading_max_api.app import create_app
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.config import Settings
from trading_max_api.credentials import InMemoryCredentialStore

SESSIONS = "/v1/device-sessions"
LATEST = "/v1/snapshots/latest"
VIEWS = ("overview", "holdings-positions")


def enroll(client, kind):
    response = client.post(SESSIONS, json={"client": kind, "label": "Synthetic device"})
    assert response.status_code == 201
    session = response.json()
    return session["id"], {
        "Authorization": f"Bearer {session['token']}",
        "X-Trading-Max-Session": kind,
    }


@pytest.fixture(params=[False, True], ids=["staged", "strict"])
def devices(tmp_path, research_root, typed_fixture, request):
    store = ArtifactStore(tmp_path / "state")
    typed_fixture(research_root, store)
    settings = Settings(
        data_root=store.data_root,
        api_token="synthetic-secret",
        require_device_sessions=request.param,
    )
    with TestClient(create_app(settings, credential_store=InMemoryCredentialStore())) as client:
        phone_id, phone = enroll(client, "ios")
        _, web = enroll(client, "web")
        yield client, store, phone_id, phone, web


def test_ios_revocation_stops_reads_before_cache_validation(devices):
    client, _, phone_id, phone, web = devices
    run = client.get(LATEST, headers=phone).json()["runId"]
    assert client.get(SESSIONS, headers=phone).json()["currentId"] == phone_id
    assert client.delete(f"{SESSIONS}/{phone_id}", headers=web).status_code == 204
    for path in (
        SESSIONS,
        LATEST,
        *(f"/v2/dashboard/lens/{v}?detail=summary&run_id={run}" for v in VIEWS),
    ):
        assert client.get(path, headers={"X-Trading-Max-Session": "ios"}).status_code == 401
        denied = client.get(path, headers={**phone, "If-None-Match": "*"})
        assert denied.status_code == 401 and "etag" not in denied.headers
        assert client.get(path, headers=web).status_code == 200


def test_ios_pins_both_views_across_publications(devices):
    client, store, _, phone, _ = devices
    run = client.get(LATEST, headers=phone).json()["runId"]
    pin = {"run_id": run, "detail": "summary"}
    snapshots = store.immutable_snapshots
    snapshots.publish(scope="all", source="test", artifacts=snapshots.latest().manifest.artifacts)
    latest = client.get(LATEST, headers=phone).json()["runId"]
    assert latest != run
    tags = set()
    for view in VIEWS:
        path = f"/v2/dashboard/lens/{view}"
        result = client.get(path, params=pin, headers=phone)
        assert result.status_code == 200
        data = result.json()
        assert (data["runId"], data["view"]) == (run, view)
        if view == "overview":
            assert data["citedAccount"]["totalValueGbp"] == 2000
        else:
            assert {row["account"] for row in data["holdings"]} == {"A", "B"}
        legacy = client.get(f"/v1/dashboard/lens/{view}", params=pin, headers=phone)
        assert legacy.json() == data and "etag" not in legacy.headers
        tag = result.headers["etag"]
        assert tag not in tags
        tags.add(tag)
        conditional = {**phone, "If-None-Match": tag}
        cached = client.get(path, params=pin, headers=conditional)
        assert cached.status_code == 304 and not cached.content
        assert cached.headers["etag"] == tag
        assert cached.headers["cache-control"] == "private, no-cache"
        assert cached.headers["vary"] == "Authorization"
        validators = {**phone, "If-None-Match": f'"old", W/{tag}'}
        assert client.get(path, params=pin, headers=validators).status_code == 304
        current = client.get(path, params={**pin, "run_id": latest}, headers=conditional)
        assert current.status_code == 200 and current.headers["etag"] != tag
        missing = client.get(path, params={**pin, "run_id": "absent"}, headers=conditional)
        assert missing.status_code == 404


def test_ios_types_match_checked_openapi():
    from tools.generate_ios_types import OUTPUT, render

    assert OUTPUT.read_text() == render()


@pytest.mark.skipif(sys.platform != "darwin", reason="Requires the Apple Swift toolchain")
def test_swift_reader_accepts_hub_responses(devices, tmp_path):
    client, _, _, phone, _ = devices
    manifest = client.get(LATEST, headers=phone)
    run = manifest.json()["runId"]
    active = client.get(SESSIONS, headers=phone)
    current = next(s for s in active.json()["sessions"] if s["id"] == active.json()["currentId"])
    replies = {
        LATEST: manifest.text,
        "runId": run,
        "registration": json.dumps({**current, "token": "synthetic-secret"}),
        SESSIONS: active.text,
    }
    for view in VIEWS:
        path = f"/v2/dashboard/lens/{view}"
        result = client.get(path, params={"detail": "summary", "run_id": run}, headers=phone)
        assert result.status_code == 200
        replies[path] = result.text
        replies[path + ".tag"] = result.headers["etag"]
    ios = Path(__file__).resolve().parents[3] / "apps/ios"
    executable = tmp_path / "read-contract"
    subprocess.run(
        [
            "/usr/bin/xcrun",
            "swiftc",
            "-swift-version",
            "6",
            "App/Device.swift",
            "App/Workspace.swift",
            "tests/WorkspaceContract.swift",
            "HubModels.swift",
            "HubReader.swift",
            "tests/ReadContract.swift",
            "-o",
            executable,
        ],
        cwd=ios,
        check=True,
    )
    subprocess.run([executable], input=json.dumps(replies), text=True, check=True, timeout=15)
