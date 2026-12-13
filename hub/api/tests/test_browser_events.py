import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from trading_max_api.app import create_app
from trading_max_api.config import Settings


def test_browser_event_only_allows_bounded_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRADING_MAX_LOG_DIR", str(tmp_path))
    app = create_app(
        Settings(data_root=tmp_path / "state", api_token="synthetic-secret", embedded_worker=False)
    )
    headers = {
        "authorization": "Bearer synthetic-secret",
        "x-request-id": "synthetic-private",
        "x-trading-max-caller": "web",
    }
    event = {"route": "/settings", "code": "script_error", "value": 1120, "version": "1.97.73"}
    path = "/v1/browser-events"
    with TestClient(app) as client:
        assert client.post(path, json=event).status_code == 401
        response = client.post(path, json=event, headers=headers)
        assert response.status_code == 204
        correlation = response.headers["x-request-id"]
        assert re.fullmatch(r"[0-9a-f]{32}", correlation)
        for invalid in (
            {"message": "synthetic-private"},
            {"value": -1},
            {"value": True},
            {"route": "/research/synthetic-private"},
            {"code": "synthetic-private"},
            {"version": "synthetic-private"},
        ):
            assert client.post(path, json={**event, **invalid}, headers=headers).status_code == 400
        assert (
            client.post(
                path, content=b" " * 513, headers={**headers, "content-type": "application/json"}
            ).status_code
            == 413
        )
        refresh = client.post(
            "/v1/jobs/refresh",
            json={"scope": "research", "skipSync": True, "tickers": ["TEST"]},
            headers=headers,
        )
        assert refresh.status_code == 202
        assert refresh.headers["x-request-id"] == refresh.json()["jobId"]
        for _ in range(3):
            client.get("/health")
    lines = (tmp_path / "trading-max-api.jsonl").read_text()
    assert "synthetic-private" not in lines
    records = [json.loads(line) for line in lines.splitlines()]
    [entry] = [r for r in records if r.get("message") == "browser event"]
    assert entry["app_version"] == "1.97.73" and entry["web_route"] == "/settings"
    assert entry["request_id"] == correlation and entry["error_code"] == "script_error"
    assert any(
        r.get("caller") == "web" and r.get("request_id") == refresh.json()["jobId"] for r in records
    )
    assert (
        sum(
            r.get("route") == "/health" and r.get("message") == "request completed" for r in records
        )
        == 1
    )
