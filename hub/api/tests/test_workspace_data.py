import csv
import json
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from trading_max.cli import _bootstrap_defaults, _write_env
from trading_max.credentials import DEFAULT_CREDENTIAL_SERVICE
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.credentials import CredentialStoreError

workspace = runpy.run_path(str(Path(__file__).resolve().parents[3] / "deploy/local/workspace.py"))


def test_export_only_published_account_fields(tmp_path):
    root = tmp_path / "state"
    output = tmp_path / "export"
    store = ArtifactStore(root)
    artifacts = store.immutable_artifacts
    holding = {
        "ticker": "XYZ",
        "name": "Example, Inc.",
        "quantity": "2",
        "api_key": "synthetic-secret",
    }
    fill = {
        "at": "2026-12-01",
        "account": "invest",
        "side": "buy",
        "quantity": 2,
        "api_key": "synthetic-secret",
    }
    store.immutable_snapshots.publish(
        scope="all",
        source="synthetic",
        artifacts=[
            artifacts.put_json(
                key="account/broker_snapshot_metrics.json",
                payload={"accounts": {"A": {"positions": [holding]}}},
            ),
            artifacts.put_json(
                key="account/trade_markers.json",
                payload={"rows": [{"ticker": "XYZ", "fills": [fill]}]},
            ),
            artifacts.put_json(
                key="account/cfd_ledger.json",
                payload={"events": [{"symbol": "XYZ", "provenance": "synthetic-secret"}]},
            ),
            artifacts.put_bytes(
                key="account/nav/daily_nav_a.csv",
                content=b"Date,SyntheticNAVGBP,ExternalFlowGBP\n2026-12-01,120,0\n",
                media_type="text/csv",
            ),
        ],
    )
    workspace["export"](root, output)
    data = json.loads((output / "portfolio.json").read_text())
    assert data["transactions"][0]["quantity"] == 2
    assert data["daily_values"][0]["invest"] == 120
    assert data["holdings"][0]["ticker"] == "XYZ"
    for name in workspace["COLUMNS"]:
        with (output / f"{name}.csv").open() as stream:
            assert len(list(csv.DictReader(stream))) == len(data[name])
    assert all("synthetic-secret" not in path.read_text() for path in output.iterdir())


def test_erase_preview_failure_retry_and_isolation(tmp_path, monkeypatch, capsys):
    root = tmp_path / "state"
    monkeypatch.setattr("trading_max.cli.default_state_root", lambda: root)
    _write_env(
        root / "secrets/trading_max.env",
        _bootstrap_defaults(
            root, token="synthetic-secret", credential_service=DEFAULT_CREDENTIAL_SERVICE
        ),
    )
    (root / "trading_max.db").touch()
    other = ("com.engram.trading-max.credentials.other", "deepseek:default")
    entries = {
        other,
        (DEFAULT_CREDENTIAL_SERVICE, "openai-codex:alternate"),
        ("portfolio-research-trading212-api", "isa"),
        ("com.engram.trading-max.deepseek", "trading-max-api"),
    }
    fake = SimpleNamespace(
        get_password=lambda *slot: "synthetic-secret" if slot in entries else None,
        delete_password=lambda *slot: None,
    )
    monkeypatch.setitem(sys.modules, "keyring", fake)
    monkeypatch.setattr("builtins.input", lambda _: "cancel")
    workspace["erase"](root)
    preview = capsys.readouterr().out
    assert str(root) in preview and "synthetic-secret" not in preview
    assert all(f"{service} / {account}" in preview for service, account in entries - {other})
    assert len(entries) == 4 and root.exists()
    monkeypatch.setattr("builtins.input", lambda _: "DELETE")
    with pytest.raises(CredentialStoreError):
        workspace["erase"](root)
    assert root.exists()
    fake.delete_password = lambda *slot: entries.discard(slot)
    workspace["erase"](root)
    workspace["erase"](root)
    assert entries == {other} and not root.exists()


def test_workspace_namespaces(tmp_path):
    _write_env(
        tmp_path / "secrets/trading_max.env",
        _bootstrap_defaults(
            tmp_path,
            token="synthetic-secret",
            credential_service=DEFAULT_CREDENTIAL_SERVICE + ".custom",
        ),
    )
    (custom,) = workspace["services"](tmp_path)
    assert custom.startswith(DEFAULT_CREDENTIAL_SERVICE + ".")
    desktop_id = "00000000-0000-0000-0000-000000000001"
    (tmp_path / "trading-max-workspace.json").write_text(
        json.dumps({"format": "trading-max-local-workspace", "schema": 1, "id": desktop_id})
    )
    assert workspace["services"](tmp_path) == [
        custom,
        f"com.engram.trading-max.workspace.{desktop_id}",
    ]
