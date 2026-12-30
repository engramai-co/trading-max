import sqlite3
from contextlib import closing
from functools import partial

import pytest
from fastapi.testclient import TestClient
from trading_max.analytics.etf_details import etf_detail_key
from trading_max.analytics.etf_projection import ETF_SUMMARY_KEY
from trading_max_api.app import create_app
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.config import Settings
from trading_max_api.credentials import InMemoryCredentialStore
from trading_max_api.history_reader import HistoryReader

from tools.assistant_fixture import publication


@pytest.mark.parametrize("retained", [False, True])
def test_interrupted_history_creation_recovers_on_next_read(tmp_path, monkeypatch, retained):
    store = ArtifactStore(tmp_path)
    manifest = publication(
        store,
        extra_files={
            "account/nav/daily_nav_a.csv": "Date,SyntheticNAVGBP,ExternalFlowGBP\n2026-01-28,800,800\n",
            "account/nav/daily_nav_b.csv": "Date,SyntheticNAVGBP,ExternalFlowGBP\n",
        },
        with_cfd=False,
    )
    reader = HistoryReader(store, retained=retained)

    class Interrupted(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith("PRAGMA application_id="):
                raise sqlite3.OperationalError("interrupted")
            return super().execute(sql, *args)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", partial(sqlite3.connect, factory=Interrupted))
        original = reader.read(manifest, "ALL", "invest")
    assert [(p.date, p.invest) for p in original.nav] == [("2026-01-28", 800)]
    assert not reader.path.exists()
    restarted = HistoryReader(store, retained=retained)
    assert restarted.read(manifest, "ALL", "invest") == original
    with closing(sqlite3.connect(reader.path)) as con:
        assert con.execute("SELECT id FROM datasets").fetchall() == [(original.data_revision,)]


def test_history_creation_preserves_unknown_database(tmp_path):
    store = ArtifactStore(tmp_path)
    manifest = publication(store)
    reader = HistoryReader(store)
    reader.path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(reader.path)) as con:
        con.execute("PRAGMA application_id=42")
        con.execute("CREATE TABLE other(value INTEGER)")
    original = reader.path.read_bytes()
    with pytest.raises(ValueError, match="unrecognized history cache"):
        reader.read(manifest, "ALL", "invest")
    assert reader.path.read_bytes() == original


@pytest.mark.parametrize(
    "url",
    [
        "/v1/dashboard/etfs?run_id={run}",
        "/v1/dashboard/etfs/IE0000000001?run_id={run}",
        "/v1/research/SYNF/fund?run_id={run}&detail=profile",
        "/v1/snapshots/{run}",
        "/v1/snapshots/{run}/artifacts/account/etf_summary.json",
        "/v1/snapshots/{run}/insights/daily-returns?scope=invest",
    ],
)
def test_first_pinned_request_after_external_pruning_returns_404(tmp_path, url):
    store = ArtifactStore(tmp_path)
    fund = {
        "isin": "IE0000000001",
        "tickers": ["SYNF"],
        "holdingsState": "no-holdings",
        "tracking": {"state": "missing"},
        "overlap": {"state": "missing"},
    }
    manifest = publication(
        store,
        extra_artifacts={
            ETF_SUMMARY_KEY: {"funds": [fund]},
            etf_detail_key(fund["isin"]): {"reading": fund},
        },
    )
    publication(store)
    app = create_app(
        Settings(data_root=tmp_path, embedded_worker=False),
        credential_store=InMemoryCredentialStore(),
    )
    with TestClient(app) as client:
        path = url.format(run=manifest.run_id)
        assert client.get(path).status_code == 200
        assert manifest.run_id in store.prune_snapshots(keep_recent=1, keep_monthly=0)
        assert client.get(path).status_code == 404
