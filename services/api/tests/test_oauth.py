from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager

import anyio
import httpx2
import pytest
from fastapi.testclient import TestClient
from trading_max.llm import ProviderError
from trading_max.llm import model as transport
from trading_max.synthesis.providers.model import user_message

from services.api.trading_max_api import oauth
from services.api.trading_max_api.app import create_app
from services.api.trading_max_api.artifacts import ArtifactStore
from services.api.trading_max_api.assistant_settings import ASSISTANT_CONSENT_REVISION
from services.api.trading_max_api.config import Settings
from services.api.trading_max_api.credentials import CredentialStoreError, InMemoryCredentialStore
from services.api.trading_max_api.llm_routing import provider_spec
from services.api.trading_max_api.models import AssistantPreferencesUpdate
from services.api.trading_max_api.oauth import REFERENCE, OAuthCredentialVault, OAuthLoginManager
from services.api.trading_max_api.provider_runtime import make_provider_factory
from services.api.trading_max_api.settings import SettingsRepository


def credential(refresh="synthetic-refresh"):
    return {
        "type": "oauth",
        "access": "synthetic-access",
        "refresh": refresh,
        "expires": 1234,
        "accountId": "synthetic-account",
    }


class LoginProcess:
    """Synthetic pipe producer: no network, account, or native credential writes."""

    def __init__(self, events):
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("".join(json.dumps(event) + "\n" for event in events))
        self.code = None

    def poll(self):
        return self.code

    def terminate(self):
        self.code = -15

    def kill(self):
        self.code = -9

    def wait(self, timeout=None):
        self.code = self.code or 0
        return self.code


def fake_child(monkeypatch, events):
    def popen(args, **kwargs):
        assert len(args) == 2 and args[1].endswith("/index.mjs")
        assert "OPENAI_API_KEY" not in kwargs["env"]
        return LoginProcess(events)

    monkeypatch.setattr("services.api.trading_max_api.oauth.subprocess.Popen", popen)


def await_status(client, session_id, headers):
    for _ in range(100):
        response = client.get(f"/v1/settings/llm/oauth/openai/{session_id}", headers=headers)
        if response.json()["state"] not in {"starting", "pending"}:
            return response
        time.sleep(0.01)
    pytest.fail("login did not finish")


def test_oauth_login_saves_native_secret_and_default_without_exposing_tokens(tmp_path, monkeypatch):
    fake_child(monkeypatch, [{"credential": credential()}])
    credentials = InMemoryCredentialStore()
    settings = Settings(data_root=tmp_path, api_token="fixture-token", llm_provider="openai")
    headers = {"Authorization": "Bearer fixture-token"}
    with TestClient(create_app(settings, credential_store=credentials)) as client:
        path = "/v1/settings/llm/oauth/openai/start"
        assert client.post(path, json={}).status_code == 401
        started = client.post(
            path, json={"model": "gpt-5.6-luna", "useAsDefault": True}, headers=headers
        )
        assert started.status_code == 200
        session = started.json()["sessionId"]
        assert client.get(f"/v1/settings/llm/oauth/openai/{session}").status_code == 401
        completed = await_status(client, session, headers)
        assert completed.json()["state"] == "connected"
        assert completed.headers["cache-control"] == "private, no-store"
        assert completed.json()["userCode"] is None
        preferences = client.app.state.settings_repository
        reference = preferences.selected_credential_reference("openai-codex")
        assert reference == REFERENCE
        assert json.loads(credentials.get(reference)) == credential()
        overview = client.get("/v1/settings/integrations")
        assert "synthetic-access" not in completed.text + overview.text
        assert "synthetic-refresh" not in completed.text + overview.text
        assert "synthetic-account" not in completed.text + overview.text
        assert overview.json()["llmRoutePolicy"]["defaultRoute"] == "openai-codex/gpt-5.6-luna"
        assert (
            client.post(
                "/v1/settings/llm/providers/openai-codex/test",
                headers=headers,
                json={"apiKey": "synthetic-key", "model": "gpt-5.6-luna"},
            ).status_code
            == 422
        )
        assert (
            client.delete("/v1/settings/llm/providers/openai-codex", headers=headers).status_code
            == 204
        )
        assert credentials.get(reference) is None
        assert preferences.selected_credential_reference("openai-codex") is None


