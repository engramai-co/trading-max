"""Export published portfolio data or erase a stopped local workspace."""

import argparse
import csv
import json
import os
import re
import shutil
import sqlite3
from contextlib import closing
from dataclasses import fields
from pathlib import Path
from uuid import UUID

from trading_max import cli
from trading_max.analytics.accounts import AccountPositionMetrics, AccountSnapshotMetrics
from trading_max.analytics.cash_flow_history import AccountCashFlow
from trading_max.analytics.cfd import CfdEvent
from trading_max.credentials import DEFAULT_CREDENTIAL_SERVICE
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.credentials import CredentialStoreError, KeyringCredentialStore, legacy_slots
from trading_max_api.dashboard_models import NavPoint, ResearchTradeFill
from trading_max_api.history_reader import daily_nav
from trading_max_api.llm_routing import PROVIDER_REGISTRY
from trading_max_api.oauth import ALTERNATE_REFERENCE

COLUMNS = {
    "accounts": [
        "account",
        *(
            k
            for k in AccountSnapshotMetrics.model_fields
            if k not in {"positions", "checks", "source", "profile"}
        ),
    ],
    "holdings": ["account", *AccountPositionMetrics.model_fields],
    "transactions": [
        "ticker",
        *ResearchTradeFill.model_fields,
        "broker_ticker",
        "price",
        "price_currency",
        "exchange_rate",
    ],
    "cash_flows": ["account", *AccountCashFlow.model_fields],
    "daily_values": list(NavPoint.model_fields),
    "cfd_events": [f.name for f in fields(CfdEvent) if f.name not in {"info", "provenance"}],
}


def export(root: Path, output: Path) -> None:
    if output.resolve().is_relative_to(root):
        raise ValueError("Export outside the workspace")
    store = ArtifactStore(root)
    manifest = store.latest_manifest()
    if not manifest:
        raise ValueError("No published snapshot")
    run = manifest.run_id
    keys = {ref.key for ref in manifest.artifacts}
    tables = {name: [] for name in COLUMNS}

    def add(name, row):
        tables[name].append({key: row.get(key) for key in COLUMNS[name]})

    accounts = store.read_json(run, "account/broker_snapshot_metrics.json")["accounts"]
    for code, profile in (("A", "invest"), ("B", "isa")):
        if code not in accounts:
            continue
        account = accounts[code]
        add("accounts", {**account, "account": profile})
        for position in account["positions"]:
            add("holdings", {**position, "account": profile})
        flow_key = f"account/nav/cash_flows_{code.lower()}.json"
        if flow_key in keys:
            for event in store.read_json(run, flow_key)["events"]:
                flow = AccountCashFlow.model_validate(event)
                add(
                    "cash_flows",
                    flow.model_dump(mode="json", by_alias=False) | {"account": profile},
                )
    if "account/trade_markers.json" in keys:
        for marker in store.read_json(run, "account/trade_markers.json")["rows"]:
            for fill in marker.get("fills", []):
                add("transactions", {**fill, "ticker": marker["ticker"]})
    if "account/cfd_ledger.json" in keys:
        for event in store.read_json(run, "account/cfd_ledger.json")["events"]:
            add("cfd_events", event)
    available = {
        code: accounts[code]
        for code in ("A", "B")
        if code in accounts and f"account/nav/daily_nav_{code.lower()}.csv" in keys
    }
    for point in daily_nav(store, manifest, available):
        add("daily_values", point.model_dump(mode="json", by_alias=False))

    output.mkdir(mode=0o700)
    (output / "portfolio.json").write_text(
        json.dumps({"run_id": run, **tables}, ensure_ascii=False), encoding="utf-8"
    )
    for name, rows in tables.items():
        with (output / f"{name}.csv").open("x", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=COLUMNS[name])
            writer.writeheader()
            writer.writerows(rows)
    print(f"Exported snapshot {run} to {output}")


