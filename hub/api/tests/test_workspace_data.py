import csv
import json
import runpy
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from trading_max.cli import _bootstrap_defaults, _write_env
from trading_max.credentials import DEFAULT_CREDENTIAL_SERVICE
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.credentials import CredentialStoreError, KeyringCredentialStore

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


@pytest.fixture
def state(tmp_path, monkeypatch):
    root = tmp_path / "state"
    monkeypatch.setattr("trading_max.cli.default_state_root", lambda: root)
    _write_env(
        root / "secrets/trading_max.env",
        _bootstrap_defaults(
            root, token="synthetic-secret", credential_service=DEFAULT_CREDENTIAL_SERVICE
        ),
    )
    (root / "trading_max.db").touch()
    monkeypatch.setattr("builtins.input", lambda _: "DELETE")
    monkeypatch.setitem(
        sys.modules,
        "keyring",
        SimpleNamespace(get_password=lambda *slot: None, delete_password=lambda *slot: None),
    )
    monkeypatch.setattr(
        KeyringCredentialStore,
        "_security",
        lambda self, *args: subprocess.CompletedProcess(args, 44, "", "item not found"),
    )
    return root


@pytest.mark.parametrize(
    "marker",
    [
        ".git",
        "other/.git",
        "other/secrets/trading_max.env",
        "other/trading-max-workspace.json",
        "other/DESKTOP_PREVIEW_ONLY",
    ],
)
def test_erase_refuses_checkout_or_nested_workspace(state, marker, monkeypatch):
    path = state / marker
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    monkeypatch.setattr(
        KeyringCredentialStore, "delete", lambda *args: pytest.fail("credential deletion started")
    )
    with pytest.raises(ValueError):
        workspace["erase"](state)
    assert path.exists()


def test_native_legacy_slot_survives_empty_keyring(state, monkeypatch):
    def security(self, *args):
        exists = self.service == "portfolio-research-trading212-api" and "invest" in args
        return subprocess.CompletedProcess(
            args, 0 if exists else 44, "", "" if exists else "item not found"
        )

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(KeyringCredentialStore, "_security", security)
    with pytest.raises(CredentialStoreError):
        workspace["erase"](state)
    assert (state / "trading_max.db").exists()


def test_erase_retries_interrupted_tree_removal(state, monkeypatch):
    marker = state / "secrets/trading_max.env"
    (state / "artifacts").mkdir()

    def interrupt(path):
        if path == state:
            marker.unlink()
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            workspace["erase"](state)
    assert marker.exists()
    workspace["erase"](state)
    assert not state.exists()


def test_erase_preview_failure_retry_and_isolation(state, monkeypatch, capsys):
    root = state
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


@pytest.mark.parametrize("reference", ["connected-ai:" + "a" * 64, None, "unrelated"])
def test_erase_only_removes_registered_machine_token(state, monkeypatch, reference):
    machine = (DEFAULT_CREDENTIAL_SERVICE, "connected-ai:" + "a" * 64)
    other = (DEFAULT_CREDENTIAL_SERVICE, "unrelated")
    entries = {machine, other, (DEFAULT_CREDENTIAL_SERVICE, "trading212:invest")}
    monkeypatch.setattr(
        sys.modules["keyring"],
        "get_password",
        lambda *slot: "synthetic-secret" if slot in entries else None,
    )
    monkeypatch.setattr(
        sys.modules["keyring"], "delete_password", lambda *slot: entries.discard(slot)
    )
    with closing(sqlite3.connect(state / "trading_max.db")) as db, db:
        db.execute("CREATE TABLE connected_ai_link (singleton INTEGER, reference TEXT)")
        if reference:
            db.execute("INSERT INTO connected_ai_link VALUES (1, ?)", (reference,))
    workspace["erase"](state)
    workspace["erase"](state)
    assert entries == ({other} if reference == machine[1] else {machine, other})
    assert not state.exists()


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


@pytest.mark.parametrize("part", [".", "secrets"])
def test_erase_does_not_follow_links_swapped_at_confirmation(state, part, monkeypatch):
    outside = state.parent / "outside"
    outside.mkdir()
    (outside / "keep").touch()

    def swap(_):
        target = state / part
        target.rename(state.parent / "original")
        target.symlink_to(outside)
        return "DELETE"

    monkeypatch.setattr("builtins.input", swap)
    if part == ".":
        with pytest.raises(ValueError):
            workspace["erase"](state)
    else:
        workspace["erase"](state)
    assert (outside / "keep").exists()
