import json
from pathlib import Path

from fastapi import Request
from fastapi.testclient import TestClient
from trading_max_api import models
from trading_max_api.app import create_app
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.config import Settings
from trading_max_api.credentials import InMemoryCredentialStore
from trading_max_api.routes import settings
from trading_max_api.watchlist import WatchlistStore

from tools.serve_broker_preview import offline_preview

from .test_cfd_imports import _valid_csv
from .test_indices import NOW, FakePrices
from .test_valuation_evidence import MATURE, _publish, _request

CONTRACT = Path(__file__).resolve().parents[3] / "contracts/openapi.json"
EXTERNAL_POSTS = {
    "/v1/alerts/refresh",
    "/v1/assistant/chat",
    "/v1/research/{ticker}/valuation-draft",
    "/v1/settings/integrations/alpaca/test",
    "/v1/settings/integrations/deepseek/test",
    "/v1/settings/integrations/eodhd/test",
    "/v1/settings/integrations/trading212/{profile}/test",
    "/v1/settings/llm/oauth/openai/start",
    "/v1/settings/llm/providers/{provider}/assistant/models",
    "/v1/settings/llm/providers/{provider}/assistant/test",
    "/v1/settings/llm/providers/{provider}/test",
}
UNSEEDED_RESOURCES = {
    "/v1/analysis/artifacts/{artifact_id}",
    "/v1/analysis/latest",
    "/v1/assistant/conversations/{conversation_id}",
    "/v1/dashboard/etfs/{isin}",
    "/v1/research/{ticker}/citation",
    "/v1/settings/llm/oauth/openai/{session_id}",
    "/v1/snapshots/{run_id}/events/cited",
}


def _integrations(app):
    request = Request({"type": "http", "app": app})
    pair = {"apiKeyId": "synthetic-secret", "secretKey": "synthetic-secret"}
    model = {"apiKey": "synthetic-secret", "model": "deepseek-v4-flash"}
    bodies = {}
    for integration, candidate in (
        ("alpaca:default", models.AlpacaIntegrationCandidate(**pair)),
        ("trading212:invest", models.Trading212IntegrationCandidate(**pair)),
        ("eodhd:default", models.EodhdIntegrationCandidate(api_key="synthetic-secret")),
        ("deepseek:default", models.DeepSeekIntegrationCandidate(**model)),
        ("deepseek:default", models.LLMIntegrationCandidate(**model)),
        (
            "deepseek:default",
            models.AssistantIntegrationCandidate(**model, base_url="https://api.deepseek.com"),
        ),
    ):
        if isinstance(candidate, models.AssistantIntegrationCandidate):
            digest = settings._assistant_candidate_digest(request, candidate)
        else:
            digest = settings._candidate_digest(candidate)
        name = type(candidate).__name__.removesuffix("Candidate") + "Request"
        bodies[name] = {
            **candidate.model_dump(by_alias=True),
            "validationToken": settings._validation_token(
                request, integration_id=integration, digest=digest
            ),
        }
    return bodies


def _requests(app, run_id):
    scenarios = _request().model_dump(mode="json", by_alias=True)["scenarios"]
    return {
        **_integrations(app),
        "DeviceRegistration": {"client": "web", "label": "Synthetic"},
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


def _operations():
    paths = json.loads(CONTRACT.read_text())["paths"]
    operations = {
        (method, path): operation
        for path, methods in paths.items()
        for method, operation in methods.items()
        if method != "post" or path not in EXTERNAL_POSTS
    }
    first = [
        ("post", path) for path in ("/v1/device-sessions", "/v1/jobs/refresh", "/v1/analysis/runs")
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


def _send(client, admin, method, path, operation, values, bodies):
    query = {}
    fields = values.copy()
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
    if body := operation.get("requestBody"):
        ref = body["content"]["application/json"]["schema"]["$ref"]
        kwargs["json"] = bodies[ref.split("/")[-1]]
    if path.endswith("/imports/trading212/cfd") and method == "post":
        kwargs["content"] = _valid_csv()
        headers.update({"Content-Type": "text/csv", "X-Trading-Max-Filename": "synthetic.csv"})
    return client.request(method, path.format(**fields), params=query, headers=headers, **kwargs)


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
    for method, path, operation in _operations():
        with subtests.test(method=method, path=path):
            response = _send(client, admin, method, path, operation, values, bodies)
            if path in UNSEEDED_RESOURCES:
                assert response.status_code == 404
            elif path in ("/v1/local-workspace/confirm", "/v1/local-workspace/refresh"):
                assert response.status_code == 409
            else:
                assert response.is_success, response.status_code
            if method != "post":
                continue
            if path == "/v1/device-sessions":
                values["session_id"] = response.json()["id"]
                client.headers["Authorization"] = f"Bearer {response.json()['token']}"
            elif path == "/v1/jobs/refresh":
                values["job_id"] = response.json()["jobId"]
            elif path == "/v1/analysis/runs":
                values["analysis_id"] = response.json()["runId"]
            elif path.endswith("/journal"):
                values["note_id"] = response.json()["notes"][0]["id"]
            elif path.endswith("/models"):
                model_id = response.json()["models"][0]["id"]
                bodies["EvidenceSeen"]["modelId"] = model_id
                bodies["ValuationMaintenanceRequest"]["modelId"] = model_id
