"""Extend cash-flow evidence during live collection without fetching market history."""

import hashlib
from pathlib import Path

from trading_max.analytics.cash_flow_history import AccountCashFlowHistory, extend_live_cash_flows
from trading_max.domain import ArtifactQuality, ArtifactRef
from trading_max.infrastructure import ContentAddressedArtifactStore, SnapshotStore, StoredArtifact
from trading_max.ingestion.brokers.trading212 import (
    latest_cash_transactions_path,
    latest_export_path,
    latest_live_cash_transactions,
)

from .account_selection import ACCOUNT_PROFILES


def ledger_digest(sources: tuple[Path | None, Path | None]) -> str:
    digest = hashlib.sha256()
    for source in sources:
        digest.update(source.read_bytes() if source is not None else b"absent")
        digest.update(b"\0")
    return digest.hexdigest()


def live_cash_flow_refs(
    artifacts: ContentAddressedArtifactStore,
    snapshots: SnapshotStore,
    state_root: Path | None,
    snapshots_by_code: dict[str, StoredArtifact],
    producer_version: str,
) -> list[ArtifactRef]:
    previous = snapshots.latest()
    if state_root is None or previous is None:
        return []
    existing = {ref.key: ref for ref in previous.manifest.artifacts}
    result = []
    for code, profile in ACCOUNT_PROFILES:
        account = snapshots_by_code.get(code)
        if account is None:
            continue
        key = f"account/nav/cash_flows_{code.lower()}.json"
        ref = existing.get(key)
        if ref is None:
            continue
        try:
            history = AccountCashFlowHistory.model_validate(
                artifacts.get_json(ref.artifact_id).payload
            )
            broker_root = state_root / "trading212"
            export = latest_export_path(profile, data_root=broker_root)
            if export is None:
                continue
            digest = ledger_digest(
                (
                    export,
                    latest_cash_transactions_path(profile, data_root=broker_root),
                )
            )
            baselines = [
                artifacts.get_json(existing[baseline].artifact_id).payload
                for baseline in (f"account/intraday/{profile}.json", f"account/{profile}.json")
                if baseline in existing
            ]
            extended = extend_live_cash_flows(
                history,
                account.payload,
                digest,
                baselines=baselines,
                live_cash=latest_live_cash_transactions(profile, data_root=broker_root),
            )
        except (OSError, KeyError, TypeError, ValueError):
            continue
        if extended is None:
            continue
        movements = len(extended.events) - len(history.events)
        stored = artifacts.put_json(
            key=key,
            payload=extended.model_dump(mode="json", by_alias=False),
            kind="account_cash_flows",
            as_of=extended.covered_until.isoformat(),
            producer_version=producer_version,
            dependency_artifact_ids=[ref.artifact_id, account.ref.artifact_id],
            quality=ArtifactQuality(
                status="verified",
                coverage=(
                    f"reconciled cash flows; {movements} live broker deposit or withdrawal "
                    "movements explain the whole cash change, quantities unchanged"
                    if movements
                    else "reconciled cash flows; unchanged live cash and position quantities"
                ),
            ),
        )
        result.append(stored.ref)
    return result