def test_failed_login_is_safe_and_never_overwrites_existing_connection(tmp_path, monkeypatch):
    fake_child(monkeypatch, [{"error": "private upstream failure: synthetic-secret"}])
    credentials = InMemoryCredentialStore({REFERENCE: json.dumps(credential())})
    app = create_app(Settings(data_root=tmp_path), credential_store=credentials)
    app.state.settings_repository.save_integration(
        provider="openai-codex",
        profile=None,
        enabled=True,
        model="gpt-5.6-luna",
        base_url=None,
        credential_fingerprint="synthetic-fingerprint",
        test_status="succeeded",
    )
    with TestClient(app) as client:
        before = client.get("/v1/settings/llm/routes").json()
        session = client.post("/v1/settings/llm/oauth/openai/start", json={}).json()["sessionId"]
        response = await_status(client, session, {})
        assert response.json()["errorCode"] == "oauth_login_failed"
        assert "synthetic-secret" not in response.text
        assert json.loads(credentials.get(REFERENCE)) == credential()
        assert client.get("/v1/settings/llm/routes").json() == before


def test_shutdown_during_oauth_write_allows_login_after_restart(tmp_path, monkeypatch):
    old = credential("synthetic-secret-old")
    new = credential("synthetic-secret-new")
    fake_child(monkeypatch, [{"credential": new}])
    credentials = InMemoryCredentialStore({REFERENCE: json.dumps(old)})
    settings = Settings(data_root=tmp_path, dashboard_prewarm_seconds=0)
    app = create_app(settings, credential_store=credentials)
    preferences = app.state.settings_repository
    preferences.save_integration(
        provider="openai-codex",
        profile=None,
        enabled=True,
        model="gpt-5.6-luna",
        base_url=None,
        credential_fingerprint="synthetic-fingerprint",
        test_status="succeeded",
        use_as_default=True,
    )
    database = preferences.database
    writing = threading.Event()

    def record_oauth_write(statement):
        if (
            statement == "BEGIN IMMEDIATE"
            and threading.current_thread().name == "trading-max-oauth"
        ):
            writing.set()

    path = "/v1/settings/llm/oauth/openai/start"
    with closing(sqlite3.connect(database.path)) as writer:
        with TestClient(app) as client:
            database.connection.set_trace_callback(record_oauth_write)
            writer.execute("BEGIN IMMEDIATE")
            before = client.get("/v1/settings/llm/routes").json()
            assert client.post(path, json={"useAsDefault": True}).status_code == 200
            assert writing.wait(timeout=2)
            assert json.loads(credentials.get(REFERENCE)) == old
            staged = next(
                reference
                for reference, value in credentials.values.copy().items()
                if reference != REFERENCE and json.loads(value) == new
            )
            assert preferences.selected_credential_reference("openai-codex") == REFERENCE
            with database.read() as connection:
                assert connection.execute("PRAGMA synchronous").fetchone()[0] == 1
            started = time.monotonic()
        elapsed = time.monotonic() - started
        assert elapsed < 3, f"API shutdown took {elapsed:.2f}s"
        assert json.loads(credentials.get(REFERENCE)) == old

    with TestClient(create_app(settings, credential_store=credentials)) as client:
        assert client.get("/v1/settings/llm/routes").json() == before
        for _ in range(100):
            if credentials.get(staged) is None:
                break
            time.sleep(0.01)
        assert credentials.get(staged) is None
        reference = client.app.state.settings_repository.selected_credential_reference(
            "openai-codex"
        )
        assert reference == REFERENCE
        assert json.loads(credentials.get(reference)) == old
        session = client.post(path, json={"useAsDefault": True}).json()["sessionId"]
        assert await_status(client, session, {}).json()["state"] == "connected"
        for _ in range(100):
            if credentials.get(REFERENCE) is None:
                break
            time.sleep(0.01)
        assert [json.loads(value) for value in credentials.values.values()] == [new]


