import json

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, ValidationError
from trading_max_api.app import create_app
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.config import Settings
from trading_max_api.credentials import InMemoryCredentialStore

from .test_openapi_contract import CONTRACT


def json_response_validator(contract, method, path, response):
    responses = contract["paths"][path][method]["responses"]
    content = responses[str(response.status_code)].get("content", {})
    if "application/json" not in content:
        return None
    assert response.headers["content-type"].partition(";")[0] == "application/json"
    schema = content["application/json"]["schema"]
    return Draft202012Validator({**schema, "components": contract["components"]})


def test_dashboard_projection_contracts(tmp_path, research_root, typed_fixture):
    root = tmp_path / "hub"
    typed_fixture(research_root, ArtifactStore(root))
    app = create_app(
        Settings(data_root=root, diagnostics_enabled=False),
        credential_store=InMemoryCredentialStore(),
    )
    contract = json.loads(CONTRACT.read_text())

    def check(path, response, rows, key):
        assert response.status_code == 200
        validator = json_response_validator(contract, "get", path, response)
        payload = response.json()
        validator.validate(payload)
        row = payload[rows][-1]
        del row[key]
        with pytest.raises(ValidationError, match=key):
            validator.validate(payload)
        return row

    with TestClient(app) as client:
        dashboard = "/v1/dashboard"
        full = client.get(dashboard)
        assert full.json()["holdings"][-1]["dilutedCostGbp"] is None
        check(dashboard, full, "holdings", "dilutedCostGbp")
        check(dashboard, full, "nav", "cfd")
        for lens in ("/v1/dashboard/lens/{view}", "/v2/dashboard/lens/{view}"):
            for view in ("overview", "holdings-positions"):
                summary = client.get(lens.format(view=view), params={"detail": "summary"})
                holding = check(lens, summary, "holdings", "ticker")
                assert holding["dilutedCostGbp"] is None and holding["fxImpactGbp"] is None
                check(lens, summary, "holdings", "dilutedCostGbp")
                if lens.startswith("/v1"):
                    check(lens, summary, "holdings", "allocationPct")
            analytics = client.get(lens.format(view="analytics"), params={"scope": "invest"})
            point = check(lens, analytics, "nav", "total")
            assert point["isaTwr"] is None
        history = dashboard + "/history"
        scoped = client.get(history, params={"scope": "invest"})
        point = check(history, scoped, "nav", "flowStatus")
        assert point["invest"] is not None and point["isa"] is None
        check(history, scoped, "nav", "isaTwr")


def test_unaligned_weights_are_optional_only_on_v2(tmp_path, research_root, typed_fixture):
    root = tmp_path / "hub"
    path = research_root / "accounts/outputs/three-account-report/broker_snapshot_metrics.json"
    broker = json.loads(path.read_text())
    broker["accounts"]["A"]["positions_status"] = "unverified"
    path.write_text(json.dumps(broker))
    run = typed_fixture(research_root, ArtifactStore(root)).run_id
    app = create_app(
        Settings(data_root=root, diagnostics_enabled=False),
        credential_store=InMemoryCredentialStore(),
    )
    contract = json.loads(CONTRACT.read_text())
    with TestClient(app) as client:
        lens = "/v2/dashboard/lens/{view}"
        for params in ({"detail": "summary"}, {"detail": "summary", "run_id": run}):
            response = client.get(lens.format(view="holdings-positions"), params=params)
            assert response.status_code == 200
            payload = response.json()
            assert "allocationPct" not in payload["holdings"][0]
            json_response_validator(contract, "get", lens, response).validate(payload)
            legacy = json_response_validator(contract, "get", "/v1/dashboard/lens/{view}", response)
            with pytest.raises(ValidationError, match="allocationPct"):
                legacy.validate(payload)
