"""Local-only controls for the workspace's outbound connection."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import ConfigDict, Field

from ..connector.manager import Action, ConnectedAIStatus
from ..models import ApiModel
from .dependencies import require_write_auth
from .local_workspace import local_workspace
from .system import readiness


def local_request(request: Request, response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"
    local = {"127.0.0.1", "::1", "localhost"}
    settings = request.app.state.settings
    if (
        request.client is None
        or request.client.host not in local
        or request.url.hostname not in local
        or request.headers.get("origin") is not None
        or request.headers.get("x-trading-max-caller") != "web"
        or settings.api_host not in local
        or settings.deployment_mode not in {"local_workstation", "personal_tailnet"}
        or (settings.deployment_mode == "personal_tailnet" and not settings.api_token)
        or any(name in request.headers for name in ("forwarded", "x-forwarded-for", "via"))
    ):
        raise HTTPException(403, "local workspace required")


router = APIRouter(
    prefix="/v1/settings/connected-ai",
    tags=["settings"],
    dependencies=[Depends(require_write_auth), Depends(local_request)],
)


class ConnectedAIChange(ApiModel):
    model_config = ConfigDict(extra="forbid")
    action: Action
    confirmation_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


def _with_confirmation(request: Request, status: ConnectedAIStatus) -> ConnectedAIStatus:
    workspace = request.app.state.connected_ai.workspace
    if (
        not workspace.managed
        or status.state not in {"disconnected", "error", "revoked"}
        or workspace.registration() is not None
    ):
        return status
    selected = workspace.selection(enrolling=True)
    if not selected or readiness(request).status != "ready":
        return ConnectedAIStatus(state="unavailable", error="not_ready")
    return status.model_copy(update={"confirmation_id": selected.confirmation_id})


@router.get("", response_model=ConnectedAIStatus)
async def connected_ai_status(request: Request) -> ConnectedAIStatus:
    status = await request.app.state.connected_ai.inspect()
    return await asyncio.to_thread(_with_confirmation, request, status)


@router.post("", response_model=ConnectedAIStatus)
async def change_connected_ai(request: Request, body: ConnectedAIChange) -> ConnectedAIStatus:
    manager = request.app.state.connected_ai
    if body.confirmation_id is not None and (
        body.action != "connect" or not manager.workspace.managed
    ):
        raise HTTPException(422, "unexpected confirmation")
    if body.action in {"connect", "resume"}:
        if manager.workspace.managed:
            ready = (await asyncio.to_thread(readiness, request)).status == "ready"
        else:
            state = await asyncio.to_thread(local_workspace, request)
            ready = state.confirmed and state.readiness.status == "ready"
        if not ready:
            return ConnectedAIStatus(state="unavailable", error="not_ready")
    status = await manager.perform(body.action, body.confirmation_id)
    return await asyncio.to_thread(_with_confirmation, request, status)
