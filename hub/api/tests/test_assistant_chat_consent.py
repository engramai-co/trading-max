import pytest
from fastapi.testclient import TestClient
from pydantic_ai.models.function import FunctionModel
from trading_max_api.app import create_app
from trading_max_api.assistant_settings import ASSISTANT_CONSENT_REVISION
from trading_max_api.config import Settings
from trading_max_api.credentials import InMemoryCredentialStore, secret_fingerprint
from trading_max_api.llm_routing import ChatRoute, provider_spec
from trading_max_api.models import AssistantPreferencesUpdate
from trading_max_api.provider_runtime import ProviderRuntimeError, resolve_assistant_connection

from .test_assistant_chat_routing import _user_turn
from .test_assistant_settings import _enable, _register

SETTINGS = "/v1/settings/assistant"
A = "ollama/first"
B = "lmstudio/second"
URL = provider_spec("lmstudio").base_url


@pytest.fixture
def chat(tmp_path, monkeypatch):
    calls = []

    def build(connection, **kwargs):
        async def respond(messages, info):
            calls.append(connection.provider)
            yield "Synthetic response."

        return FunctionModel(stream_function=respond, model_name=connection.model)

    monkeypatch.setattr("trading_max_api.app.build_model", build)
    credentials = InMemoryCredentialStore()
    app = create_app(
        Settings(data_root=tmp_path, diagnostics_enabled=False), credential_store=credentials
    )
    repo = app.state.settings_repository
    _register(repo, "ollama", "first", key=False)
    _register(repo, "lmstudio", "second", key=False)
    _enable(repo, A)
    with TestClient(app) as client:
        yield client, repo, calls, credentials


def consent(client, *, accept=True, destination=URL):
    current = client.get(SETTINGS).json()
    return client.put(
        SETTINGS,
        json={
            "expectedRevision": current["revision"],
            "chatConsent": {
                "route": B,
                "expectedDestination": destination,
                "acceptedConsentRevision": ASSISTANT_CONSENT_REVISION if accept else None,
            },
        },
    )


def turn(client, index, route):
    body = _user_turn("switch", routeId=route)
    body["messages"][0]["id"] = f"u{index}"
    return client.post("/v1/assistant/chat", json=body)


def routes(client):
    return {r["routeId"] for r in client.get("/v1/assistant/status").json()["models"]}


def test_local_providers_sharing_an_address_still_need_separate_consent(chat):
    client, repo, calls, _ = chat
    _register(repo, "lmstudio", "second", key=False, base_url=provider_spec("ollama").base_url)
    assert B not in routes(client)
    assert turn(client, 1, B).json()["detail"]["code"] == "assistant_consent_required"
    assert not calls


def test_one_conversation_can_switch_between_individually_consented_providers(chat):
    client, repo, calls, credentials = chat
    assert turn(client, 1, A).status_code == 200
    assert turn(client, 2, B).status_code == 422
    assert consent(client, destination=URL + "/old").status_code == 409
    approved = consent(client)
    assert approved.status_code == 200
    assert approved.json()["chatDestinations"] == {"lmstudio": URL}
    assert routes(client) == {"default", A, B}
    assert turn(client, 2, B).status_code == 200
    assert turn(client, 3, A).status_code == 200
    saved = client.get("/v1/assistant/conversations/switch").json()["messages"]
    assert [m["metadata"]["routeId"] for m in saved if m["role"] == "assistant"] == [A, B, A]
    bound = resolve_assistant_connection(
        client.app.state.settings, repo, credentials, chat_route=ChatRoute(B)
    )
    assert consent(client, accept=False).json()["chatDestinations"] == {}
    with pytest.raises(ProviderRuntimeError):
        bound.before_request()
    assert B not in routes(client)
    assert turn(client, 4, B).status_code == 422
    assert turn(client, 4, A).status_code == 200
    assert calls == ["ollama", "lmstudio", "ollama", "ollama"]


def test_default_connection_cannot_regain_consent_after_deletion(chat):
    client, repo, calls, _ = chat
    repo.remove_integration(provider="ollama", profile=None)
    _register(repo, "ollama", "first", key=False)
    assert not routes(client)
    assert turn(client, 1, A).status_code == 422
    assert not calls


@pytest.mark.parametrize("legacy_reconnect", [False, True])
def test_default_deleted_by_legacy_settings_needs_fresh_consent(chat, legacy_reconnect):
    client, repo, calls, _ = chat
    with repo.database.transaction(immediate=True) as conn:
        conn.execute("DELETE FROM integration_settings WHERE integration_id='ollama:default'")
        conn.execute("UPDATE assistant_preferences SET revision=revision+1")
        repo._audit(
            conn,
            actor="local",
            action="integration.deleted",
            integration_id="ollama:default",
            revision=2,
            metadata={},
        )
        if legacy_reconnect:
            conn.execute(
                """INSERT INTO integration_settings
                (integration_id,provider,enabled,model,base_url,last_test_status,updated_at)
                VALUES ('ollama:default','ollama',1,'first',?,'succeeded',CURRENT_TIMESTAMP)""",
                (provider_spec("ollama").base_url,),
            )
            conn.execute("UPDATE assistant_preferences SET revision=revision+1")
    if not legacy_reconnect:
        _register(repo, "ollama", "first", key=False)
    assert not routes(client)
    assert turn(client, 1, A).status_code == 422
    assert not calls
    _enable(repo, A)
    assert A in routes(client)