def test_stalled_native_credential_write_does_not_block_settings_reads(tmp_path, monkeypatch):
    writing = threading.Event()
    written = threading.Event()
    release = threading.Event()
    writers = []

    class SlowStore(InMemoryCredentialStore):
        def put(self, reference, value):
            writers.append(threading.current_thread())
            writing.set()
            release.wait(timeout=8)
            super().put(reference, value)
            written.set()

    fake_child(monkeypatch, [{"credential": credential()}])
    app = create_app(Settings(data_root=tmp_path), credential_store=SlowStore())
    preferences = app.state.settings_repository
    request_stop = app.state.jobs.request_stop

    def short_shutdown_deadline():
        request_stop()
        return time.monotonic() + 0.1

    monkeypatch.setattr(app.state.jobs, "request_stop", short_shutdown_deadline)
    try:
        with TestClient(app) as client:
            path = "/v1/settings/llm/oauth/openai"
            started = client.post(f"{path}/start", json={})
            assert started.status_code == 200
            session = started.json()["sessionId"]
            assert writing.wait(timeout=2)
            client.portal.call(preferences.get_assistant_preferences)
            assert client.get(f"{path}/{session}").json()["state"] == "starting"
            assert not written.is_set()
            stopping = time.monotonic()
        assert not written.is_set()
        assert time.monotonic() - stopping < 2
    finally:
        release.set()
        if writers:
            writers[0].join(timeout=2)
        preferences.close()


def test_orphan_cleanup_retries_when_the_native_store_keeps_the_item(tmp_path, monkeypatch):
    class DeferredDelete(InMemoryCredentialStore):
        allow_delete = False

        def delete(self, reference):
            if self.allow_delete:
                super().delete(reference)

    def interrupt_registration(**kwargs):
        raise InterruptedError("synthetic interruption")

    credentials = DeferredDelete()
    vault = OAuthCredentialVault(tmp_path, credentials)
    with closing(SettingsRepository(tmp_path)) as preferences:
        with monkeypatch.context() as patch:
            patch.setattr(preferences, "save_integration", interrupt_registration)
            with pytest.raises(InterruptedError):
                vault.save(credential(), preferences, "gpt-5.6-luna", True)
        reference = next(iter(credentials.values))
        assert preferences.selected_credential_reference("openai-codex") is None
        vault.clean_orphans(preferences, threading.Event())
        assert credentials.get(reference) is not None
        credentials.allow_delete = True
        vault.clean_orphans(preferences, threading.Event())
        assert credentials.get(reference) is None


def test_failed_cleanup_defers_replacement_without_allocating_more_credentials(
    tmp_path, monkeypatch
):
    writes = []

    class RefusesDelete(InMemoryCredentialStore):
        allow_delete = False

        def put(self, reference, value):
            writes.append(reference)
            super().put(reference, value)

        def delete(self, reference):
            if self.allow_delete:
                super().delete(reference)

    def interrupt_registration(**kwargs):
        raise InterruptedError("synthetic interruption")

    credentials = RefusesDelete()
    vault = OAuthCredentialVault(tmp_path, credentials)
    old = credential("synthetic-secret-old")
    new = credential("synthetic-secret-new")
    with closing(SettingsRepository(tmp_path)) as preferences:
        vault.save(old, preferences, "gpt-5.6-luna", True)
        selected = preferences.selected_credential_reference("openai-codex")
        with monkeypatch.context() as patch:
            patch.setattr(preferences, "save_integration", interrupt_registration)
            with pytest.raises(InterruptedError):
                vault.save(new, preferences, "gpt-5.6-luna", True)
            for _ in range(3):
                with pytest.raises((CredentialStoreError, InterruptedError)):
                    vault.save(new, preferences, "gpt-5.6-luna", True)
        assert len(credentials.values) == 2
        assert len(writes) == 2
        assert preferences.selected_credential_reference("openai-codex") == selected
        assert json.loads(credentials.get(selected)) == old
        with pytest.raises(CredentialStoreError):
            vault.save(new, preferences, "gpt-5.6-luna", True)
        credentials.allow_delete = True
        vault.clean_orphans(preferences, threading.Event())
        credentials.allow_delete = False
        vault.save(new, preferences, "gpt-5.6-luna", True)
        selected = preferences.selected_credential_reference("openai-codex")
        for _ in range(3):
            with pytest.raises(CredentialStoreError):
                vault.save(old, preferences, "gpt-5.6-luna", True)
        assert len(credentials.values) == 2
        assert len(writes) == 3
        assert preferences.selected_credential_reference("openai-codex") == selected
        assert json.loads(credentials.get(selected)) == new


