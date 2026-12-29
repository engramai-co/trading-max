import json
from contextlib import asynccontextmanager

from fastapi.testclient import TestClient
from pydantic_ai.models.test import TestModel as OfflineModel
from trading_max.llm import completion
from trading_max_api import models
from trading_max_api.agent import probe
from trading_max_api.agent.service import BoundModel
from trading_max_api.app import create_app
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.config import Settings
from trading_max_api.credentials import InMemoryCredentialStore
from trading_max_api.routes import settings
from trading_max_api.watchlist import WatchlistStore

from tools.serve_broker_preview import offline_preview

from .test_assistant_runtime import user_turn
from .test_assistant_settings import _enable, _register
from .test_cfd_imports import _valid_csv
from .test_indices import NOW, FakePrices
from .test_oauth import successful_login
from .test_openapi_contract import CONTRACT
from .test_openapi_responses import json_response_validator
from .test_valuation_draft import selecting
from .test_valuation_evidence import MATURE, _publish, _request

UNSEEDED_RESOURCES = {
    "/v1/analysis/artifacts/{artifact_id}",
    "/v1/analysis/latest",
    "/v1/assistant/conversations/{conversation_id}",
    "/v1/dashboard/etfs/{isin}",
    "/v1/research/{ticker}/citation",
    "/v1/settings/llm/oauth/openai/{session_id}",
    "/v1/snapshots/{run_id}/events/cited",
}


class _CompletionModel(OfflineModel):
    @asynccontextmanager
    async def request_stream(self, *args, **kwargs):
        async with super().request_stream(*args, **kwargs) as stream:
            stream.finish_reason = "stop"
            yield stream


def _offline_services(app, monkeypatch):
    async def bind(target):
        model = (
            selecting([])
            if target == "complex"
            else OfflineModel(call_tools=[], custom_output_text="Synthetic reply")
        )
        return BoundModel(model, {})

    successful_login(monkeypatch)
    monkeypatch.setattr(app.state.alert_monitor.quote_provider, "fetch", lambda tickers: {})
    monkeypatch.setattr(settings.Trading212Client, "snapshot", lambda self: {})
    monkeypatch.setattr(settings.AlpacaHistoricalClient, "test", lambda self: None)
    monkeypatch.setattr(app.state.eodhd_prices, "test", lambda key, now: None)
    monkeypatch.setattr(probe, "build_model", lambda *a, **kw: OfflineModel())
    monkeypatch.setattr(
        completion, "build_model", lambda *a, **kw: _CompletionModel(custom_output_text="OK")
    )
    monkeypatch.setattr(app.state.assistant, "bind_model", bind)
    repo = app.state.settings_repository
    _register(repo, "ollama", "local/quick", key=False)
    _enable(repo, "ollama/local/quick")


def _requests(app, run_id):
    pair = {"apiKeyId": "synthetic-secret", "secretKey": "synthetic-secret"}
    model = {"apiKey": "synthetic-secret", "model": "deepseek-v4-flash"}
    scenarios = _request().model_dump(mode="json", by_alias=True)["scenarios"]
    return {
        "AlpacaIntegrationCandidate": pair,
        "Trading212IntegrationCandidate": pair,
        "EodhdIntegrationCandidate": {"apiKey": "synthetic-secret"},
        "DeepSeekIntegrationCandidate": model,
        "LLMIntegrationCandidate": model,
        "AssistantIntegrationCandidate": {**model, "baseUrl": "https://api.deepseek.com"},
        "OAuthLoginRequest": {},
        "AssistantModelRegistration": {
            "model": "local/complex",
            "expectedRevision": app.state.settings_repository.get_assistant_preferences().revision,
        },
        "DeviceRegistration": {"client": "web", "label": "Synthetic"},
        "AssistantChatRequest": user_turn("scan", "u1", "Hello"),
        "ReadingRequest": {"cachedOnly": True},
        "AnalysisRunRequest": {"lenses": ["decision_review"]},
        "RefreshRequest": {"scope": "research", "tickers": ["BE"], "skipSync": True},
        "WorkspaceConfirmation": {"runId": run_id},
        "UserProfilePatch": {"displayName": "Synthetic"},
        "ResearchNoteInput": {"title": "Synthetic"},
        "ResearchModelSaveRequest": {
            "family": "cash-flow",
            "formulaVersion": "statement-equity-v2",
            "scenarios": scenarios,
        },
        "BaselineSelection": {"modelId": None},
        "ValuationPreviewRequest": {"scenarios": scenarios},
        "ValuationMaintenanceRequest": {
            "modelId": "synthetic",
            "horizon": 5,
            "scenarios": scenarios,
        },
        "AssistantPreferencesUpdate": {"enabled": False},
        "AutomationSettingsUpdate": {"liveEnabled": False},
        "CfdAccountPreferenceUpdate": {"accountStatus": "active"},
        "ConnectedAIChange": {"action": "cancel"},
        "AlpacaEnhancementUpdate": {"enabled": False},
        "EodhdIntegrationUpdate": {"enabled": False},
        "LLMRoutePolicyUpdate": {},
        "ValuationAssumptionsUpsertRequest": {"scenarios": {"base": {"revenueCagr": 0.1}}},
        "EvidenceSeen": {"modelId": "synthetic", "keys": ["revenue"]},
        "WatchlistAddRequest": {
            "refresh": False,
            "security": {
                "ticker": "SYN",
                "name": "Synthetic",
                "exchange": "NYSE",
                "bloombergTicker": "SYN US Equity",
                "figi": "synthetic",
            },
        },
        "WatchlistMoveRequest": {"categoryId": "synthetic"},
    }


