import json
from pathlib import Path

from trading_max_api.app import create_app
from trading_max_api.performance import GROUPS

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
    assert {"sharpe", "sortino"} <= schemas["ReviewStrategyMetrics"]["properties"].keys()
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


def test_attribution_contract_omits_retired_day_lists() -> None:
    schemas = json.loads(CONTRACT.read_text(encoding="utf-8"))["components"]["schemas"]
    history = schemas["HistorySnapshot"]["properties"]
    split = schemas["FXSplit"]["properties"]
    assert "unavailableDays" not in history
    assert "rangeAttribution" in history
    assert "unavailable_days" not in split
    assert {"items", "accounts"} <= split.keys()
    assert "quality" in schemas["Reading_FXSplit_"]["required"]


def test_automation_and_analysis_only_accept_current_fields() -> None:
    schemas = json.loads(CONTRACT.read_text(encoding="utf-8"))["components"]["schemas"]
    assert not any(
        key.startswith(("nightly", "intraday"))
        for key in schemas["AutomationSettings"]["properties"]
    )
    assert set(schemas["AutomationSettingsUpdate"]["properties"]) == {
        "liveEnabled",
        "performanceEnabled",
        "researchEnabled",
        "evidenceNoticesEnabled",
        "expectedRevision",
    }
    assert set(schemas["AnalysisRunRequest"]["properties"]) == {"lenses", "ticker", "force"}
    for name in ("AutomationSettingsUpdate", "AnalysisRunRequest"):
        assert schemas[name]["additionalProperties"] is False


def test_research_writes_use_canonical_tickers_and_explicit_valuation_inputs() -> None:
    schemas = json.loads(CONTRACT.read_text(encoding="utf-8"))["components"]["schemas"]
    assert "watchlistTicker" not in schemas["ResearchDirectoryInstrument"]["properties"]
    assert set(schemas["ResearchModelSaveRequest"]["required"]) == {
        "family",
        "formulaVersion",
        "scenarios",
    }


def test_openapi_describes_both_assistant_tiers() -> None:
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    schemas = contract["components"]["schemas"]
    for schema in ("AssistantPreferencesUpdate", "AssistantSettingsResponse"):
        assert "complexRoute" in schemas[schema]["properties"]
        assert "complexRoute" not in schemas[schema].get("required", [])
    assert "complexModels" in schemas["AssistantProviderDescriptor"]["properties"]
    assert "assistantModels" in schemas["IntegrationSummary"]["properties"]
    assert set(schemas["AssistantStatus"]["properties"]) == {
        "ready",
        "quickReady",
        "code",
        "provider",
        "quickModel",
        "complexModel",
        "models",
    }

    endpoint = contract["paths"]["/v1/settings/llm/providers/{provider}/assistant/models"]["post"]
    assert endpoint["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/AssistantModelRegistration"
    }
    candidate = schemas["AssistantModelRegistration"]
    assert set(candidate["properties"]) == {"model", "expectedRevision"}
    assert candidate["additionalProperties"] is False


def test_openapi_models_worker_heartbeat_and_sqlite_runtime_contract() -> None:
    from trading_max_api.models import HealthResponse, ReadinessResponse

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