def test_committed_login_cannot_be_cancelled_during_old_credential_cleanup(tmp_path, monkeypatch):
    deleting = threading.Event()
    release = threading.Event()
    new = credential("synthetic-secret-new")

    class PausedCleanup(InMemoryCredentialStore):
        def delete(self, reference):
            if reference == REFERENCE:
                deleting.set()
                release.wait(timeout=8)
            super().delete(reference)

    credentials = PausedCleanup({REFERENCE: json.dumps(credential("synthetic-secret-old"))})
    settings = Settings(data_root=tmp_path)
    fake_child(monkeypatch, [{"credential": new}])
    app = create_app(settings, credential_store=credentials)
    preferences = app.state.settings_repository
    preferences.save_integration(
        provider="openai-codex",
        profile=None,
        enabled=True,
        model="gpt-5.6-luna",
        base_url=None,
        credential_fingerprint="synthetic-fingerprint",
        test_status="succeeded",
    )
    path = "/v1/settings/llm/oauth/openai"
    with TestClient(app) as client:
        try:
            session = client.post(f"{path}/start", json={}).json()["sessionId"]
            assert deleting.wait(timeout=2)
            selected = preferences.selected_credential_reference("openai-codex")
            assert json.loads(credentials.get(selected)) == new
            assert client.delete(f"{path}/{session}").status_code == 204
            assert client.get(f"{path}/{session}").json()["state"] == "connected"
        finally:
            release.set()


def test_rotating_refresh_is_serialized_and_persisted_before_inference(tmp_path, monkeypatch):
    preferences = SettingsRepository(tmp_path)
    credentials = InMemoryCredentialStore()
    OAuthCredentialVault(tmp_path, credentials).save(
        credential(), preferences, "gpt-5.6-luna", True
    )
    reference = preferences.selected_credential_reference("openai-codex")
    calls = []

    async def mock(request):
        if request.url.host == "auth.openai.com":
            assert b"grant_type=refresh_token" in request.content
            assert b"refresh_token=synthetic-refresh" in request.content
            calls.append("refresh")
            await anyio.sleep(0.04)
            return httpx2.Response(
                200,
                json={
                    "access_token": "rotated-access",
                    "refresh_token": "rotated-refresh",
                    "expires_in": 3600,
                },
            )
        assert request.url.host == "chatgpt.com"
        assert request.headers["authorization"] == "Bearer rotated-access"
        assert request.headers["chatgpt-account-id"] == "synthetic-account"
        assert json.loads(credentials.get(reference))["refresh"] == "rotated-refresh"
        calls.append("inference")
        return httpx2.Response(400, json={"error": {"message": "synthetic upstream failure"}})

    monkeypatch.setattr(transport, "_base_transport", lambda: httpx2.MockTransport(mock))
    vaults = [OAuthCredentialVault(tmp_path, credentials) for _ in range(2)]

    def complete(vault):
        with pytest.raises(ProviderError, match="provider_model_rejected"):
            vault.provider(
                "gpt-5.6-luna",
                select_reference=lambda: preferences.selected_credential_reference("openai-codex"),
            ).complete(messages=[user_message("Fixture")])

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(complete, vaults))
    assert calls == ["refresh", "inference", "inference"]
    saved = json.loads(credentials.get(reference))
    assert saved["access"] == "rotated-access"
    assert saved["refresh"] == "rotated-refresh"
    assert saved["expires"] > time.time() * 1000
    assert "synthetic" not in (tmp_path / ".openai-oauth.lock").read_text()
    preferences.close()


def test_failed_or_redirected_refresh_is_never_replayed(tmp_path, monkeypatch):
    credentials = InMemoryCredentialStore({REFERENCE: json.dumps(credential())})
    calls = []

    def mock(request):
        calls.append(request.url)
        assert request.url.host == "auth.openai.com"
        return httpx2.Response(307, headers={"location": "https://fixture.invalid/forward"})

    monkeypatch.setattr(transport, "_base_transport", lambda: httpx2.MockTransport(mock))
    with pytest.raises(ProviderError, match="provider_auth_failed"):
        OAuthCredentialVault(tmp_path, credentials).provider("gpt-5.6-luna").complete(
            messages=[user_message("Fixture")]
        )
    assert len(calls) == 1
    assert json.loads(credentials.get(REFERENCE)) == credential()


