"""Owner confirmation for a managed Mac, isolated from workstation onboarding."""

from __future__ import annotations

import hmac
import json
from dataclasses import dataclass

from starlette.datastructures import State
from trading_max.application.account_selection import ACCOUNT_PROFILES, SELECTION_KEY
from trading_max.application.broker_stages import broker_snapshot_key
from trading_max.infrastructure import ArtifactIntegrityError, SnapshotIntegrityError

from ..agent.tools import BROKER, LIVE
from ..artifacts import ArtifactStore
from ..credentials import secret_fingerprint
from ..models import JobStatus, SnapshotManifest


@dataclass(frozen=True)
class ManagedAccounts:
    profiles: frozenset[str]
    identity: str
    run_id: str


def _account_id(payload: dict, profile: str, live: bool) -> str:
    if payload["profile"] != profile or payload["environment"] != "live":
        raise ValueError("wrong broker profile")
    value = payload["account_summary"]["id"] if live else payload["account"]["account_id"]
    if type(value) not in (int, str) or not str(value).strip():
        raise ValueError("missing broker identity")
    return str(value).strip()


def _identities(
    store: ArtifactStore, snapshot: SnapshotManifest, profiles: frozenset[str]
) -> dict[str, str]:
    run = snapshot.run_id
    keys = {ref.key for ref in snapshot.artifacts}
    selection = store.read_json(run, SELECTION_KEY)
    selected = selection["profiles"]
    if (
        not isinstance(selected, list)
        or len(selected) != len(profiles)
        or set(selected) != profiles
        or selection.get("sync_errors")
    ):
        raise ValueError("incomplete selection")
    accounts = store.read_json(run, BROKER)["accounts"]
    live = store.read_json(run, LIVE)["accounts"] if LIVE in keys else {}
    codes = {code for code, profile in ACCOUNT_PROFILES if profile in profiles}
    if (set(accounts) & {"A", "B"}) != codes or (set(live) & {"A", "B"}) - codes:
        raise ValueError("unexpected accounts")
    identities = {}
    for code, profile in ACCOUNT_PROFILES:
        if profile not in profiles:
            continue
        raw = store.read_json(run, broker_snapshot_key(profile, intraday=False))
        identity = _account_id(raw, profile, False)
        live_key = broker_snapshot_key(profile, intraday=True)
        if (code in live or live_key in keys) and _account_id(
            store.read_json(run, live_key), profile, True
        ) != identity:
            raise ValueError("inconsistent account")
        identities[profile] = identity
    if len(set(identities.values())) != len(profiles):
        raise ValueError("duplicate accounts")
    return identities


def managed_accounts(
    state: State, *, verify_credentials: bool, enrolling: bool, run_id: str | None
) -> ManagedAccounts | None:
    brokers = [
        item
        for item in state.settings_repository.list_integrations()
        if item.provider == "trading212" and item.enabled
    ]
    profiles = frozenset(item.profile for item in brokers)
    if not profiles or not profiles <= {"invest", "isa"} or len(profiles) != len(brokers):
        return None
    revisions = {}
    for item in brokers:
        if not item.configured or item.needs_secret or not item.credential_fingerprint:
            return None
        if verify_credentials:
            secret = state.credential_store.get(item.integration_id)
            if not secret or secret_fingerprint(secret) != item.credential_fingerprint:
                return None
        revisions[item.profile] = (item.credential_fingerprint, item.revision)
    store = state.store
    try:
        latest = (
            store.load_manifest(run_id, require_retained=True)
            if run_id
            else store.latest_manifest()
        )
        if latest is None:
            return None
        identities = _identities(store, latest, profiles)
        if enrolling:
            full, _ = state.jobs.latest_refreshes()
            if (
                not full
                or full.status != JobStatus.SUCCEEDED
                or full.skip_sync
                or full.scope not in {"all", "accounts"}
                or not full.snapshot_run_id
                or not full.started_at
                or any(item.updated_at > full.started_at for item in brokers)
                or state.jobs.active_job_id
            ):
                return None
            synced = store.load_manifest(full.snapshot_run_id, require_retained=True)
            if (
                synced.run_id != latest.run_id
                and _identities(store, synced, profiles) != identities
            ):
                return None
            for run in {synced.run_id, latest.run_id}:
                nav = store.read_json(run, "account/nav/status.json")
                for code, profile in ACCOUNT_PROFILES:
                    if profile in profiles and nav[code]["status"] != "current":
                        return None
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        SnapshotIntegrityError,
        ArtifactIntegrityError,
    ):
        return None
    material = json.dumps(["connected-ai", "live", identities, revisions], sort_keys=True)
    identity = hmac.digest(state.settings.api_token.encode(), material.encode(), "sha256").hex()
    return ManagedAccounts(profiles, identity, latest.run_id)
