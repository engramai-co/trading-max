"""One outbound Max Connect session for the selected local workspace."""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from typing import Literal

import httpx
from fastapi import FastAPI
from max_connector import device
from max_connector.machine import LinkState, LinkStatus, MachineLink
from pydantic import Field, TypeAdapter
from trading_max import __version__

from ..credentials import CredentialStoreError
from ..models import ApiModel
from .evidence import PublishedFacts
from .workspace import Registration, Workspace, digest

APP = f"trading-max/{__version__}"
CLIENT = "trading-max"
GATEWAY = device.DEFAULT_GATEWAY
Action = Literal["connect", "cancel", "pause", "resume", "disconnect"]
State = Literal[
    "unavailable",
    "disconnected",
    "connecting",
    "awaiting_approval",
    "connected",
    "reconnecting",
    "paused",
    "revoked",
    "replaced",
    "outdated",
    "error",
]


class ConnectedAgent(ApiModel):
    name: str = Field(min_length=1, max_length=128)
    disclosure: Literal["ratios", "amounts"]


class ConnectedAIStatus(ApiModel):
    state: State
    since: datetime = Field(default_factory=lambda: datetime.now(UTC))
    confirmation_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    user_code: str | None = None
    verification_url: str | None = None
    error: str | None = None
    agents: list[ConnectedAgent] | None = None


async def connected_agents(token: str) -> list[ConnectedAgent] | None:
    try:
        async with httpx.AsyncClient(timeout=3, follow_redirects=False, trust_env=False) as client:
            response = await client.get(
                f"{GATEWAY}/machine/agents", headers={"Authorization": f"Bearer {token}"}
            )
            if response.status_code == 200:
                return TypeAdapter(list[ConnectedAgent]).validate_python(response.json()["agents"])
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        pass
    return None


