"""Local-only controls for the workspace's outbound connection."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import ConfigDict

from ..connector.manager import Action, ConnectedAIStatus
from ..models import ApiModel
from .dependencies import require_write_auth
from .local_workspace import local_workspace


def local_request(request: Request, response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"
    local = {"127.0.0.1", "::1", "localhost"}
    if (
        request.client is None
        or request.client.host not in local
        or request.url.hostname not in local
        or request.headers.get("origin") is not None
        or request.headers.get("x-trading-max-caller") != "web"
        or request.app.state.settings.deployment_mode != "local_workstation"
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


@router.get("", response_model=ConnectedAIStatus)
async def connected_ai_status(request: Request) -> ConnectedAIStatus:
    return await request.app.state.connected_ai.inspect()


@router.post("", response_model=ConnectedAIStatus)
async def change_connected_ai(request: Request, body: ConnectedAIChange) -> ConnectedAIStatus:
    if body.action in {"connect", "resume"}:
        state = await asyncio.to_thread(local_workspace, request)
        if not state.confirmed or state.readiness.status != "ready":
            return ConnectedAIStatus(state="unavailable", error="not_ready")
    return await request.app.state.connected_ai.perform(body.action)
