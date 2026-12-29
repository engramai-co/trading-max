import pytest
from fastapi.testclient import TestClient
from trading_max.application import AccountPerformanceStage, StageContext
from trading_max_api.app import create_app
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.config import Settings

NAV = b"""Date,SyntheticNAVGBP,TWRWealth
2025-12-29,100,1
2025-12-30,103,1.03
2025-12-31,104,1.04
2026-01-01,104,1.04
2026-01-02,101,1.01
2026-01-03,101,1.01
2026-01-05,110,1.1
"""


def test_risk_lens_withholds_stale_voo_until_quotes_recover(tmp_path):
    store = ArtifactStore(tmp_path)
    artifacts = store.immutable_artifacts
    snapshots = store.immutable_snapshots
    broker = artifacts.put_json(
        key="account/broker_snapshot_metrics.json",
        payload={"accounts": {"A": {}, "B": {}}},
        kind="account",
        producer_version="fixture",
    )
    nav = [
        artifacts.put_bytes(
            key=f"account/nav/daily_nav_{code}.csv",
            content=NAV,
            kind="nav_series",
            media_type="text/csv",
            producer_version="fixture",
        )
        for code in ("a", "b")
    ]

    def publish(prices):
        technical = artifacts.put_json(
            key="research/technical.json",
            payload={
                "benchmark_currency": "GBP",
                "benchmark_return_basis": "auto_adjusted_close",
                "benchmark_series": {"VOO": [{"date": d, "close": c} for d, c in prices]},
            },
            kind="technical",
            producer_version="fixture",
        )
        snapshots.publish(scope="all", source="fixture", artifacts=[technical, *nav])
        result = AccountPerformanceStage(artifacts, snapshots).run(
            StageContext(job_id="job", scope="accounts")
        )
        return snapshots.publish(
            scope="accounts",
            source="fixture",
            artifacts=[broker, technical, *nav, *result.artifacts],
        ).manifest.run_id

    stale = publish([("2025-12-22", 95), ("2025-12-23", 100)])
    recovered = publish(
        [(d, 100) for d in ("2025-12-29", "2025-12-30", "2025-12-31", "2026-01-02", "2026-01-05")]
    )
    with TestClient(create_app(Settings(data_root=tmp_path, embedded_worker=True))) as client:

        def lens(run, projection):
            response = client.get(
                "/v1/dashboard/lens/analytics",
                params={
                    "detail": "summary",
                    "run_id": run,
                    "scope": "invest",
                    "projection": projection,
                },
            )
            assert response.status_code == 200
            return response.json()

        assert lens(stale, "returns")["benchmarkSeries"]["VOO"] == []
        risk = lens(stale, "risk")["risk"]["A"]
        assert risk["twr"] == pytest.approx(0.1)
        assert risk.get("benchmarkReturn") is None
        assert risk.get("informationRatio") is None
        restored = lens(recovered, "risk")["risk"]["A"]
        assert restored["twr"] == risk["twr"]
        assert restored["benchmarkReturn"] == 0
        assert restored["informationRatio"] == pytest.approx(risk["sharpe"])