class ConnectionManager:
    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.workspace = Workspace(app)
        self.credentials = app.state.credential_store
        self.status = ConnectedAIStatus(state="disconnected")
        self.lock = asyncio.Lock()
        self._poll: asyncio.Task | None = None
        self._session: asyncio.Task | None = None
        self._agents_at = 0.0
        self._token: str | None = None
        self._source: PublishedFacts | None = None

    def _set(self, state: State, error: str | None = None) -> None:
        self.status = ConnectedAIStatus(state=state, error=error)
        self._agents_at = 0

    async def start(self) -> None:
        if not await asyncio.to_thread(self.workspace.local):
            self._set("unavailable", "not_ready")
            return
        async with self.lock:
            try:
                saved = await asyncio.to_thread(self.workspace.registration)
                if saved is None:
                    return
                if saved.mode == "paused":
                    self._set("paused")
                elif saved.mode == "revoking":
                    self._set("error", "revocation_pending")
                else:
                    await self._restore(saved)
            except Exception:
                self._set("error", "credential_store_unavailable")

    async def close(self) -> None:
        async with self.lock:
            await self._stop()

    async def _stop(self) -> None:
        self._token = None
        if self._source is not None:
            self._source.close()
            self._source = None
        for task in (self._poll, self._session):
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, TimeoutError):
                    await asyncio.wait_for(task, 0.8)
        self._session = self._poll = None

    async def inspect(self) -> ConnectedAIStatus:
        if self.status.state in {"disconnected", "unavailable"}:
            if not await asyncio.to_thread(self.workspace.binding):
                return ConnectedAIStatus(state="unavailable", error="not_ready")
            if self.status.state == "unavailable":
                self._set("disconnected")
        if self._source and self._source.registration.binding != await asyncio.to_thread(
            self.workspace.binding
        ):
            async with self.lock:
                if self._source and self._source.registration.binding != await asyncio.to_thread(
                    self.workspace.binding
                ):
                    await self._stop()
                    self._set("error", "not_ready")
        token = self._token
        if token and self.status.state == "connected" and time.monotonic() >= self._agents_at:
            self._agents_at = time.monotonic() + 15
            agents = await connected_agents(token)
            if self._token == token and self.status.state == "connected":
                self.status = self.status.model_copy(update={"agents": agents})
        return self.status

    async def perform(
        self, action: Action, confirmation_id: str | None = None
    ) -> ConnectedAIStatus:
        async with self.lock:
            try:
                saved = await asyncio.to_thread(self.workspace.registration)
                if action == "disconnect":
                    await self._disconnect(saved)
                elif action == "cancel" and self.status.state == "awaiting_approval":
                    await self._stop()
                    self._set("disconnected")
                elif saved is not None and saved.mode != "revoking":
                    if action == "pause":
                        await self._stop()
                        await asyncio.to_thread(self.workspace.save, replace(saved, mode="paused"))
                        self._set("paused")
                    elif action in {"resume", "connect"} and self._token is None:
                        await self._restore(saved)
                elif (
                    action == "connect"
                    and saved is None
                    and self.status.state != "awaiting_approval"
                ):
                    await self._request(confirmation_id)
            except CredentialStoreError:
                self._set("error", "credential_store_unavailable")
            except device.DeviceFlowError:
                self._set("error", "gateway_unavailable")
            return self.status

    async def _request(self, confirmation_id: str | None) -> None:
        selected = await asyncio.to_thread(
            self.workspace.selection, enrolling=True, verify_credentials=self.workspace.managed
        )
        if not selected:
            self._set("unavailable", "not_ready")
            return
        if selected.confirmation_id != confirmation_id:
            self._set("disconnected")
            return
        code = await device.request_code(
            GATEWAY, name="Trading Max on Mac", app=APP, client_id=CLIENT
        )
        self.status = ConnectedAIStatus(
            state="awaiting_approval",
            user_code=code.user_code,
            verification_url=code.verification_uri_complete,
        )
        self._poll = asyncio.create_task(self._finish(code, selected.binding))

    async def _finish(self, code: device.DeviceCode, binding: str) -> None:
        try:
            result = await device.poll_for_credential(GATEWAY, code, client_id=CLIENT)
            async with self.lock:
                if self._poll is not asyncio.current_task():
                    return
                if binding != await asyncio.to_thread(
                    self.workspace.binding, verify_credentials=True
                ):
                    self._set("unavailable", "not_ready")
                    with suppress(device.DeviceFlowError):
                        await device.unlink(GATEWAY, result.access_token)
                    return
                reference = "connected-ai:" + digest(binding, result.machine_id)
                saved = Registration(binding, reference, "enabled")
                try:
                    await asyncio.to_thread(self.credentials.put, reference, result.access_token)
                    await asyncio.to_thread(self.workspace.save, saved)
                except Exception:
                    self._set("error", "credential_store_unavailable")
                    with suppress(device.DeviceFlowError):
                        await device.unlink(GATEWAY, result.access_token)
                    with suppress(CredentialStoreError):
                        await asyncio.to_thread(self.credentials.delete, reference)
                    return
                self._launch(saved, result.access_token)
        except device.DeviceFlowDenied:
            self._set("error", "denied")
        except device.DeviceFlowExpired:
            self._set("error", "expired")
        except Exception:
            self._set("error", "gateway_unavailable")

    async def _restore(self, saved: Registration) -> None:
        if saved.binding != await asyncio.to_thread(
            self.workspace.binding, verify_credentials=True
        ):
            self._set("error", "not_ready")
            return
        token = await asyncio.to_thread(self.credentials.get, saved.reference)
        if not token:
            await asyncio.to_thread(self.workspace.forget, saved.reference)
            self._set("revoked")
            return
        if saved.mode != "enabled":
            saved = replace(saved, mode="enabled")
            await asyncio.to_thread(self.workspace.save, saved)
        self._launch(saved, token)

    def _launch(self, saved: Registration, token: str) -> None:
        source = PublishedFacts(self.app, saved)
        self._source = source
        self._token = token
        self._set("connecting")
        link = MachineLink(
            device.link_url(GATEWAY),
            lambda: token,
            source,
            APP,
            close_timeout=0.3,
            on_status=self._link_status,
        )
        self._session = asyncio.create_task(self._run(link, saved, source))

    def _link_status(self, status: LinkStatus) -> None:
        if self._session is not asyncio.current_task():
            return
        if status.state == LinkState.CONNECTING and self.status.state == "reconnecting":
            return
        if (
            status.state in {LinkState.CONNECTED, LinkState.RECONNECTING}
            and self.status.state != status.state.value
        ):
            self._set(status.state.value)

    async def _run(self, link: MachineLink, saved: Registration, source: PublishedFacts) -> None:
        try:
            terminal = await link.run()
            async with self.lock:
                if self._session is not asyncio.current_task():
                    return
                self._token = None
                self._source = None
                if terminal == LinkState.REVOKED:
                    await asyncio.to_thread(self.workspace.forget, saved.reference)
                    with suppress(CredentialStoreError):
                        await asyncio.to_thread(self.credentials.delete, saved.reference)
                if terminal in {LinkState.REVOKED, LinkState.REPLACED, LinkState.OUTDATED}:
                    self._set(terminal.value)
                else:
                    self._set("error", "gateway_unavailable")
        except Exception:
            self._token = None
            self._source = None
            self._set("error", "gateway_unavailable")
        finally:
            source.close()

    async def _disconnect(self, saved: Registration | None) -> None:
        await self._stop()
        if saved is not None:
            await asyncio.to_thread(self.workspace.save, replace(saved, mode="revoking"))
            self._set("error", "revocation_pending")
            token = await asyncio.to_thread(self.credentials.get, saved.reference)
            if token:
                try:
                    async with asyncio.timeout(5):
                        await device.unlink(GATEWAY, token)
                except (TimeoutError, device.DeviceFlowError):
                    return
                await asyncio.to_thread(self.credentials.delete, saved.reference)
            await asyncio.to_thread(self.workspace.forget, saved.reference)
        self._set("disconnected")
