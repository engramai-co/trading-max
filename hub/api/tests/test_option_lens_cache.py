from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from trading_max.research import option_terms
from trading_max_api import research
from trading_max_api.app import create_app
from trading_max_api.config import Settings
from trading_max_api.credentials import InMemoryCredentialStore

NEAR = {"expiry": "2026-11-20", "expiry_instant": "2026-11-20T21:00:00Z"}
FAR = {"expiry": "2026-11-27", "expiry_instant": "2026-11-27T21:00:00Z"}
UNVERIFIED = {"expiry": "2026-12-18"}


@pytest.mark.parametrize(
    "ticker,captured,expiries,before,after",
    [
        ("SYN", "2026-11-20T20:00:00Z", [NEAR], [NEAR], []),
        ("SYN", "2026-11-19T21:00:00Z", [FAR], [FAR], []),
        ("SYN", "2026-11-20T20:00:00Z", [NEAR, FAR, UNVERIFIED], [NEAR, FAR], [FAR]),
        ("QQQ", "2026-11-20T20:00:00Z", [NEAR, UNVERIFIED], [NEAR, UNVERIFIED], [UNVERIFIED]),
    ],
)
def test_options_cache_tracks_current_expiries(
    tmp_path, monkeypatch, ticker, captured, expiries, before, after
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return instant.astimezone(tz)

    instant = datetime(2026, 11, 20, 20, 59, 58, tzinfo=UTC)
    monkeypatch.setattr(option_terms, "datetime", Clock)
    monkeypatch.setattr(research, "datetime", Clock)
    app = create_app(Settings(data_root=tmp_path), credential_store=InMemoryCredentialStore())
    store = app.state.store
    row = {
        "ticker": ticker,
        "currency": "USD",
        "spot": 100,
        "expiry_count": len(expiries),
        "captured_at": captured,
        "expiries": expiries,
    }
    artifact = store.immutable_artifacts.put_json(
        key="research/options.json", payload={"rows": [row]}
    )
    store.immutable_snapshots.publish(scope="research", source="synthetic", artifacts=[artifact])
    client = TestClient(app)

    def read(status, expected, limit=30):
        response = client.get(f"/v1/research/{ticker}/lens/options", params={"limit": limit})
        assert response.status_code == 200
        assert f'research_cache;desc="{status}"' in response.headers["server-timing"]
        payload = response.json()
        assert payload["options"]["availability"] == {
            "state": "current" if expected else "historical",
            "currentExpiries": [item["expiry"] for item in expected],
            "evaluatedAt": instant.isoformat(),
        }
        return payload["dataRevision"]

    revision = read("miss", before)
    instant = instant.replace(hour=21, minute=0, second=1)
    updated = read("hit", after)
    assert updated != revision
    assert read("miss", after, limit=31) == updated
    instant = instant.replace(second=2)
    assert read("hit", after) == updated