def services(root: Path) -> list[str]:
    env = root / "secrets/trading_max.env"
    marker = root / "trading-max-workspace.json"
    result = []
    if env.is_symlink() or env.parent.is_symlink() or marker.is_symlink():
        raise ValueError("Linked workspace metadata")
    if env.is_file():
        config = cli._read_env(env)
        service = config.get("TRADING_MAX_CREDENTIAL_SERVICE", "").strip()
        if (
            config.get("TRADING_MAX_DEPLOYMENT_MODE") != "local_workstation"
            or (config.get("TRADING_MAX_STATE_ROOT") or config.get("TRADING_MAX_DATA_ROOT"))
            != str(root)
            or not service.startswith("com.engram.trading-max.")
            or (
                service == DEFAULT_CREDENTIAL_SERVICE and root != cli.default_state_root().resolve()
            )
        ):
            raise ValueError("Check the local workspace and its credential namespace")
        result.append(service)
    if marker.is_file():
        meta = json.loads(marker.read_text(encoding="utf-8"))
        if meta["format"] != "trading-max-local-workspace" or meta["schema"] != 1:
            raise ValueError("Unknown desktop workspace")
        result.append(f"com.engram.trading-max.workspace.{UUID(meta['id'])}")
    preview = root / "DESKTOP_PREVIEW_ONLY"
    if (
        preview.is_file()
        and not preview.is_symlink()
        and preview.read_text(encoding="utf-8").strip() == "trading-max-desktop-preview-v1"
    ):
        result.append("com.engram.trading-max.desktop-preview.credentials")
    if not result:
        raise ValueError("Unrecognized workspace")
    return result


DESKTOP_MARKERS = {"trading-max-workspace.json", "DESKTOP_PREVIEW_ONLY"}


def check_tree(root: Path) -> None:
    def fail(error: OSError) -> None:
        raise error

    for directory, dirs, files in root.walk(on_error=fail):
        if ".git" in dirs or ".git" in files:
            raise ValueError("Workspace contains a Git checkout")
        if directory != root and (
            DESKTOP_MARKERS.intersection(files)
            or (
                directory.name == "secrets"
                and directory.parent != root
                and "trading_max.env" in files
            )
        ):
            raise ValueError("Nested workspace")


def remove_contents(directory: Path, keep: set[str]) -> None:
    if directory.is_symlink():
        raise ValueError("Refusing to traverse a directory link")
    for path in directory.iterdir():
        if path.name in keep:
            continue
        if not path.is_symlink() and path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()


def connected_ai_reference(root: Path) -> str | None:
    path = root / "trading_max.db"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
            row = db.execute(
                "SELECT reference FROM connected_ai_link WHERE singleton = 1"
            ).fetchone()
    except sqlite3.Error:
        return None
    if row and isinstance(row[0], str) and re.fullmatch(r"connected-ai:[a-f0-9]{64}", row[0]):
        return row[0]
    return None


def erase(root: Path) -> None:
    if root.is_symlink() or not root.is_absolute():
        raise ValueError("Use an absolute workspace path without a symlink")
    root = root.resolve()
    if not root.exists():
        print(f"Already absent: {root}")
        return
    if Path.home().is_relative_to(root) or Path(__file__).resolve().is_relative_to(root):
        raise ValueError("Refusing to delete home or checkout")
    identity = root.lstat()
    references = [
        "trading212:invest",
        "trading212:isa",
        "alpaca:default",
        "eodhd:default",
        ALTERNATE_REFERENCE,
        *(spec.credential_ref for spec in PROVIDER_REGISTRY.values()),
    ]
    if reference := connected_ai_reference(root):
        references.append(reference)
    slots = []
    for service in services(root):
        for reference in references:
            if service == DEFAULT_CREDENTIAL_SERVICE:
                slots.extend(legacy_slots(reference))
            slots.append((service, reference))
    check_tree(root)
    print(f"Delete the entire workspace and all contents: {root}")
    for service, reference in slots:
        print(f"  {service} / {reference}")
    if input("With all services stopped, type DELETE to confirm: ") != "DELETE":
        print("Cancelled")
        return
    if not os.path.samestat(identity, root.lstat()):
        raise ValueError("Workspace changed during confirmation")
    for service, reference in slots:
        KeyringCredentialStore(service=service).delete(reference)
    remove_contents(root, DESKTOP_MARKERS | {"secrets"})
    secrets = root / "secrets"
    if secrets.is_symlink():
        secrets.unlink()
    elif secrets.is_dir():
        remove_contents(secrets, {"trading_max.env"})
        (secrets / "trading_max.env").unlink(missing_ok=True)
        secrets.rmdir()
    for marker in DESKTOP_MARKERS:
        (root / marker).unlink(missing_ok=True)
    root.rmdir()
    print(f"Deleted {root}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("export", "erase"):
        sub = commands.add_parser(command)
        sub.add_argument("--state-root", required=True, type=Path)
        if command == "export":
            sub.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    root = args.state_root.expanduser()
    try:
        if args.command == "erase":
            erase(root)
        elif root.is_dir():
            export(root.resolve(), args.output.expanduser())
        else:
            parser.error("Workspace not found")
    except (OSError, ValueError, KeyError, CredentialStoreError, EOFError) as exc:
        parser.exit(
            1,
            f"Workspace operation failed ({type(exc).__name__}). Check the path, metadata and OS credential manager.\n",
        )


if __name__ == "__main__":
    main()