def test_keychain_failure_does_not_report_connected_or_change_default(tmp_path, monkeypatch):
    fake_child(monkeypatch, [{"credential": credential()}])

    class Unavailable(InMemoryCredentialStore):
        def put(self, reference, secret):
            raise CredentialStoreError("keychain locked")

    with TestClient(
        create_app(Settings(data_root=tmp_path), credential_store=Unavailable())
    ) as client:
        before = client.get("/v1/settings/llm/routes").json()
        session = client.post("/v1/settings/llm/oauth/openai/start", json={}).json()["sessionId"]
        response = await_status(client, session, {})
        assert response.json()["state"] == "error"
        assert response.json()["errorCode"] == "credential_store_unavailable"
        assert client.get("/v1/settings/llm/routes").json() == before


def test_cancelled_login_cannot_save_late_credentials_and_can_restart(tmp_path, monkeypatch):
    release = threading.Event()

    class Delayed(LoginProcess):
        def __iter__(self):
            release.wait(timeout=2)
            yield json.dumps({"credential": credential()})

        def close(self):
            pass

    def popen(*args, **kwargs):
        process = Delayed([])
        process.stdout = process
        return process

    monkeypatch.setattr("services.api.trading_max_api.oauth.subprocess.Popen", popen)
    credentials = InMemoryCredentialStore()
    preferences = SettingsRepository(tmp_path)
    manager = OAuthLoginManager(OAuthCredentialVault(tmp_path, credentials), preferences)
    first = manager.start("gpt-5.6-luna", True)
    manager.cancel(first.session_id)
    release.set()
    manager.close(deadline=time.monotonic() + 2.5)
    assert manager.status(first.session_id).state == "cancelled"
    assert credentials.get(REFERENCE) is None
    preferences.close()


def test_shutdown_uses_remaining_deadline_for_an_unresponsive_child(tmp_path, monkeypatch, caplog):
    reading = threading.Event()
    exited = threading.Event()
    wait_timeouts = []

    class SlowChild(LoginProcess):
        def __iter__(self):
            reading.set()
            exited.wait(timeout=2)
            return iter(())

        def close(self):
            pass

        def terminate(self):
            pass

        def kill(self):
            killed.set()

        def wait(self, timeout=None):
            wait_timeouts.append(timeout)
            if not exited.wait(timeout):
                raise subprocess.TimeoutExpired("synthetic child", timeout)
            return super().wait(timeout)

    killed = threading.Event()
    child = SlowChild([])
    child.stdout = child
    monkeypatch.setattr(
        "services.api.trading_max_api.oauth.subprocess.Popen", lambda *a, **kw: child
    )
    preferences = SettingsRepository(tmp_path)
    manager = OAuthLoginManager(
        OAuthCredentialVault(tmp_path, InMemoryCredentialStore()), preferences
    )
    session = manager.start("gpt-5.6-luna", True)
    worker = manager._workers[session.session_id]
    try:
        assert reading.wait(timeout=2)
        assert not manager.close(deadline=time.monotonic() + 0.1)
        assert killed.is_set()
        assert wait_timeouts and all(0 <= timeout <= 0.1 for timeout in wait_timeouts)
        assert caplog.messages.count("OAuth login cleanup exceeded the shutdown deadline") == 1
    finally:
        exited.set()
        worker.thread.join(timeout=2)
        preferences.close()


def test_shutdown_kills_a_superseded_login_child(tmp_path, monkeypatch):
    reading = threading.Event()
    released = threading.Event()
    killed = threading.Event()
    readers = []

    class SupersededChild(LoginProcess):
        def __iter__(self):
            readers.append(threading.current_thread())
            reading.set()
            released.wait(timeout=4)
            return iter(())

        def terminate(self):
            pass

        def kill(self):
            super().kill()
            killed.set()
            released.set()

        def wait(self, timeout=None):
            if not released.wait(timeout):
                raise subprocess.TimeoutExpired("synthetic child", timeout)
            return super().wait(timeout)

        def close(self):
            pass

    first = SupersededChild([])
    first.stdout = first
    replacement = LoginProcess([{"credential": credential()}])
    processes = iter((first, replacement))
    monkeypatch.setattr(
        "services.api.trading_max_api.oauth.subprocess.Popen", lambda *a, **kw: next(processes)
    )
    with TestClient(
        create_app(Settings(data_root=tmp_path), credential_store=InMemoryCredentialStore())
    ) as client:
        path = "/v1/settings/llm/oauth/openai/start"
        try:
            assert client.post(path, json={}).status_code == 200
            assert reading.wait(timeout=2)
            session = client.post(path, json={}).json()["sessionId"]
            assert await_status(client, session, {}).json()["state"] == "connected"
        except Exception:
            released.set()
            raise
    try:
        assert killed.is_set()
        assert first.poll() == -9
        assert not readers[0].is_alive()
    finally:
        released.set()