def _operations(paths):
    operations = {
        (method, path): operation
        for path, methods in paths.items()
        for method, operation in methods.items()
    }
    first = [
        ("post", "/v1/device-sessions"),
        ("post", "/v1/jobs/refresh"),
        ("post", "/v1/analysis/runs"),
        ("get", "/v2/research/{ticker}/valuation-preview"),
        ("post", "/v1/research/{ticker}/valuation-draft"),
    ]
    last = ("delete", "/v1/device-sessions/{session_id}")
    methods = ("get", "head", "post", "put", "patch", "delete")
    rest = sorted(
        operations.keys() - set(first) - {last}, key=lambda item: (methods.index(item[0]), item[1])
    )
    for method, path in [*first, *rest, last]:
        yield method, path, operations[method, path]


def test_openapi(
    tmp_path, research_root, typed_fixture, seed_watchlist, monkeypatch, subtests, capfd
):
    root = tmp_path / "hub"
    store = ArtifactStore(root)
    nav = research_root / "accounts" / "outputs" / "three-account-report" / "yahoo_nav"
    (nav / "daily_nav_c.csv").write_text(
        "Date,SyntheticNAVGBP,ExternalFlowGBP,RealizedPnLGBP,CFDProxyDrawdownGBP\n"
        "2026-07-31,100,100,0,0\n"
        "2026-08-01,70,0,-30,-30\n"
    )
    metrics = nav / "synthetic_nav_metrics.json"
    accounts = json.loads(metrics.read_text())
    accounts["C"] = {"end": "2026-08-01", "ending_nav_gbp": 70}
    metrics.write_text(json.dumps(accounts))
    typed_fixture(research_root, store)
    snapshots = store.immutable_snapshots
    refs = {ref.key: ref for ref in snapshots.latest().manifest.artifacts}
    _publish(store, MATURE)
    refs.update({ref.key: ref for ref in snapshots.latest().manifest.artifacts})
    run_id = snapshots.publish(
        scope="all", source="synthetic", artifacts=refs.values()
    ).manifest.run_id
    watchlist = WatchlistStore(root)
    seed_watchlist(watchlist, "BE")
    state = watchlist.load()
    state.research_themes = [
        models.WatchlistCategory(id="synthetic", label_zh="合成", label_en="Synthetic")
    ]
    watchlist.save(state)
    with offline_preview():
        app = create_app(
            Settings(data_root=root, require_device_sessions=True, diagnostics_enabled=False),
            credential_store=InMemoryCredentialStore(),
        )
        _offline_services(app, monkeypatch)
        indices = app.state.indices
        indices.prices = FakePrices()
        indices.now = lambda: NOW
        monkeypatch.setattr(indices.acwi_weights, "get", lambda _: (None, False))
        monkeypatch.setattr(indices.world_sector_weights, "get", lambda _: (None, False))
        with TestClient(
            app,
            base_url="http://127.0.0.1",
            client=("127.0.0.1", 50000),
            raise_server_exceptions=False,
        ) as client:
            _scan(client, run_id, subtests)
    assert "blocked outbound request" not in capfd.readouterr().err


def _body_name(operation):
    schema = operation["requestBody"]["content"]["application/json"]["schema"]
    return schema["$ref"].split("/")[-1]


def _send(client, admin, method, path, operation, values, bodies):
    query = {}
    fields = values.copy()
    if path.endswith("/assistant/models"):
        fields["provider"] = "ollama"
    if path.endswith("/fund"):
        fields["ticker"] = "QQQ"
        query["detail"] = "profile"
    if path.endswith("/events/cited"):
        query["event_id"] = "ev_synthetic"
    if path == "/v1/analysis/latest":
        query["lens"] = "decision_review"
    if path.startswith("/v1/analysis/runs/"):
        fields["run_id"] = values["analysis_id"]
    if any(part in path for part in ("/valuation-", "/models", "/evidence-notices/")):
        fields["ticker"] = MATURE.ticker
    for param in operation.get("parameters", []):
        if param["required"]:
            name = param["name"]
            target = query if param["in"] == "query" else fields
            schema = param["schema"]
            if "example" in param:
                target[name] = param["example"]
            elif "enum" in schema:
                target[name] = schema["enum"][0]
            else:
                target[name] = fields[name]
    headers = {}
    if path.startswith("/admin/"):
        headers["Authorization"] = f"Bearer {admin.token}"
    if path.endswith("/connected-ai"):
        headers["X-Trading-Max-Caller"] = "web"
    kwargs = {}
    if path.endswith("/imports/trading212/cfd") and method == "post":
        kwargs["content"] = _valid_csv()
        headers.update({"Content-Type": "text/csv", "X-Trading-Max-Filename": "synthetic.csv"})
    elif operation.get("requestBody", {}).get("required"):
        kwargs["json"] = bodies[_body_name(operation)]
    return client.request(method, path.format(**fields), params=query, headers=headers, **kwargs)


