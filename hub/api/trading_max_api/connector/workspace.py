"""Bind an opt-in link to one confirmed local workspace and its account selection."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Literal

from fastapi import FastAPI

from ..broker_runtime import connected_broker_accounts
from ..routes.local_workspace import _receipt
from .managed import managed_accounts

Mode = Literal["enabled", "paused", "revoking"]


def digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Selection:
    binding: str
    profiles: frozenset[str]
    confirmation_id: str | None = None


@dataclass(frozen=True)
class Registration:
    binding: str
    reference: str
    mode: Mode


class Workspace:
    def __init__(self, app: FastAPI) -> None:
        self.state = app.state
        self.root = self.state.settings.data_root.expanduser()
        self.preferences = self.state.settings_repository
        self.database = self.preferences.database

    @property
    def managed(self) -> bool:
        return self.state.settings.deployment_mode == "personal_tailnet"

    def local(self) -> bool:
        settings = self.state.settings
        return (
            (
                settings.deployment_mode == "local_workstation"
                or (self.managed and bool(settings.api_token))
            )
            and settings.api_host in {"127.0.0.1", "localhost", "::1"}
            and not self.root.is_symlink()
            and self.root.is_dir()
            and not any(
                (self.root / marker).exists()
                for marker in ("BROKER_MOCK_ONLY", "SYNTHETIC_DEMO_ONLY")
            )
        )

    def identity(self) -> dict[str, str]:
        return {
            "state_root": str(self.root.resolve()),
            "state_instance_id": self.preferences.state_instance_id(),
            "credential_service": getattr(self.state.credential_store, "service", ""),
        }

    def binding(self, *, verify_credentials: bool = False) -> str | None:
        selected = self.selection(verify_credentials=verify_credentials)
        return selected.binding if selected else None

    def selection(
        self,
        *,
        verify_credentials: bool = False,
        enrolling: bool = False,
        run_id: str | None = None,
    ) -> Selection | None:
        if not self.local():
            return None
        if self.managed:
            accounts = managed_accounts(
                self.state,
                verify_credentials=verify_credentials,
                enrolling=enrolling,
                run_id=run_id,
            )
            if accounts is None:
                return None
            binding = digest(self.identity(), "personal_tailnet", accounts.identity)
            return Selection(
                binding, accounts.profiles, digest("confirm", binding, accounts.run_id)
            )
        receipt = _receipt(self.root)
        accounts = receipt.get("accounts")
        if (
            not isinstance(accounts, dict)
            or not accounts
            or not accounts.keys() <= {"invest", "isa"}
            or not receipt.get("run_id")
        ):
            return None
        identity = self.identity()
        if any(receipt.get(key) != expected for key, expected in identity.items()):
            return None
        if verify_credentials:
            _, current, _ = connected_broker_accounts(
                self.preferences,
                self.state.credential_store,
                deployment_mode=self.state.settings.deployment_mode,
            )
            if current != accounts:
                return None
        else:
            brokers = [
                item
                for item in self.preferences.list_integrations()
                if item.provider == "trading212"
            ]
            active = {
                item.profile: f"{item.credential_fingerprint}:{item.revision}:"
                for item in brokers
                if item.enabled and item.configured and not item.needs_secret
            }
            if brokers and (
                active.keys() != accounts.keys()
                or not all(
                    isinstance(accounts[key], str) and accounts[key].startswith(prefix)
                    for key, prefix in active.items()
                )
            ):
                return None
            if not brokers and not all(
                isinstance(value, str) and value.startswith("legacy:")
                for value in accounts.values()
            ):
                return None
        with self.database.read() as db:
            synced = db.execute(
                "SELECT account_fingerprints_json FROM job_sync_accounts ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        if synced is None or json.loads(synced[0]) != accounts:
            return None
        return Selection(digest(identity, accounts), frozenset(accounts))

    def registration(self) -> Registration | None:
        with self.database.read() as db:
            row = db.execute("SELECT * FROM connected_ai_link WHERE singleton = 1").fetchone()
        if (
            row is None
            or row["workspace"] != digest(self.identity())
            or not re.fullmatch(r"connected-ai:[a-f0-9]{64}", row["reference"])
        ):
            return None
        return Registration(row["binding"], row["reference"], row["mode"])

    def save(self, registration: Registration) -> None:
        workspace = digest(self.identity())
        with self.database.durable_write() as db:
            db.execute(
                "DELETE FROM connected_ai_link WHERE reference != ?", (registration.reference,)
            )
            db.execute(
                """INSERT INTO connected_ai_link (singleton,workspace,binding,reference,mode)
                   VALUES (1,?,?,?,?) ON CONFLICT(singleton) DO UPDATE SET mode=excluded.mode""",
                (workspace, registration.binding, registration.reference, registration.mode),
            )

    def forget(self, reference: str) -> None:
        with self.database.durable_write() as db:
            db.execute("DELETE FROM connected_ai_evidence WHERE reference = ?", (reference,))
            db.execute("DELETE FROM connected_ai_link WHERE reference = ?", (reference,))
