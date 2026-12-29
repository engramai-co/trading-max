"""Local-workstation first-sync progress and explicit, durable balance confirmation."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field
from trading_max.application.account_selection import ACCOUNT_PROFILES, SELECTION_KEY
from trading_max.application.broker_stages import broker_snapshot_key
from trading_max.infrastructure import ArtifactIntegrityError, SnapshotIntegrityError

from ..artifacts import ArtifactStore
from ..broker_runtime import connected_broker_accounts
from ..credentials import CredentialStoreError
from ..dashboard import published_broker
from ..job_errors import JobConflict
from ..models import ApiModel, JobRecord, JobStatus, ReadinessResponse, WriteModel
from .dependencies import OPTIONAL_EMPTY_BODY, app_service, require_write_auth
from .system import readiness

router = APIRouter(tags=["local-workspace"])
RECEIPT = "workspace-confirmation.json"


class WorkspaceConfirmation(WriteModel):
    run_id: str = Field(min_length=1, max_length=100)


class LocalWorkspaceStatus(ApiModel):
    name: str
    path: str
    connected_accounts: list[str]
    readiness: ReadinessResponse
    latest_full_job: JobRecord | None
    active_job_id: str | None
    can_confirm: bool
    confirmed: bool


@dataclass(frozen=True, slots=True)
class _WorkspaceSnapshot:
    root: Path
    binding: dict[str, str]
    accounts: list[str]
    fingerprints: dict[str, str]
    readiness: ReadinessResponse
    latest_full_job: JobRecord | None
    active_job_id: str | None
    synced_fingerprints: dict[str, str] | None
    can_confirm: bool
    confirmed: bool


def _workspace(request: Request) -> Path:
    settings = app_service(request, "settings")
    if settings.deployment_mode != "local_workstation":
        raise HTTPException(status_code=404, detail="local workstation mode required")
    raw = settings.data_root.expanduser()
    if raw.is_symlink() or not raw.is_dir():
        raise HTTPException(status_code=409, detail="local state root unavailable")
    return raw.resolve()


def _state_binding(request: Request, root: Path) -> dict[str, str]:
    store = app_service(request, "credential_store")
    service = getattr(store, "service", None)
    repository = app_service(request, "settings_repository")
    reader = getattr(repository, "state_instance_id", None)
    instance_id = reader() if callable(reader) else None
    if not isinstance(instance_id, str) or not instance_id.strip():
        raise HTTPException(status_code=503, detail="local state instance identity unavailable")
    return {
        "state_root": str(root),
        "state_instance_id": instance_id.strip(),
        "credential_service": service if isinstance(service, str) else "",
    }


def _connections(request: Request) -> tuple[list[str], dict[str, str], datetime | None]:
    settings = app_service(request, "settings")
    try:
        return connected_broker_accounts(
            app_service(request, "settings_repository"),
            app_service(request, "credential_store"),
            deployment_mode=settings.deployment_mode,
        )
    except CredentialStoreError as exc:
        raise _credential_unavailable(exc) from None


def _credential_unavailable(exc: CredentialStoreError) -> HTTPException:
    return HTTPException(
        status_code=503, detail={"code": exc.code, "message": "Cannot read account credentials"}
    )


def _synced_fingerprints(request: Request, full: JobRecord | None) -> dict[str, str] | None:
    if full is None or not full.snapshot_run_id:
        return None
    jobs = app_service(request, "jobs")
    reader = getattr(jobs, "synced_account_fingerprints", None)
    if not callable(reader):
        return None
    raw = reader(full.job_id, full.snapshot_run_id)
    if (
        not isinstance(raw, dict)
        or not raw
        or any(
            not isinstance(profile, str)
            or not profile
            or not isinstance(fingerprint, str)
            or not fingerprint
            for profile, fingerprint in raw.items()
        )
    ):
        return None
    return dict(sorted(raw.items()))


def _current_balances(store: ArtifactStore, job: JobRecord, profiles: list[str]) -> bool:
    run = job.snapshot_run_id
    if not run:
        return False
    try:
        manifest = store.load_manifest(run, require_retained=True)
        if manifest.run_id != run or manifest.source != f"{job.trigger}:{job.job_id}":
            return False
        selection = store.read_json(run, SELECTION_KEY)
        if sorted(selection["profiles"]) != profiles or selection.get("sync_errors"):
            return False
        nav = store.read_json(run, "account/nav/status.json")
        broker = published_broker(store, run)
        balances = broker["accounts"]
        expected = {code: profile for code, profile in ACCOUNT_PROFILES if profile in profiles}
        if (
            broker.get("aligned_totals")
            or not isinstance(balances, dict)
            or len(expected) != len(profiles)
            or balances.keys() != expected.keys()
        ):
            return False
        for code, profile in expected.items():
            if nav[code]["status"] != "current":
                return False
            account = store.read_json(run, f"account/{profile}.json")
            _, info = store.artifact_path(run, broker_snapshot_key(profile, intraday=False))
            raw = store.immutable_artifacts.get_ref(store.artifact_id(info))
            balance = balances[code]
            if (
                raw.quality.status != "verified"
                or account["source"] != f"artifact:{raw.artifact_id}"
                or account["profile"] != profile
                or not account["fetched_at"]
                or nav[code]["asOf"] != account["fetched_at"]
                or not isfinite(float(account["total_value_gbp"]))
                or any(
                    balance[key] != account[key]
                    for key in ("profile", "fetched_at", "total_value_gbp")
                )
            ):
                return False
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        ArtifactIntegrityError,
        SnapshotIntegrityError,
    ):
        return False
    return True


def _receipt(root: Path) -> dict:
    path = root / RECEIPT
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 8192:
        return {}
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (ValueError, OSError):
        return {}


def _remove_matching_receipt(path: Path, expected: dict[str, object]) -> None:
    if _receipt(path.parent) == expected:
        path.unlink(missing_ok=True)


def _evaluate_workspace(request: Request) -> _WorkspaceSnapshot:
    root = _workspace(request)
    binding = _state_binding(request, root)
    accounts, fingerprints, updated_at = _connections(request)
    jobs = app_service(request, "jobs")
    full, _ = jobs.latest_refreshes()
    active_job_id = jobs.active_job_id
    state = readiness(request)
    synced_fingerprints = _synced_fingerprints(request, full)
    can_confirm = bool(
        accounts
        and fingerprints
        and state.status == "ready"
        and state.latest_run_id
        and not active_job_id
        and full
        and full.status == JobStatus.SUCCEEDED
        and not full.skip_sync
        and full.scope in {"all", "accounts"}
        and full.snapshot_run_id == state.latest_run_id
        and full.started_at
        and (updated_at is None or full.started_at >= updated_at)
        and synced_fingerprints is not None
        and synced_fingerprints == fingerprints
        and _current_balances(app_service(request, "store"), full, accounts)
    )
    receipt = _receipt(root)
    receipt_accounts = receipt.get("accounts")
    confirmed = bool(
        accounts
        and fingerprints
        and state.latest_run_id
        and isinstance(receipt.get("state_instance_id"), str)
        and receipt.get("state_instance_id") == binding["state_instance_id"]
        and receipt.get("state_root") == binding["state_root"]
        and receipt.get("credential_service") == binding["credential_service"]
        and isinstance(receipt_accounts, dict)
        and receipt_accounts == fingerprints
        and isinstance(receipt.get("run_id"), str)
        and receipt.get("run_id")
    )
    return _WorkspaceSnapshot(
        root=root,
        binding=binding,
        accounts=accounts,
        fingerprints=fingerprints,
        readiness=state,
        latest_full_job=full,
        active_job_id=active_job_id,
        synced_fingerprints=synced_fingerprints,
        can_confirm=can_confirm,
        confirmed=confirmed,
    )


def _status_response(snapshot: _WorkspaceSnapshot) -> LocalWorkspaceStatus:
    return LocalWorkspaceStatus(
        name=snapshot.root.name or str(snapshot.root),
        path=str(snapshot.root),
        connected_accounts=snapshot.accounts,
        readiness=snapshot.readiness,
        latest_full_job=snapshot.latest_full_job,
        active_job_id=snapshot.active_job_id,
        can_confirm=snapshot.can_confirm,
        confirmed=snapshot.confirmed,
    )


@router.get("/v1/local-workspace", response_model=LocalWorkspaceStatus)
def local_workspace(request: Request) -> LocalWorkspaceStatus:
    return _status_response(_evaluate_workspace(request))


@router.post(
    "/v1/local-workspace/confirm",
    response_model=LocalWorkspaceStatus,
    dependencies=[Depends(require_write_auth)],
)
def confirm_workspace(body: WorkspaceConfirmation, request: Request) -> LocalWorkspaceStatus:
    snapshot = _evaluate_workspace(request)
    if (
        not snapshot.can_confirm
        or snapshot.readiness.latest_run_id != body.run_id
        or snapshot.synced_fingerprints is None
        or snapshot.synced_fingerprints != snapshot.fingerprints
    ):
        raise HTTPException(
            status_code=409,
            detail="Complete a successful account refresh before confirming the current totals",
        )
    validated_accounts = dict(snapshot.synced_fingerprints)
    value: dict[str, object] = {
        "state_root": snapshot.binding["state_root"],
        "state_instance_id": snapshot.binding["state_instance_id"],
        "credential_service": snapshot.binding["credential_service"],
        "run_id": body.run_id,
        "accounts": validated_accounts,
        "confirmed_at": datetime.now(UTC).isoformat(),
    }
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=snapshot.root,
            prefix=".workspace-confirmation-",
            delete=False,
        ) as output:
            temporary = Path(output.name)
            json.dump(value, output)
            output.flush()
            os.fsync(output.fileno())
        current = _evaluate_workspace(request)
        if (
            not current.can_confirm
            or current.readiness.latest_run_id != body.run_id
            or current.binding != snapshot.binding
            or current.synced_fingerprints != validated_accounts
            or current.fingerprints != validated_accounts
        ):
            raise HTTPException(
                status_code=409,
                detail="Account connections changed before confirmation completed",
            )
        temporary.replace(snapshot.root / RECEIPT)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    confirmed_status = _evaluate_workspace(request)
    if (
        not confirmed_status.confirmed
        or not confirmed_status.can_confirm
        or confirmed_status.readiness.latest_run_id != body.run_id
        or confirmed_status.binding != snapshot.binding
        or confirmed_status.fingerprints != validated_accounts
    ):
        _remove_matching_receipt(snapshot.root / RECEIPT, value)
        raise HTTPException(
            status_code=409,
            detail="Account connections changed before confirmation completed",
        )
    return _status_response(confirmed_status)


@router.post(
    "/v1/local-workspace/refresh",
    openapi_extra=OPTIONAL_EMPTY_BODY,
    response_model=JobRecord,
    dependencies=[Depends(require_write_auth)],
    status_code=202,
)
def first_refresh(request: Request) -> JobRecord:
    _workspace(request)
    accounts, _, _ = _connections(request)
    if not accounts:
        raise HTTPException(status_code=409, detail="Connect and save a Trading 212 account first")
    jobs = app_service(request, "jobs")
    active_job_id = jobs.active_job_id
    if active_job_id:
        return jobs.get(active_job_id)
    try:
        return jobs.submit("all", skip_sync=False, tickers=[], trigger="on_demand")
    except CredentialStoreError as exc:
        raise _credential_unavailable(exc) from None
    except JobConflict as exc:
        active_job_id = jobs.active_job_id
        if active_job_id:
            return jobs.get(active_job_id)
        raise HTTPException(status_code=409, detail="Another refresh is already queued") from exc
