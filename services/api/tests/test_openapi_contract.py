import json
from pathlib import Path

from services.api.trading_max_api.app import create_app

ROOT = Path(__file__).resolve().parents[3]
CONTRACT = ROOT / "contracts" / "openapi.json"


def test_openapi_snapshot_is_current() -> None:
    expected = json.loads(CONTRACT.read_text(encoding="utf-8"))
    assert create_app().openapi() == expected


def test_openapi_snapshot_contains_public_contract_surface() -> None:
    contract = create_app().openapi()
    paths = contract["paths"]
    for path in (
        "/health",
        "/v1/dashboard",
        "/v1/dashboard/lens/{view}",
        "/v1/refresh-state",
        "/v1/jobs/refresh",
        "/v1/job-history/{job_id}",
        "/v1/research",
        "/v1/research/shell",
        "/v1/research/{ticker}/lens/{view}",
        "/v1/watchlist",
        "/v1/analysis/runs",
    ):
        assert path in paths

    dashboard_response = paths["/v1/dashboard"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    assert dashboard_response == {
        "$ref": "#/components/schemas/DashboardResponse",
    }

    schemas = contract["components"]["schemas"]
    for schema_name in (
        "AccountSummary",
        "DashboardResponse",
        "DashboardLensSnapshot",
        "JobRecord",
        "ResearchLensSnapshot",
        "ResearchDirectoryInstrument",
        "ResearchShell",
        "RefreshState",
        "RiskMetrics",
    ):
        assert schema_name in schemas


def test_openapi_describes_both_assistant_tiers() -> None:
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    schemas = contract["components"]["schemas"]
    for schema in ("AssistantPreferencesUpdate", "AssistantSettingsResponse"):
        assert "complexRoute" in schemas[schema]["properties"]
        assert "complexRoute" not in schemas[schema].get("required", [])
    assert "complexModels" in schemas["AssistantProviderDescriptor"]["properties"]
    assert "assistantModels" in schemas["IntegrationSummary"]["properties"]
    assert {"model", "quickModel", "complexModel", "quickReady"} <= schemas["AssistantStatus"][
        "properties"
    ].keys()

    endpoint = contract["paths"]["/v1/settings/llm/providers/{provider}/assistant/models"]["post"]
    assert endpoint["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/AssistantModelRegistration"
    }
    candidate = schemas["AssistantModelRegistration"]
    assert set(candidate["properties"]) == {"model", "expectedRevision"}
    assert candidate["additionalProperties"] is False


def test_openapi_models_worker_heartbeat_and_sqlite_runtime_contract() -> None:
    from services.api.trading_max_api.models import HealthResponse, ReadinessResponse

    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    schemas = contract["components"]["schemas"]
    worker_schema = schemas["WorkerHealth"]
    assert worker_schema["additionalProperties"] is True
    assert {
        "worker_id",
        "status",
        "started_at",
        "last_seen_at",
        "current_job_id",
        "worker_version",
        "pid",
        "host",
        "age_seconds",
        "healthy",
        "live_status",
        "live_healthy",
        "sqlite",
    } <= worker_schema["properties"].keys()
    assert worker_schema["properties"]["sqlite"] == {
        "anyOf": [
            {"$ref": "#/components/schemas/SqliteRuntimeStatus"},
            {"type": "null"},
        ]
    }
    assert schemas["HealthResponse"]["properties"]["worker"] == {
        "anyOf": [
            {"$ref": "#/components/schemas/WorkerHealth"},
            {"type": "null"},
        ]
    }
    assert schemas["ReadinessResponse"]["properties"]["worker"] == {
        "anyOf": [
            {"$ref": "#/components/schemas/WorkerHealth"},
            {"type": "null"},
        ]
    }
    assert set(schemas["SqliteRuntimeStatus"]["properties"]) == {
        "version",
        "sourceId",
        "status",
        "allowed",
        "reason",
    }

    legacy_payload = {
        "status": "ok",
        "service": "trading_max-api",
        "latestRunId": "run-1",
        "bootstrapError": None,
        "activeJobId": None,
        "writeAuthEnabled": False,
        "queue": {"queued": 0},
        "worker": {
            "worker_id": "legacy-worker",
            "status": "idle",
            "started_at": "2026-12-01T00:00:00+00:00",
            "last_seen_at": "2026-12-01T00:01:00+00:00",
            "current_job_id": None,
            "worker_version": "durable-worker-v1",
            "pid": 123,
            "host": "synthetic-host",
            "age_seconds": 1.0,
            "healthy": True,
            "legacy_extra": "kept",
        },
        "artifactAgeSeconds": 5.0,
    }
    legacy_health = HealthResponse.model_validate(legacy_payload)
    assert legacy_health.sqlite is None
    assert legacy_health.worker is not None
    assert legacy_health.worker.sqlite is None
    assert legacy_health.worker.legacy_extra == "kept"

    mixed_readiness = ReadinessResponse.model_validate(
        {
            "status": "ready",
            "service": "trading_max-api",
            "latestRunId": "run-1",
            "bootstrapError": None,
            "queue": {"queued": 0},
            "sqlite": {
                "version": "3.53.1",
                "sourceId": "2026-04-09 00:00:00 synthetic-api",
                "status": "ok",
                "allowed": True,
                "reason": "minimum_version_met",
            },
            "worker": {
                **legacy_payload["worker"],
                "sqlite": {
                    "version": "3.50.4",
                    "sourceId": "2025-07-30 19:33:53 synthetic-worker",
                    "status": "affected",
                    "allowed": False,
                    "reason": "affected_version",
                },
            },
        }
    )
    assert mixed_readiness.sqlite is not None
    assert mixed_readiness.worker is not None
    assert mixed_readiness.worker.sqlite is not None
    assert mixed_readiness.sqlite.version == "3.53.1"
    assert mixed_readiness.worker.sqlite.version == "3.50.4"
    dumped = mixed_readiness.model_dump(mode="json")
    assert dumped["sqlite"]["sourceId"] == "2026-04-09 00:00:00 synthetic-api"
    assert dumped["worker"]["sqlite"]["sourceId"] == "2025-07-30 19:33:53 synthetic-worker"


def test_openapi_schema_names_contain_no_python_module_paths() -> None:
    raw = CONTRACT.read_text(encoding="utf-8")
    assert "services__api" not in raw
    contract = json.loads(raw)
    schemas = contract["components"]["schemas"]
    module_qualified = [
        name for name in schemas if "services__api" in name or "trading_max_api__" in name
    ]
    assert module_qualified == []
    assert "ValuationScenarioResult" in schemas
    assert "ValuationScenarioAssumptions" in schemas
