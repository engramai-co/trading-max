"""Lifecycle, isolation and disclosure checks for a locally linked workspace."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from max_connector import device
from max_connector.contract.facts import Fact, FactPack, LocalizedText, MoneyValue, RatioValue
from max_connector.contract.link import Call, Grant, Hello, Result, Welcome
from max_connector.machine import LinkState, LinkStatus, MachineLink
from max_connector.runtime import dispatch
from trading_max_api.app import create_app
from trading_max_api.broker_runtime import broker_secret_fingerprint
from trading_max_api.config import Settings
from trading_max_api.connector import manager
from trading_max_api.connector.evidence import PublishedFacts
from trading_max_api.connector.manager import ConnectedAgent, ConnectionManager
from trading_max_api.connector.workspace import Registration, Workspace
from trading_max_api.credentials import (
    CredentialStoreError,
    InMemoryCredentialStore,
    secret_fingerprint,
)
from trading_max_api.routes.local_workspace import RECEIPT
from websockets.asyncio.server import serve

PATH = "/v1/settings/connected-ai"
HEADERS = {"X-Trading-Max-Caller": "web", "Authorization": "Bearer synthetic-api"}
CODE = device.DeviceCode(
    "synthetic-private",
    "BCDF-GHJK",
    f"{manager.GATEWAY}/device",
    f"{manager.GATEWAY}/device?code=BCDF-GHJK",
    600,
    5,
)
MACHINE = device.MachineCredential(
    "synthetic-secret", "synthetic-machine", device.link_url(manager.GATEWAY)
)
NOW = datetime.now(UTC)


def seed(app, run_id, profiles=("invest", "isa")):
    db = app.state.settings_repository.database
    for profile in profiles:
        app.state.credential_store.put(f"trading212:{profile}", "synthetic-broker")
    fingerprint = broker_secret_fingerprint("synthetic-broker")
    with db.transaction() as conn:
        conn.executemany(
            """INSERT INTO integration_settings
               (integration_id,provider,profile,enabled,credential_ref,credential_fingerprint,updated_at)
               VALUES (?,'trading212',?,1,?,'synthetic','2026-01-01T00:00:00Z')""",
            [(f"trading212:{profile}", profile, f"trading212:{profile}") for profile in profiles],
        )
        conn.execute(
            """INSERT INTO jobs(job_id,scope,trigger,status,created_at,started_at,finished_at,snapshot_run_id)
               VALUES ('job','accounts','on_demand','succeeded',?,?,?,?)""",
            (NOW.isoformat(), NOW.isoformat(), NOW.isoformat(), run_id),
        )
        conn.execute(
            "INSERT INTO job_sync_accounts VALUES ('job',?,?,?)",
            (
                run_id,
                json.dumps(dict.fromkeys(profiles, f"synthetic:1:{fingerprint}")),
                NOW.isoformat(),
            ),
        )
    app.state.jobs.worker_health = lambda: {"healthy": True}


def test_blocked_restore_allows_health_check_and_is_cancelled_on_shutdown(tmp_path, monkeypatch):
    app = create_app(
        Settings(data_root=tmp_path, api_token="synthetic-api", diagnostics_enabled=False),
        credential_store=InMemoryCredentialStore(),
    )
    started = cancelled = False

    async def blocked_restore():
        nonlocal started, cancelled
        started = True
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled = True
            raise

    monkeypatch.setattr(app.state.connected_ai, "start", blocked_restore)
    with local_client(app) as client:
        assert client.get("/health").status_code == 200
        assert started and not cancelled
    assert cancelled


def local_client(app):
    return TestClient(
        app, base_url="http://127.0.0.1:8421", client=("127.0.0.1", 1234), headers=HEADERS
    )


@pytest.fixture
def workspace(tmp_path, monkeypatch, request):
    from tools.assistant_eval_fixture import build_eval_workspace

    from .test_local_workspace import publish_balances

    root = tmp_path / "workspace"
    profiles = getattr(request, "param", ("invest", "isa"))
    app = create_app(
        Settings(data_root=root, api_token="synthetic-api", diagnostics_enabled=False),
        credential_store=InMemoryCredentialStore(),
    )
    balances = publish_balances(app.state.store, profiles, source="on_demand:job")
    seed(app, balances.run_id, profiles)
    monkeypatch.setattr(device, "request_code", AsyncMock(return_value=CODE))
    monkeypatch.setattr(device, "poll_for_credential", AsyncMock(return_value=MACHINE))
    monkeypatch.setattr(device, "unlink", AsyncMock(return_value=True))
    monkeypatch.setattr(
        manager,
        "connected_agents",
        AsyncMock(return_value=[ConnectedAgent(name="Muse", disclosure="ratios")]),
    )
    monkeypatch.setattr(manager, "MachineLink", TestLink)
    with local_client(app) as client:
        response = client.post("/v1/local-workspace/confirm", json={"runId": balances.run_id})
        assert response.status_code == 200 and response.json()["confirmed"], response.text
        build_eval_workspace(root)
        yield client, app


class TestLink:
    __test__ = False

    def __init__(self, url, token, source, app, *, close_timeout, on_status):
        assert url == device.link_url(manager.GATEWAY)
        assert token() == "synthetic-secret"
        assert app.startswith("trading-max/")
        self.on_status = on_status

    async def run(self):
        self.on_status(LinkStatus(LinkState.CONNECTED, account="test"))
        await asyncio.Event().wait()


def action(client, name):
    response = client.post(PATH, json={"action": name})
    assert response.status_code == 200, response.text
    assert "synthetic" not in response.text
    return response.json()


def wait_for(client, state):
    for _ in range(100):
        response = client.get(PATH)
        assert "synthetic" not in response.text
        if response.json()["state"] == state:
            return response.json()
        time.sleep(0.01)
    pytest.fail(f"Did not reach {state}, last status {response.text}")


def managed_artifacts():
    artifacts = {
        "account/selection.json": {"profiles": ["invest", "isa"]},
        "account/nav/status.json": {"A": {"status": "current"}, "B": {"status": "current"}},
    }
    for profile, identity in (("invest", 101), ("isa", 202)):
        common = {"profile": profile, "environment": "live"}
        artifacts[f"raw/trading212/{profile}.json"] = {
            **common,
            "account": {"account_id": str(identity)},
        }
        artifacts[f"raw/trading212/live/{profile}.json"] = {
            **common,
            "account_summary": {"id": identity},
        }
    return artifacts


def managed_app(root):
    from tools.assistant_eval_fixture import build_eval_workspace_with_overrides

    publication = build_eval_workspace_with_overrides(
        root, extra_artifacts_overrides=managed_artifacts()
    )
    app = create_app(
        Settings(
            data_root=root,
            deployment_mode="personal_tailnet",
            api_token="synthetic-api",
            diagnostics_enabled=False,
        ),
        credential_store=InMemoryCredentialStore(),
    )
    seed(app, publication.primary_snapshot_id)
    with app.state.settings_repository.database.transaction() as db:
        db.execute("DELETE FROM job_sync_accounts")
        db.execute(
            "UPDATE integration_settings SET credential_fingerprint=? WHERE provider='trading212'",
            (secret_fingerprint("synthetic-broker"),),
        )
    return app


@pytest.fixture
def managed(tmp_path, monkeypatch):
    app = managed_app(tmp_path / "managed")
    monkeypatch.setattr(device, "request_code", AsyncMock(return_value=CODE))
    monkeypatch.setattr(device, "poll_for_credential", AsyncMock(return_value=MACHINE))
    monkeypatch.setattr(device, "unlink", AsyncMock(return_value=True))
    monkeypatch.setattr(manager, "connected_agents", AsyncMock(return_value=[]))
    monkeypatch.setattr(manager, "MachineLink", TestLink)
    with local_client(app) as client:
        yield client, app


def test_managed_host_requires_explicit_confirmation_of_current_publication(managed):
    from tools.assistant_fixture import publication

    client, app = managed
    assert client.get("/v1/local-workspace").status_code == 404
    assert client.get(PATH, headers={"Host": "preview.invalid"}).status_code == 400
    assert client.get(PATH, headers={"X-Forwarded-For": "192.0.2.1"}).status_code == 403
    assert client.get(PATH, headers={"Authorization": "Bearer invalid"}).status_code == 401
    first = client.get(PATH).json()
    assert first["state"] == "disconnected" and len(first["confirmationId"]) == 64
    assert action(client, "connect")["state"] == "disconnected"
    request = {"action": "connect", "confirmationId": first["confirmationId"]}
    assert client.post(PATH, json={**request, "action": "resume"}).status_code == 422
    assert client.post(PATH, json={**request, "confirmationId": "bad"}).status_code == 422
    publication(app.state.store, extra_artifacts=managed_artifacts())
    updated = client.post(PATH, json=request).json()
    assert (
        updated["state"] == "disconnected" and updated["confirmationId"] != first["confirmationId"]
    )
    device.request_code.assert_not_awaited()
    request["confirmationId"] = updated["confirmationId"]
    assert client.post(PATH, json=request).json()["state"] == "awaiting_approval"
    assert wait_for(client, "connected")["confirmationId"] is None
    assert not (app.state.settings.data_root / RECEIPT).exists()
    assert action(client, "pause")["state"] == "paused"
    assert action(client, "resume")["state"] in {"connecting", "connected"}
    wait_for(client, "connected")
    client.portal.call(app.state.connected_ai.close)
    app.state.connected_ai = ConnectionManager(app)
    client.portal.call(app.state.connected_ai.start)
    wait_for(client, "connected")
    device.request_code.assert_awaited_once()
    source = app.state.connected_ai._source
    call = Call(
        id="c_reading",
        tool="exposure",
        arguments={"by": "company"},
        grant=Grant(agent="test", agent_name="Test", scopes=["portfolio.read"]),
        deadline_ms=3000,
    )
    answer = client.portal.call(dispatch, source, call)
    assert answer.pack.facts and answer.pack.disclosure == "ratios"
    assert "account_id" not in answer.model_dump_json()
    replacement = managed_artifacts()
    replacement["raw/trading212/isa.json"]["account"]["account_id"] = "303"
    replacement["raw/trading212/live/isa.json"]["account_summary"]["id"] = 303
    publication(app.state.store, extra_artifacts=replacement)
    assert client.portal.call(dispatch, source, call).code == "snapshot_unavailable"
    assert client.get(PATH).json()["error"] == "not_ready"
    assert action(client, "disconnect")["state"] == "unavailable"
    assert Workspace(app).registration() is None


@pytest.mark.parametrize(
    "reason",
    [
        "cached",
        "failed",
        "unhealthy",
        "rotated",
        "missing",
        "duplicate",
        "mixed",
        "stale_nav",
        "partial",
        "demo",
        "wrong_profile",
        "other_selection",
    ],
)
def test_managed_host_refuses_uncertain_broker_evidence(managed, reason):
    from tools.assistant_fixture import publication

    client, app = managed
    confirmation = client.get(PATH).json()["confirmationId"]
    assert confirmation
    artifacts = managed_artifacts()
    if reason == "cached":
        with app.state.settings_repository.database.transaction() as db:
            db.execute("UPDATE jobs SET skip_sync=1")
    elif reason == "failed":
        with app.state.settings_repository.database.transaction() as db:
            db.execute("UPDATE jobs SET status='failed'")
    elif reason == "unhealthy":
        app.state.jobs.worker_health = lambda: {"healthy": False}
    elif reason == "rotated":
        app.state.credential_store.put("trading212:isa", "synthetic-changed")
    else:
        raw = artifacts["raw/trading212/isa.json"]
        live = artifacts["raw/trading212/live/isa.json"]
        if reason == "missing":
            raw["account"]["account_id"] = None
        elif reason == "duplicate":
            raw["account"]["account_id"] = "101"
            live["account_summary"]["id"] = 101
        elif reason == "mixed":
            live["account_summary"]["id"] = 303
        elif reason == "stale_nav":
            artifacts["account/nav/status.json"]["B"]["status"] = "retained"
        elif reason == "partial":
            artifacts["account/selection.json"]["sync_errors"] = {"invest": "stale"}
        elif reason == "demo":
            raw["environment"] = "demo"
        elif reason == "wrong_profile":
            live["profile"] = "invest"
        elif reason == "other_selection":
            artifacts["account/selection.json"]["profiles"] = ["invest"]
        publication(app.state.store, extra_artifacts=artifacts)
    request = {"action": "connect", "confirmationId": confirmation}
    assert client.post(PATH, json=request).json()["state"] == "unavailable"
    device.request_code.assert_not_awaited()


def test_link_is_opt_in_and_workspace_bound(workspace):
    client, app = workspace
    assert client.get(PATH).json()["state"] == "disconnected"
    assert not device.request_code.called
    pending = action(client, "connect")
    assert pending["userCode"] == CODE.user_code
    assert pending["verificationUrl"] == CODE.verification_uri_complete
    online = wait_for(client, "connected")
    assert online["agents"] == [{"name": "Muse", "disclosure": "ratios"}]
    assert device.request_code.call_args.kwargs["client_id"] == "trading-max"
    assert device.poll_for_credential.call_args.kwargs["client_id"] == "trading-max"
    item = Workspace(app).registration()
    assert app.state.credential_store.get(item.reference) == MACHINE.access_token
    with Workspace(app).database.read() as db:
        assert MACHINE.access_token not in str(
            tuple(db.execute("SELECT * FROM connected_ai_link").fetchone())
        )
    assert action(client, "pause")["state"] == "paused"
    assert not device.unlink.called
    assert Workspace(app).registration().mode == "paused"
    action(client, "resume")
    wait_for(client, "connected")
    assert device.request_code.await_count == 1
    assert action(client, "disconnect")["state"] == "disconnected"
    assert app.state.credential_store.get(item.reference) is None
    assert Workspace(app).registration() is None
    device.unlink.assert_awaited_once_with(manager.GATEWAY, MACHINE.access_token)


def test_cancellation_and_duplicate_connect(workspace):
    client, _ = workspace

    async def pending(*args, **kwargs):
        await asyncio.Event().wait()

    device.poll_for_credential.side_effect = pending
    assert action(client, "connect") == action(client, "connect")
    assert device.request_code.await_count == 1
    assert action(client, "cancel")["state"] == "disconnected"
    assert client.get(PATH).json()["userCode"] is None
    assert not device.unlink.called


@pytest.mark.parametrize(
    "reason,expected",
    [
        (device.DeviceFlowDenied(), "denied"),
        (device.DeviceFlowExpired(), "expired"),
        (device.DeviceFlowError("synthetic-private"), "gateway_unavailable"),
    ],
)
def test_refused_approval_never_connects(workspace, reason, expected):
    client, app = workspace
    device.poll_for_credential.side_effect = reason
    action(client, "connect")
    assert wait_for(client, "error")["error"] == expected
    assert Workspace(app).registration() is None


def test_keychain_failure_revokes_new_credential(workspace, monkeypatch):
    client, app = workspace
    monkeypatch.setattr(app.state.credential_store, "put", Mock(side_effect=CredentialStoreError()))
    action(client, "connect")
    assert wait_for(client, "error")["error"] == "credential_store_unavailable"
    wait_for(client, "error")
    assert Workspace(app).registration() is None
    device.unlink.assert_awaited_once()


def test_remote_control_and_unconfirmed_workspaces_are_rejected(workspace):
    client, app = workspace
    for headers, expected in (
        ({"Host": "example.org"}, 400),
        ({"Origin": "https://example.org"}, 403),
        ({"X-Trading-Max-Caller": "external"}, 403),
    ):
        assert client.get(PATH, headers=headers).status_code == expected
        assert (
            client.post(PATH, headers=headers, json={"action": "connect"}).status_code == expected
        )
    assert client.get(PATH, headers={"Authorization": "Bearer invalid"}).status_code == 401
    assert (
        client.post(PATH, json={"action": "connect", "gateway": "https://example.org"}).status_code
        == 422
    )
    root = app.state.settings.data_root
    (root / "BROKER_MOCK_ONLY").touch()
    assert action(client, "connect")["state"] == "unavailable"
    (root / "BROKER_MOCK_ONLY").unlink()
    (root / RECEIPT).unlink()
    assert action(client, "connect")["state"] == "unavailable"
    device.request_code.assert_not_awaited()


def test_binding_change_stops_link_and_prevents_silent_relink(workspace):
    client, app = workspace
    action(client, "connect")
    wait_for(client, "connected")
    with Workspace(app).database.transaction() as db:
        db.execute("UPDATE integration_settings SET revision = revision + 1")
    assert wait_for(client, "error")["error"] == "not_ready"
    assert app.state.connected_ai._source is None
    assert action(client, "resume")["state"] == "unavailable"
    assert action(client, "disconnect")["state"] == "disconnected"


@pytest.mark.parametrize("workspace", [("invest",)], indirect=True)
def test_unconfirmed_isa_is_excluded_from_direct_and_combined_answers(workspace):
    client, app = workspace
    action(client, "connect")
    wait_for(client, "connected")
    for scope, error in (("isa", "scope_denied"), ("all", "snapshot_unavailable")):
        request = Call(
            id="c_synthetic",
            tool="exposure",
            arguments={"by": "company", "scope": scope},
            grant=Grant(agent="test", agent_name="Test", scopes=["portfolio.read"]),
            deadline_ms=3000,
        )
        reply = client.portal.call(dispatch, app.state.connected_ai._source, request)
        assert reply.code == error
    with Workspace(app).database.read() as db:
        assert db.execute("SELECT COUNT(*) FROM connected_ai_evidence").fetchone()[0] == 0


@pytest.mark.parametrize("replacement", [None, "synthetic-new"])
def test_restart_requires_original_broker_credentials(workspace, replacement):
    client, app = workspace
    action(client, "connect")
    wait_for(client, "connected")
    client.portal.call(app.state.connected_ai.close)
    if replacement:
        app.state.credential_store.put("trading212:invest", replacement)
    else:
        app.state.credential_store.delete("trading212:invest")
    restart = ConnectionManager(app)
    client.portal.call(restart.start)
    assert restart.status.state == "error" and restart.status.error == "not_ready"
    assert restart._session is None
    device.request_code.assert_awaited_once()


def test_restart_and_network_failure_during_revocation(workspace):
    client, app = workspace
    action(client, "connect")
    wait_for(client, "connected")

    async def restart():
        await app.state.connected_ai.close()
        app.state.connected_ai = ConnectionManager(app)
        await app.state.connected_ai.start()

    client.portal.call(restart)
    wait_for(client, "connected")
    assert device.request_code.await_count == 1
    device.unlink.side_effect = device.DeviceFlowError()
    assert action(client, "disconnect")["error"] == "revocation_pending"
    client.portal.call(restart)
    assert action(client, "resume")["error"] == "revocation_pending"
    assert app.state.connected_ai._source is None
    device.unlink.side_effect = None
    assert action(client, "disconnect")["state"] == "disconnected"


def test_machine_reference_cannot_select_a_broker_credential(workspace):
    client, app = workspace
    action(client, "connect")
    wait_for(client, "connected")
    action(client, "pause")
    with Workspace(app).database.transaction() as db:
        db.execute("UPDATE connected_ai_link SET reference = 'trading212:invest'")
    assert Workspace(app).registration() is None
    action(client, "disconnect")
    device.unlink.assert_not_awaited()
    assert app.state.credential_store.get("trading212:invest") == "synthetic-broker"


def test_websocket_reconnects_without_another_approval_and_stops_on_revoke(workspace, monkeypatch):
    client, app = workspace
    monkeypatch.setattr(manager, "MachineLink", MachineLink)

    async def run():
        connections = []
        replies = []
        service = app.state.connected_ai

        async def gateway(socket):
            hello = Hello.model_validate_json(await socket.recv())
            connections.append(hello.app)
            await socket.send(Welcome(account="test").model_dump_json())
            if len(connections) == 1:
                await socket.close(1012)
                return
            request = Call(
                id="c_synthetic",
                tool="brief",
                grant=Grant(agent="test", agent_name="Test", scopes=["portfolio.read"]),
                deadline_ms=3000,
            )
            await socket.send(request.model_dump_json())
            replies.append(Result.model_validate_json(await socket.recv()))
            await socket.close(4003)

        async with serve(gateway, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.setattr(manager, "GATEWAY", f"http://127.0.0.1:{port}")
            await service.perform("connect")
            async with asyncio.timeout(10):
                await service._poll
                await service._session
            assert service.status.state == "revoked"
        assert connections == [manager.APP, manager.APP]
        assert len(replies) == 1 and replies[0].pack.facts
        assert replies[0].pack.disclosure == "ratios"

    client.portal.call(run)
    device.request_code.assert_awaited_once()
    assert Workspace(app).registration() is None


def test_evidence_replay_is_bounded_by_snapshot_and_connection(workspace, monkeypatch):
    _, app = workspace
    ws = Workspace(app)
    saved = Registration(ws.binding(), "connected-ai:fixture", "enabled")
    ws.save(saved)
    source = PublishedFacts(app, saved)
    manifest = app.state.store.latest_manifest()
    fact = Fact(
        id="ev_test",
        text=LocalizedText(en="Weight 12%"),
        source="Allocation",
        as_of=NOW,
        values=[RatioValue(unit="ratio", name="weight", value=0.12)],
    )
    pack = FactPack(
        tool="brief", snapshot=manifest.run_id, disclosure="ratios", facts=[fact], as_of=NOW
    )
    source.reader = Mock()
    source.reader.read.return_value = pack
    grant = Grant(agent="example", agent_name="Muse", scopes=["portfolio.read"])

    def call(tool, **arguments):
        return asyncio.run(
            dispatch(
                source,
                Call(
                    id="c_synthetic", tool=tool, arguments=arguments, grant=grant, deadline_ms=1500
                ),
            )
        )

    try:
        reply = call("brief")
        assert manifest.run_id not in reply.model_dump_json()
        stored = reply.pack.facts[0]
        assert str(stored.link).endswith(stored.id)
        verified = call("verify", id=stored.id).pack
        assert verified.facts == [stored]
        assert verified.as_of == stored.as_of == NOW
        assert call("verify", id="ev_wxyz").code == "evidence_not_found"
        source.reader.read.return_value = pack.model_copy(
            update={
                "disclosure": "amounts",
                "facts": [
                    fact.model_copy(
                        update={
                            "values": [
                                MoneyValue(name="secret", unit="money", currency="GBP", value=333)
                            ]
                        }
                    )
                ],
            }
        )
        assert call("brief").code == "pack_rejected"
        monkeypatch.setattr(source.store, "load_manifest", Mock(side_effect=FileNotFoundError))
        assert call("verify", id=stored.id).code == "evidence_expired"
        ws.forget(saved.reference)
        assert call("verify", id=stored.id).code == "evidence_not_found"
    finally:
        source.close()