def test_oauth_factory_resolves_latest_credential_at_request_time(tmp_path, monkeypatch):
    class DeferredDelete(InMemoryCredentialStore):
        allow_delete = False

        def delete(self, reference):
            if self.allow_delete:
                super().delete(reference)

    preferences = SettingsRepository(tmp_path)
    credentials = DeferredDelete()
    vault = OAuthCredentialVault(tmp_path, credentials)
    vault.save(credential(), preferences, "gpt-5.6-luna", True)
    factory = make_provider_factory(
        Settings(data_root=tmp_path, llm_provider="openai"), preferences, credentials
    )
    provider = factory("ticker")
    assert provider.name == "openai-codex" and provider.model == "gpt-5.6-luna"
    assert provider.connection.api_key is None
    assert anyio.run(provider.connection.codex_credentials.load).account_id == "synthetic-account"
    replacement = {**credential("synthetic-secret-new"), "accountId": "synthetic-account-new"}
    vault.save(replacement, preferences, "gpt-5.6-luna", True)
    assert json.loads(credentials.get(REFERENCE))["accountId"] == "synthetic-account"
    assert (
        anyio.run(provider.connection.codex_credentials.load).account_id == "synthetic-account-new"
    )
    credentials.allow_delete = True
    vault.delete(preferences)
    with pytest.raises(ProviderError, match="provider_not_configured"):
        provider.complete(messages=[user_message("Fixture")])
    preferences.close()


def test_replacement_commits_durably_before_retiring_old_credential(tmp_path):
    old = credential("synthetic-secret-old")
    new = credential("synthetic-secret-new")
    trace = []
    with closing(SettingsRepository(tmp_path)) as preferences:
        database = preferences.database

        class RecordingStore(InMemoryCredentialStore):
            def delete(self, reference):
                assert reference == REFERENCE
                full = trace.index("PRAGMA synchronous=FULL")
                commit = trace.index("COMMIT")
                restored = trace.index("PRAGMA synchronous=1")
                assert full < commit < restored
                with closing(sqlite3.connect(database.path)) as reader:
                    assert (
                        reader.execute(
                            "SELECT credential_ref FROM integration_settings WHERE integration_id = ?",
                            (REFERENCE,),
                        ).fetchone()[0]
                        != reference
                    )
                super().delete(reference)

        credentials = RecordingStore()
        vault = OAuthCredentialVault(tmp_path, credentials)
        vault.save(old, preferences, "gpt-5.6-luna", True)
        database.connection.set_trace_callback(trace.append)
        vault.save(new, preferences, "gpt-5.6-luna", True, stop=threading.Event())
        assert database.connection.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert credentials.get(REFERENCE) is None


def test_provider_factory_checks_selected_slot_atomically_with_lookup(tmp_path, monkeypatch):
    reading = threading.Event()
    continue_lookup = threading.Event()
    replacement_progress = threading.Event()

    class PausedLookup(InMemoryCredentialStore):
        def get(self, reference):
            if (
                threading.current_thread().name.startswith("provider-build")
                and reference == REFERENCE
            ):
                reading.set()
                assert continue_lookup.wait(timeout=5)
            return super().get(reference)

    try_credential_lock = oauth._try_credential_lock

    def observe_replacement_lock(handle):
        acquired = try_credential_lock(handle)
        if not acquired and threading.current_thread().name.startswith("provider-replacement"):
            replacement_progress.set()
        return acquired

    monkeypatch.setattr(oauth, "_try_credential_lock", observe_replacement_lock)
    credentials = PausedLookup()
    vault = OAuthCredentialVault(tmp_path, credentials)
    settings = Settings(data_root=tmp_path, llm_provider="openai")
    with closing(SettingsRepository(tmp_path)) as preferences:
        vault.save(credential(), preferences, "gpt-5.6-luna", True)
        factory = make_provider_factory(settings, preferences, credentials)
        new = {**credential("synthetic-secret-new"), "accountId": "synthetic-account-new"}

        def replace():
            try:
                vault.save(new, preferences, "gpt-5.6-luna", True)
            finally:
                replacement_progress.set()

        with (
            ThreadPoolExecutor(thread_name_prefix="provider-build") as builders,
            ThreadPoolExecutor(thread_name_prefix="provider-replacement") as replacements,
        ):
            built = builders.submit(factory, "ticker")
            try:
                assert reading.wait(timeout=5)
                replaced = replacements.submit(replace)
                assert replacement_progress.wait(timeout=5)
            finally:
                continue_lookup.set()
            provider = built.result(timeout=5)
            replaced.result(timeout=5)
        assert (
            anyio.run(provider.connection.codex_credentials.load).account_id
            == "synthetic-account-new"
        )