def _dashboard_projections(client, contract, run_id, subtests):
    for lens in ("/v1/dashboard/lens/{view}", "/v2/dashboard/lens/{view}"):
        params = contract["paths"][lens]["get"]["parameters"]
        view_schema = next(param["schema"] for param in params if param["name"] == "view")
        for view in view_schema["enum"]:
            with subtests.test(path=lens, view=view):
                response = client.get(lens.format(view=view), params={"detail": "summary"})
                assert response.status_code == 200
                payload = response.json()
                json_response_validator(contract, "get", lens, response).validate(payload)
                if view == "analytics":
                    assert any(row["code"] == "C" for row in payload["accounts"])
                elif view in {"overview", "holdings-positions"}:
                    assert payload["holdings"]
    history = "/v1/dashboard/history"
    for scope in ("invest", "isa", "total", "household", "cfd"):
        with subtests.test(scope=scope):
            response = client.get(history, params={"run_id": run_id, "scope": scope})
            assert response.status_code == 200
            payload = response.json()
            json_response_validator(contract, "get", history, response).validate(payload)
            assert payload["nav"][-1][scope] is not None


def _scan(client, run_id, subtests):
    admin = client.app.state.diagnostics_store.issue_credential(label="synthetic")
    bodies = _requests(client.app, run_id)
    values = {
        "artifact_id": "synthetic",
        "artifact_key": "account/broker_snapshot_metrics.json",
        "conversation_id": "synthetic",
        "isin": "IE000000TEST",
        "index_id": "nikkei-225",
        "role_id": "weekly",
        "profile": "invest",
        "provider": "deepseek",
        "run_id": run_id,
        "q": "BE",
        "ticker": "BE",
        "snapshotId": run_id,
        "evidenceId": "ev_synthetic",
        "day": "2026-08-01",
        "start": "2026-07-31",
        "end": "2026-08-01",
        "on_or_before": "2026-08-01",
    }
    contract = json.loads(CONTRACT.read_text())
    for method, path, operation in _operations(contract["paths"]):
        with subtests.test(method=method, path=path):
            response = _send(client, admin, method, path, operation, values, bodies)
            if path in UNSEEDED_RESOURCES:
                assert response.status_code == 404
            elif path in ("/v1/local-workspace/confirm", "/v1/local-workspace/refresh"):
                assert response.status_code == 409
            else:
                assert response.is_success, response.status_code
                validator = json_response_validator(contract, method, path, response)
                if validator is not None:
                    validator.validate(response.json())
            if method == "get" and path == "/v2/research/{ticker}/valuation-preview":
                view = response.json()
                bodies["DraftInput"] = {
                    "previewId": view["id"],
                    "horizon": 5,
                    "scenarios": {name: item["inputs"] for name, item in view["scenarios"].items()},
                }
            if method != "post":
                continue
            if path == "/v1/device-sessions":
                values["session_id"] = response.json()["id"]
                client.headers["Authorization"] = f"Bearer {response.json()['token']}"
                _dashboard_projections(client, contract, run_id, subtests)
            elif path == "/v1/jobs/refresh":
                values["job_id"] = response.json()["jobId"]
            elif path == "/v1/analysis/runs":
                values["analysis_id"] = response.json()["runId"]
            elif path.endswith("/test"):
                candidate = _body_name(operation)
                assert response.json()["status"] == "succeeded"
                bodies[candidate.replace("Candidate", "Request")] = {
                    **bodies[candidate],
                    "validationToken": response.json()["validationToken"],
                }
            elif path == "/v1/assistant/chat":
                assert "Synthetic reply" in response.text
            elif path.endswith("/valuation-draft"):
                final = json.loads(response.text.splitlines()[-1])
                assert final["phase"] == "complete", final.get("code")
            elif path.endswith("/journal"):
                values["note_id"] = response.json()["notes"][0]["id"]
            elif path.startswith("/v1/research/") and path.endswith("/models"):
                model_id = response.json()["models"][0]["id"]
                bodies["EvidenceSeen"]["modelId"] = model_id
                bodies["ValuationMaintenanceRequest"]["modelId"] = model_id
