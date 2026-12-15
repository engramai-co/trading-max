"""Resolve explicit and legacy broker connections and canonical account fingerprints."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from trading_max.credentials import legacy_credential_lookup_enabled
from trading_max.ingestion.brokers.trading212 import (
    Trading212Credentials,
    Trading212CredentialsError,
)

from .credentials import CredentialStoreError, secret_fingerprint


def broker_secret_fingerprint(secret: str) -> str:
    try:
        payload = json.loads(secret)
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        api_key = str(payload.get("api_key", "")).strip()
        api_secret = str(payload.get("api_secret", "")).strip()
        if api_key and api_secret:
            canonical = json.dumps(
                {"api_key": api_key, "api_secret": api_secret},
                separators=(",", ":"),
            )
            return secret_fingerprint(canonical)
    return secret_fingerprint(secret)


def _legacy_verified_broker_accounts() -> dict[str, str]:
    if not legacy_credential_lookup_enabled():
        return {}
    resolved: dict[str, str] = {}
    for profile in ("invest", "isa"):
        try:
            credentials = Trading212Credentials.from_sources(profile)
        except Trading212CredentialsError:
            continue
        resolved[profile] = f"legacy:0:{credentials.fingerprint()}"
    return dict(sorted(resolved.items()))


def connected_broker_accounts(
    preferences,
    credential_store,
    *,
    deployment_mode: str = "local_workstation",
) -> tuple[list[str], dict[str, str], datetime | None]:
    integrations = [
        item for item in preferences.list_integrations() if item.provider == "trading212"
    ]
    configured = [item for item in integrations if item.configured]
    if configured:
        accounts: list[str] = []
        fingerprints: dict[str, str] = {}
        latest_updated_at: datetime | None = None
        for item in configured:
            if item.enabled and not item.needs_secret:
                if credential_store is None:
                    secret = None
                else:
                    try:
                        secret = credential_store.get(item.integration_id)
                    except CredentialStoreError:
                        secret = None
                if secret:
                    accounts.append(item.profile)
                    fingerprints[item.profile] = (
                        f"{item.credential_fingerprint}:{item.revision}:"
                        f"{broker_secret_fingerprint(secret)}"
                    )
                    if latest_updated_at is None or item.updated_at > latest_updated_at:
                        latest_updated_at = item.updated_at
        return sorted(accounts), dict(sorted(fingerprints.items())), latest_updated_at
    if deployment_mode != "local_workstation":
        return [], {}, None
    history = getattr(preferences, "has_broker_settings_history", None)
    if integrations or (callable(history) and history()):
        return [], {}, None
    legacy = _legacy_verified_broker_accounts()
    return sorted(legacy), legacy, None


def broker_account_fingerprints_loader(
    preferences,
    credential_store,
    *,
    deployment_mode: str = "local_workstation",
):
    def fingerprints() -> dict[str, str]:
        _, current, _ = connected_broker_accounts(
            preferences,
            credential_store,
            deployment_mode=deployment_mode,
        )
        return current

    return fingerprints


def _state_root_from_preferences(preferences) -> Path | None:
    database = getattr(preferences, "database", None)
    path = getattr(database, "path", None)
    return path.parent if isinstance(path, Path) else None


def _retained_broker_profiles(data_root: Path | None) -> tuple[str, ...]:
    if data_root is None or not data_root.is_dir():
        return ()
    roots = (data_root / "trading212", data_root / "raw" / "trading212")
    found: list[str] = []
    for profile in ("invest", "isa"):
        if any(
            (root / profile / "snapshots").is_dir()
            and any((root / profile / "snapshots").glob("snapshot_*.json"))
            for root in roots
        ):
            found.append(profile)
    return tuple(found)


def broker_profiles_loader(
    preferences,
    credential_store=None,
    *,
    deployment_mode: str = "local_workstation",
    include_retained_snapshots: bool = False,
):
    def profiles() -> tuple[str, ...]:
        if deployment_mode != "local_workstation":
            integrations = [
                item for item in preferences.list_integrations() if item.provider == "trading212"
            ]
            configured = [item for item in integrations if item.configured]
            if configured:
                return tuple(
                    sorted(
                        item.profile
                        for item in configured
                        if item.enabled and not item.needs_secret
                    )
                )
            return () if preferences.has_broker_settings_history() else ("invest", "isa")
        accounts, _, _ = connected_broker_accounts(
            preferences,
            credential_store,
            deployment_mode=deployment_mode,
        )
        if accounts or not include_retained_snapshots:
            return tuple(accounts)
        integrations = [
            item for item in preferences.list_integrations() if item.provider == "trading212"
        ]
        history = getattr(preferences, "has_broker_settings_history", None)
        if integrations or (callable(history) and history()):
            return ()
        return _retained_broker_profiles(_state_root_from_preferences(preferences))

    return profiles