def test_openapi_models_read_only_admin_diagnostics_contract() -> None:
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    paths = contract["paths"]
    security_schemes = contract.get("components", {}).get("securitySchemes", {})
    assert security_schemes.get("AdminBearerAuth") == {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "tmadm_<id>.<secret>",
        "description": "Hub-local read-only admin bearer credential for OVH monitoring.",
    }
    for path in ("/admin/v1/state", "/admin/v1/issues"):
        assert path in paths
        assert list(paths[path]) == ["get"]
        operation = paths[path]["get"]
        assert operation.get("security") == [{"AdminBearerAuth": []}]
        params = operation.get("parameters", [])
        assert all(
            not (param.get("in") == "header" and param.get("name", "").lower() == "authorization")
            for param in params
        )
        assert "503" in operation["responses"]

    schemas = contract["components"]["schemas"]
    issue = schemas["DiagnosticIssue"]
    assert issue["additionalProperties"] is False
    assert set(issue["properties"]) == {
        "eventId",
        "issueCode",
        "subject",
        "impact",
        "status",
        "firstSeenAt",
        "lastConfirmedAt",
        "resolvedAt",
        "mergedIntoEventId",
        "stalePriceCount",
    }
    assert set(issue["properties"]["issueCode"]["enum"]) == {
        "data_source_stale",
        "data_source_partial",
        "worker_stalled",
        "account_refresh_failed",
        "disk_space_low",
        "backup_overdue",
        "assistant_turn_failed",
        "model_spend_limit",
        "assistant_tool_partial_failure",
        "assistant_turn_recovered",
        "service_restart_loop",
        "diagnostics_rule_failed",
        "diagnostics_store_unavailable",
        "diagnostics_round_timeout",
        "diagnostics_monitoring_gap",
    }
    assert issue["properties"]["impact"]["enum"] == ["outage", "degraded", "minor"]
    assert issue["properties"]["status"]["enum"] == ["active", "resolved", "merged"]
    assert issue["properties"]["mergedIntoEventId"]["anyOf"] == [
        {"pattern": "^evt_[0-9a-f]{24}$", "type": "string"},
        {"type": "null"},
    ]

    state_schema = schemas["AdminStateResponse"]
    assert state_schema["additionalProperties"] is False
    assert {
        "schemaVersion",
        "evaluatedAt",
        "evaluationStatus",
        "backupConfigured",
        "recoveryPointAgeSeconds",
        "retentionDays",
        "cursor",
        "activeIssues",
        "runtimeSafety",
        "dataVolume",
        "installationSize",
        "performance",
    } == set(state_schema["properties"])
    assert state_schema["required"] == ["cursor"]
    performance = schemas["Performance"]
    assert performance["additionalProperties"] is False
    keys = {"instance", "hour", "api", "jobs", "models"}
    assert set(performance["properties"]) == keys | {"unsettled"}
    assert set(performance["required"]) == keys
    groups = "stream holdings overview analysis review research sectors settings jobs other"
    assert {*GROUPS, "other"} == set(groups.split())
    for field, model, keys in (
        ("dataVolume", "DataVolume", {"availableBytes", "capacityBytes"}),
        (
            "installationSize",
            "InstallationSize",
            {
                "measuredAt",
                "dataBytes",
                "researchBytes",
                "deploymentBytes",
                "backupBytes",
                "logBytes",
            },
        ),
    ):
        assert state_schema["properties"][field]["anyOf"] == [
            {"$ref": f"#/components/schemas/{model}"},
            {"type": "null"},
        ]
        schema = schemas[model]
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"]) == keys
        for key in keys - {"measuredAt"}:
            assert schema["properties"][key]["type"] == "integer"
    assert schemas["InstallationSize"]["properties"]["measuredAt"]["format"] == "date-time"
    safety_schema = schemas["RuntimeSafetyChecks"]
    assert safety_schema["additionalProperties"] is False
    assert set(safety_schema["properties"]) == {"hostGuard", "apiSqlite", "workerSqlite"}
    for field_name in ("hostGuard", "apiSqlite", "workerSqlite"):
        assert safety_schema["properties"][field_name]["enum"] == ["ok", "degraded", "unknown"]

    issues_schema = schemas["AdminIssuesResponse"]
    assert issues_schema["additionalProperties"] is False
    assert {
        "schemaVersion",
        "evaluatedAt",
        "nextCursor",
        "hasMore",
        "issues",
        "settingsChanges",
    } == set(issues_schema["properties"])
    change = schemas["SettingsChange"]
    assert change["additionalProperties"] is False
    assert set(change["properties"]) == set(change["required"]) == {"code", "at"}
    assert set(change["properties"]["code"]["enum"]) == {
        "broker_connected",
        "broker_replaced",
        "broker_disconnected",
        "model_connected",
        "model_replaced",
        "model_disconnected",
        "model_route_changed",
        "chatgpt_login_started",
        "chatgpt_login_succeeded",
        "chatgpt_logged_out",
        "device_enrolled",
        "device_revoked",
    }

    error_detail = schemas["AdminErrorDetail"]
    assert error_detail["additionalProperties"] is False
    assert set(error_detail["properties"]["code"]["enum"]) == {
        "admin_auth_required",
        "admin_credential_invalid",
        "admin_credential_revoked",
        "admin_browser_access_forbidden",
        "admin_method_not_allowed",
        "invalid_cursor",
        "cursor_expired",
        "diagnostics_unavailable",
    }