@contextmanager
def hold_oauth_lock_until_loop_exits(path, grace_started):
    held = threading.Event()
    loop_exited = threading.Event()
    grace_expired = threading.Event()

    def hold():
        with oauth._credential_lock(path):
            held.set()
            if not grace_started.wait(timeout=20) or not loop_exited.wait(timeout=3):
                grace_expired.set()

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    try:
        assert held.wait(timeout=5)
        yield grace_expired
    finally:
        loop_exited.set()
        grace_started.set()
        holder.join(timeout=5)


def observe_oauth_lock_contention(monkeypatch):
    waiting = threading.Event()
    try_lock = oauth._try_credential_lock

    def observe(handle):
        acquired = try_lock(handle)
        if not acquired and threading.current_thread().name != "trading-max-oauth-cleanup":
            waiting.set()
        return acquired

    monkeypatch.setattr(oauth, "_try_credential_lock", observe)
    return waiting


def test_cancelled_assistant_status_releases_executor_during_shutdown(tmp_path, monkeypatch):
    credentials = InMemoryCredentialStore()
    app = create_app(Settings(data_root=tmp_path), credential_store=credentials)
    preferences = app.state.settings_repository
    vault = OAuthCredentialVault(tmp_path, credentials)
    vault.save(credential(), preferences, "gpt-5.6-luna", True)
    preferences.save_assistant_preferences(
        AssistantPreferencesUpdate(
            enabled=True,
            route="openai-codex/gpt-5.6-luna",
            accepted_consent_revision=ASSISTANT_CONSENT_REVISION,
            expected_consent_destination=provider_spec("openai-codex").base_url,
        )
    )
    waiting = observe_oauth_lock_contention(monkeypatch)
    lifespan_closed = threading.Event()

    async def run_lifespan():
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
            ) as client,
        ):
            request = asyncio.create_task(client.get("/v1/assistant/status"))
            try:
                assert await asyncio.to_thread(waiting.wait, 5)
            finally:
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
        lifespan_closed.set()

    with hold_oauth_lock_until_loop_exits(vault.lock_path, lifespan_closed) as grace_expired:
        asyncio.run(run_lifespan())
        assert not grace_expired.is_set(), "executor waited past lifespan shutdown"


def test_bootstrap_analysis_releases_credential_wait_on_shutdown(
    tmp_path, monkeypatch, research_root, typed_fixture
):
    credentials = InMemoryCredentialStore()
    vault = OAuthCredentialVault(tmp_path, credentials)
    with closing(SettingsRepository(tmp_path)) as preferences:
        vault.save(credential(), preferences, "gpt-5.6-luna", True)
    typed_fixture(research_root, ArtifactStore(tmp_path))
    waiting = observe_oauth_lock_contention(monkeypatch)
    shutdown_started = threading.Event()
    submission_finished = threading.Event()

    def record_submission(**kwargs):
        try:
            return submit(**kwargs)
        finally:
            submission_finished.set()

    async def run_lifespan():
        async with app.router.lifespan_context(app):
            assert await asyncio.to_thread(waiting.wait, 5)
            assert not submission_finished.is_set()
            shutdown_started.set()

    with (
        ThreadPoolExecutor(max_workers=1) as constructor,
        hold_oauth_lock_until_loop_exits(vault.lock_path, shutdown_started) as grace_expired,
    ):
        app = constructor.submit(
            create_app,
            Settings(data_root=tmp_path, llm_provider="openai", llm_analysis_enabled=True),
            credential_store=credentials,
        ).result(timeout=10)
        waiting.clear()
        submit = app.state.analysis.submit
        monkeypatch.setattr(app.state.analysis, "submit", record_submission)
        asyncio.run(run_lifespan())
        assert not grace_expired.is_set(), "credential lock blocked the lifespan"
        assert submission_finished.is_set()
