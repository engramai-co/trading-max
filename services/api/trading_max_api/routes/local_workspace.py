"""Local-workstation first-sync progress and explicit, durable balance confirmation."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field

from ..credentials import CredentialStoreError, secret_fingerprint
from ..job_errors import JobConflict
from ..models import ApiModel, JobRecord, JobStatus, ReadinessResponse
from .dependencies import app_service, require_write_auth
from .system import readiness

router = APIRouter(tags=["local-workspace"])
RECEIPT = "workspace-confirmation.json"


class WorkspaceConfirmation(ApiModel):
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
    return {
        "state_root": str(root),
        "credential_service": service if isinstance(service, str) else "",
    }


def _connections(request: Request) -> tuple[list[str], dict[str, str]]:
    accounts, fingerprints = [], {}
    credential_store = app_service(request, "credential_store")
    for item in app_service(request, "settings_repository").list_integrations():
        if (
            item.provider == "trading212"
            and item.configured
            and item.enabled
            and not item.needs_secret
        ):
            try:
                secret = credential_store.get(item.integration_id)
            except CredentialStoreError:
                secret = None
            if secret:
                accounts.append(item.profile)
                fingerprints[item.profile] = (
                    f"{item.credential_fingerprint}:{item.revision}:{secret_fingerprint(secret)}"
                )
    return sorted(accounts), fingerprints


def _receipt(root: Path) -> dict:
    path = root / RECEIPT
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 8192:
        return {}
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (ValueError, OSError):
        return {}


@router.get("/v1/local-workspace", response_model=LocalWorkspaceStatus)
def local_workspace(request: Request) -> LocalWorkspaceStatus:
    root = _workspace(request)
    binding = _state_binding(request, root)
    accounts, fingerprints = _connections(request)
    jobs = app_service(request, "jobs")
    full, _ = jobs.latest_refreshes()
    state = readiness(request)
    connections = app_service(request, "settings_repository").list_integrations()
    updated_at = max(
        (
            item.updated_at
            for item in connections
            if item.provider == "trading212" and item.profile in accounts
        ),
        default=None,
    )
    can_confirm = bool(
        accounts
        and state.status == "ready"
        and not jobs.active_job_id
        and full
        and full.status == JobStatus.SUCCEEDED
        and not full.skip_sync
        and full.scope in {"all", "accounts"}
        and full.snapshot_run_id == state.latest_run_id
        and full.started_at
        and updated_at
        and full.started_at >= updated_at
    )
    receipt = _receipt(root)
    confirmed = bool(
        accounts
        and state.latest_run_id
        and receipt.get("state_root") == binding["state_root"]
        and receipt.get("credential_service") == binding["credential_service"]
        and receipt.get("accounts") == fingerprints
        and isinstance(receipt.get("run_id"), str)
        and receipt.get("run_id")
    )
    return LocalWorkspaceStatus(
        name=root.name or str(root),
        path=str(root),
        connected_accounts=accounts,
        readiness=state,
        latest_full_job=full,
        active_job_id=jobs.active_job_id,
        can_confirm=can_confirm,
        confirmed=confirmed,
    )


@router.post(
    "/v1/local-workspace/confirm",
    response_model=LocalWorkspaceStatus,
    dependencies=[Depends(require_write_auth)],
)
def confirm_workspace(body: WorkspaceConfirmation, request: Request) -> LocalWorkspaceStatus:
    root = _workspace(request)
    current = local_workspace(request)
    if not current.can_confirm or current.readiness.latest_run_id != body.run_id:
        raise HTTPException(
            status_code=409,
            detail="Complete a successful account refresh before confirming the current totals",
        )
    binding = _state_binding(request, root)
    _, fingerprints = _connections(request)
    value = {
        "state_root": binding["state_root"],
        "credential_service": binding["credential_service"],
        "run_id": body.run_id,
        "accounts": fingerprints,
        "confirmed_at": datetime.now(UTC).isoformat(),
    }
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=root, prefix=".workspace-confirmation-", delete=False
        ) as output:
            temporary = Path(output.name)
            json.dump(value, output)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(root / RECEIPT)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return local_workspace(request)


@router.post(
    "/v1/local-workspace/refresh",
    response_model=JobRecord,
    dependencies=[Depends(require_write_auth)],
    status_code=202,
)
def first_refresh(request: Request) -> JobRecord:
    _workspace(request)
    accounts, _ = _connections(request)
    if not accounts:
        raise HTTPException(status_code=409, detail="Connect and save a Trading 212 account first")
    jobs = app_service(request, "jobs")
    active_job_id = jobs.active_job_id
    if active_job_id:
        return jobs.get(active_job_id)
    try:
        return jobs.submit("all", skip_sync=False, tickers=[], trigger="on_demand")
    except JobConflict as exc:
        active_job_id = jobs.active_job_id
        if active_job_id:
            return jobs.get(active_job_id)
        raise HTTPException(status_code=409, detail="Another refresh is already queued") from exc