def test_openapi_registers_maxai_sse_frames() -> None:
    from jsonschema import Draft202012Validator
    from trading_max_api.agent.roles import ReadingEvidence
    from trading_max_api.agent.service import MaxAIBlockData, serialize_maxai_block

    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    chat_200 = contract["paths"]["/v1/assistant/chat"]["post"]["responses"]["200"]
    stream_schema = chat_200["content"]["text/event-stream"]["schema"]
    assert "type" not in stream_schema
    assert {"$ref": "#/components/schemas/MaxAIBlockEvent"} in stream_schema["anyOf"]
    assert {"$ref": "#/components/schemas/TurnOutcomeEvent"} in stream_schema["anyOf"]
    schemas = contract["components"]["schemas"]
    outcome_event = schemas["TurnOutcomeEvent"]
    assert outcome_event["properties"]["type"]["const"] == "data-turn-outcome"
    outcome_data = schemas["TurnOutcomeData"]
    assert set(outcome_data["required"]) == {"attempt_id", "outcome"}
    assert outcome_data["properties"]["outcome"] == {"$ref": "#/components/schemas/TurnOutcome"}
    assert set(schemas["TurnOutcome"]["enum"]) == {
        "answered",
        "partial",
        "unable",
        "interrupted",
        "failed",
    }
    event = schemas["MaxAIBlockEvent"]
    assert event["properties"]["type"]["const"] == "data-maxai-block"
    assert set(event["required"]) == {"type", "data"}
    data = schemas["MaxAIBlockData"]
    assert set(data["properties"]) == {"attempt_id", "block_id", "seq", "text", "citations"}
    assert set(data["required"]) == {"attempt_id", "block_id", "seq", "text", "citations"}
    assert data["additionalProperties"] is False

    real_block = serialize_maxai_block(
        MaxAIBlockData(
            attempt_id="att_synth",
            block_id="blk_synth",
            seq=1,
            text="Your Invest total is £1,005.66.",
            citations=[
                ReadingEvidence(
                    source="account",
                    tool="portfolio_overview",
                    evidence_id="ev_synth",
                    arguments={
                        "snapshotId": "snap_synth",
                        "scope": "invest",
                        "field": "/data/total_value_gbp",
                    },
                )
            ],
        )
    )
    stream_validator = Draft202012Validator({**stream_schema, "components": contract["components"]})
    stream_validator.validate(real_block)
    stream_validator.validate(
        {"type": "data-turn-outcome", "data": {"attempt_id": "att_synth", "outcome": "partial"}}
    )
    stream_validator.validate({"type": "finish", "finishReason": "stop"})
    assert not stream_validator.is_valid("data: {}\n\n")

    block_validator = Draft202012Validator(
        {"$ref": "#/components/schemas/MaxAIBlockEvent", "components": contract["components"]}
    )
    block_validator.validate(real_block)
    assert not block_validator.is_valid(
        {
            "type": "data-maxai-block",
            "data": {
                "attempt_id": "att_synth",
                "block_id": "blk_synth",
                "seq": 0,
                "text": "Invalid seq.",
                "citations": [],
            },
        }
    )


def test_json_write_models_reject_unknown_fields():
    contract = create_app().openapi()
    schemas = contract["components"]["schemas"]
    for path, methods in contract["paths"].items():
        for method, action in methods.items():
            if method not in {"post", "put", "patch"}:
                continue
            content = action.get("requestBody", {}).get("content", {})
            schema = content.get("application/json", {}).get("schema", {})
            if "$ref" in schema and path != "/v1/assistant/chat":
                name = schema["$ref"].split("/")[-1]
                assert schemas[name].get("additionalProperties") is False, name
    for name in ("UserProfile", "DeviceSession", "IssuedSession"):
        assert "additionalProperties" not in schemas[name]


def test_post_bodies_describe_actions_chat_and_raw_csv():
    contract = create_app().openapi()
    bodies = {
        path: methods["post"]["requestBody"]
        for path, methods in contract["paths"].items()
        if "post" in methods
    }
    schemas = contract["components"]["schemas"]
    for path in (
        "/v1/alerts/refresh",
        "/v1/jobs/{job_id}/cancel",
        "/v1/local-workspace/refresh",
        "/v1/watchlist/{ticker}/refresh",
        "/v1/watchlist/{ticker}/remove",
    ):
        body = bodies[path]
        assert not body.get("required")
        assert body["content"]["application/json"]["schema"]["properties"] == {}
    chat = bodies["/v1/assistant/chat"]
    assert chat["required"]
    assert (
        chat["content"]["application/json"]["schema"]["$ref"]
        == "#/components/schemas/AssistantChatRequest"
    )
    assert set(schemas["AssistantChatRequest"]["properties"]) == {
        "id",
        "messages",
        "trigger",
        "messageId",
        "requestId",
        "context",
        "routeId",
        "reasoning",
    }
    assert set(schemas["AssistantChatRequest"]["required"]) == {"id", "trigger", "messages"}
    assert set(schemas["AssistantChatMessage"]["properties"]) == {"id", "role", "parts", "metadata"}
    csv = bodies["/v1/imports/trading212/cfd"]
    assert csv["required"]
    assert set(csv["content"]) == {"text/csv", "application/csv", "application/vnd.ms-excel"}
    for media in csv["content"].values():
        assert media["schema"]["format"] == "binary"


def test_conversation_page_contract_preserves_the_list_response():
    operation = create_app().openapi()["paths"]["/v1/assistant/conversations"]["get"]
    parameters = {item["name"]: item for item in operation["parameters"]}
    assert set(parameters) == {"limit", "cursor"}
    assert parameters["limit"]["schema"]["default"] == 100
    response = operation["responses"]["200"]
    assert "X-Next-Cursor" in response["headers"]
    assert response["content"]["application/json"]["schema"]["type"] == "array"