@pytest.mark.parametrize("legacy", [False, True])
def test_pending_consent_expires_on_delete_of_an_unapproved_connection(chat, legacy):
    client, repo, _, _ = chat
    revision = repo.get_assistant_preferences().revision
    if legacy:
        with repo.database.transaction(immediate=True) as conn:
            conn.execute("DELETE FROM integration_settings WHERE integration_id='lmstudio:default'")
            repo._audit(
                conn,
                actor="local",
                action="integration.deleted",
                integration_id="lmstudio:default",
                revision=2,
                metadata={},
            )
            conn.execute(
                """INSERT INTO integration_settings
                (integration_id,provider,enabled,model,base_url,last_test_status,updated_at)
                VALUES ('lmstudio:default','lmstudio',1,'second',?,'succeeded',CURRENT_TIMESTAMP)""",
                (URL,),
            )
        app = create_app(client.app.state.settings, credential_store=InMemoryCredentialStore())
        client = TestClient(app)
        assert app.state.settings_repository.get_integration("lmstudio").revision == 1
    else:
        _register(repo, "lmstudio", "second", key=False)
        repo.remove_integration(provider="lmstudio", profile=None)
        _register(repo, "lmstudio", "second", key=False)
    request = {
        "expectedRevision": revision,
        "chatConsent": {
            "route": B,
            "expectedDestination": URL,
            "acceptedConsentRevision": ASSISTANT_CONSENT_REVISION,
        },
    }
    assert client.put(SETTINGS, json=request).status_code == 409
    assert B not in routes(client)
    assert turn(client, 1, B).status_code == 422
    assert consent(client).status_code == 200
    assert turn(client, 2, B).status_code == 200


def test_replacing_unapproved_credentials_expires_the_pending_consent(chat):
    client, repo, calls, credentials = chat
    provider = provider_spec("openai")
    model = provider.default_model
    route = f"openai/{model}"
    destination = provider.base_url
    credentials.put("openai:default", "synthetic-secret")
    _register(repo, "openai", model)
    request = {
        "expectedRevision": repo.get_assistant_preferences().revision,
        "chatConsent": {
            "route": route,
            "expectedDestination": destination,
            "acceptedConsentRevision": ASSISTANT_CONSENT_REVISION,
        },
    }
    credentials.put("openai:default", "synthetic-replacement")
    repo.save_integration(
        provider="openai",
        profile=None,
        enabled=True,
        model=model,
        base_url=destination,
        credential_fingerprint=secret_fingerprint("synthetic-replacement"),
        test_status="succeeded",
    )
    assert client.put(SETTINGS, json=request).status_code == 409
    assert turn(client, 1, route).status_code == 422
    assert not calls
    request["expectedRevision"] = repo.get_assistant_preferences().revision
    assert client.put(SETTINGS, json=request).status_code == 200
    assert turn(client, 2, route).status_code == 200
    assert calls == ["openai"]


def test_only_a_current_disclosure_and_revision_can_authorize_a_new_destination(chat):
    client, repo, _, _ = chat
    request = {
        "expectedRevision": repo.get_assistant_preferences().revision,
        "chatConsent": {
            "route": B,
            "expectedDestination": URL,
            "acceptedConsentRevision": ASSISTANT_CONSENT_REVISION + 1,
        },
    }
    assert client.put(SETTINGS, json=request).status_code == 422
    request["chatConsent"]["acceptedConsentRevision"] = ASSISTANT_CONSENT_REVISION
    assert client.put(SETTINGS, json=request | {"expectedRevision": None}).status_code == 409
    assert client.put(SETTINGS, json=request | {"enabled": True}).status_code == 409
    assert client.put(SETTINGS, json=request).status_code == 200
    repo.save_assistant_preferences(AssistantPreferencesUpdate(visible=False))
    assert B in routes(client)
    assert consent(client, accept=False).status_code == 200
    assert client.put(SETTINGS, json=request).status_code == 409
    assert B not in routes(client)


@pytest.mark.parametrize(
    "change", ["delete", "endpoint", "withdraw", "legacy-withdraw", "legacy-delete"]
)
def test_chat_consent_cannot_revive_after_reconnect_or_rollback(chat, change):
    client, repo, calls, credentials = chat
    assert consent(client).status_code == 200
    bound = resolve_assistant_connection(
        client.app.state.settings, repo, credentials, chat_route=ChatRoute(B)
    )
    if change == "delete":
        repo.remove_integration(provider="lmstudio", profile=None)
    elif change == "endpoint":
        _register(repo, "lmstudio", "second", key=False, base_url=URL + "/other")
    elif change == "withdraw":
        repo.save_assistant_preferences(AssistantPreferencesUpdate(accepted_consent_revision=None))
    else:
        with repo.database.transaction(immediate=True) as conn:
            if change == "legacy-withdraw":
                conn.execute("""UPDATE assistant_preferences SET enabled=0, accepted_consent_revision=NULL,
                    accepted_destination=NULL, accepted_at=NULL, revision=revision+1""")
            else:
                conn.execute("DELETE FROM integration_settings WHERE provider='lmstudio'")
    if "withdraw" in change:
        _enable(repo, A)
    else:
        _register(repo, "lmstudio", "second", key=False)
    with pytest.raises(ProviderRuntimeError):
        bound.before_request()
    assert routes(client) == {"default", A}
    assert turn(client, 1, B).status_code == 422
    assert not calls
