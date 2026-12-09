"""Real FastAPI + SQLite + synthetic snapshot harness for MaxAI integration tests."""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.profiles import ModelProfile
from trading_max_api.agent.cache import TurnSnapshotCache, turn_cache
from trading_max_api.agent.deps import ALL_ACCOUNT_SCOPES, AccountScope
from trading_max_api.agent.runtime import ChatRouteCapability, run_settings
from trading_max_api.agent.service import AssistantUnavailable, BoundModel, ChatFormat
from trading_max_api.app import _ASSISTANT_REFUSAL_STATUS, create_app
from trading_max_api.assistant_settings import ASSISTANT_CONSENT_REVISION
from trading_max_api.config import Settings
from trading_max_api.credentials import InMemoryCredentialStore, secret_fingerprint
from trading_max_api.llm_routing import AssistantTier, ChatRoute, LLMRoute
from trading_max_api.models import AssistantPreferencesUpdate
from trading_max_api.provider_runtime import ProviderRuntimeError, resolve_assistant_connection
from trading_max_api.settings import SettingsRepository

from tools.assistant_eval_fixture import (
    PUBLISHED_AT,
    EvalWorkspace,
    WorkspaceProfile,
    build_workspace_for_profile,
)

from .openai_stub import LocalOpenAIStub
from .scripted_model import ScriptedModel
from .sse import CompletedTurn, LiveSSEStream

SYNTHETIC_API_TOKEN = "synthetic-token"
SYNTHETIC_PROVIDER_KEY = "synthetic-secret"
SYNTHETIC_LOCAL_MODEL = "synthetic-local-model"
AUTH_HEADERS = {"Authorization": f"Bearer {SYNTHETIC_API_TOKEN}"}


class _TestUvicornServer(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def _bind_loopback_socket() -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(64)
    port = int(sock.getsockname()[1])
    return sock, port


def user_turn_payload(
    conversation_id: str,
    text: str,
    *,
    message_id: str = "u1",
    context: dict[str, Any] | None = None,
    extra_messages: list[dict[str, Any]] | None = None,
    route_id: str | None = None,
    reasoning: str | None = None,
    trigger: str = "submit-message",
    target_message_id: str | None = None,
) -> dict[str, Any]:
    """Build a Vercel AI SDK v7 submit-message payload."""
    messages = list(extra_messages or [])
    messages.append(
        {
            "id": message_id,
            "role": "user",
            "parts": [{"type": "text", "text": text}],
        }
    )
    payload: dict[str, Any] = {
        "trigger": trigger,
        "id": conversation_id,
        "messages": messages,
    }
    if context is not None:
        payload["context"] = context
    if route_id is not None:
        payload["routeId"] = route_id
    if reasoning is not None:
        payload["reasoning"] = reasoning
    if target_message_id is not None:
        payload["messageId"] = target_message_id
    return payload


def _configure_local_assistant_connection(
    repo: SettingsRepository,
    credentials: InMemoryCredentialStore,
    *,
    base_url: str,
    model: str = SYNTHETIC_LOCAL_MODEL,
    enabled: bool = True,
    consent_revision: int | None = ASSISTANT_CONSENT_REVISION,
) -> None:
    credentials.put("lmstudio:default", SYNTHETIC_PROVIDER_KEY)
    repo.save_integration(
        provider="lmstudio",
        profile=None,
        enabled=True,
        model=model,
        base_url=base_url,
        credential_fingerprint=secret_fingerprint(SYNTHETIC_PROVIDER_KEY),
        test_status="succeeded",
    )
    valid_consent = consent_revision == ASSISTANT_CONSENT_REVISION
    repo.save_assistant_preferences(
        AssistantPreferencesUpdate(
            enabled=enabled and valid_consent,
            visible=True,
            route=f"lmstudio/{model}",
            accepted_consent_revision=ASSISTANT_CONSENT_REVISION
            if consent_revision is not None
            else None,
            background_briefs_enabled=False,
            expected_consent_destination=base_url if consent_revision is not None else None,
        )
    )
    if enabled and consent_revision is not None and not valid_consent:
        with repo.database.transaction(immediate=True) as connection:
            connection.execute(
                "UPDATE assistant_preferences SET enabled = 1, accepted_consent_revision = ? "
                "WHERE preference_id = 'local'",
                (consent_revision,),
            )


class _WindowedModel(WrapperModel):
    def __init__(self, wrapped: Any, context_window: int) -> None:
        super().__init__(wrapped)
        self._context_window = context_window

    @property
    def profile(self) -> ModelProfile:  # type: ignore[override]
        return {**self.wrapped.profile, "context_window": self._context_window}

    @property
    def context_window(self) -> int:
        return self._context_window


class MaxAIHarness:
    """In-loop real FastAPI + SQLite + synthetic snapshot harness for Layer 1 & Layer 2."""

    def __init__(
        self,
        data_root: Path,
        *,
        scripted_model: ScriptedModel | None = None,
        local_stub: LocalOpenAIStub | None = None,
        model_context_window: int | None = None,
        profile: WorkspaceProfile = "default",
        allowed_scopes: frozenset[AccountScope] = ALL_ACCOUNT_SCOPES,
        workspace: EvalWorkspace | None = None,
        enabled: bool = True,
        consent_revision: int | None = ASSISTANT_CONSENT_REVISION,
        captured_at: datetime = PUBLISHED_AT,
        asgi_wrapper: Callable[[Any], Any] | None = None,
    ) -> None:
        if (scripted_model is None) == (local_stub is None):
            raise ValueError(
                "Provide exactly one of scripted_model (Layer 1) or local_stub (Layer 2)"
            )
        self.data_root = data_root
        self.scripted_model = scripted_model
        self.local_stub = local_stub
        self.model_context_window = model_context_window
        self.profile = profile
        self.allowed_scopes = allowed_scopes
        self.workspace = workspace or build_workspace_for_profile(data_root, profile)
        self.credentials = InMemoryCredentialStore()
        self.turn_caches: list[TurnSnapshotCache] = []
        self._enabled = enabled
        self._consent_revision = consent_revision
        self._captured_at = captured_at
        self._asgi_wrapper = asgi_wrapper
        self._started_stub = False
        self._app: FastAPI | None = None
        self._server: _TestUvicornServer | None = None
        self._serve_task: asyncio.Task[None] | None = None
        self._socket: socket.socket | None = None
        self._port: int | None = None
        self._client: httpx.AsyncClient | None = None

    @property
    def app(self) -> FastAPI:
        if self._app is None:
            raise RuntimeError("MaxAIHarness has not been started")
        return self._app

    @property
    def base_url(self) -> str:
        if self._port is None:
            raise RuntimeError("MaxAIHarness has not been started")
        return f"http://127.0.0.1:{self._port}"

    def _build_app(self) -> FastAPI:
        settings = Settings(
            data_root=self.data_root,
            api_token=SYNTHETIC_API_TOKEN,
            diagnostics_enabled=False,
            embedded_worker=False,
            nightly_enabled=False,
            intraday_enabled=False,
            alert_monitor_enabled=False,
            sector_monitor_enabled=False,
            llm_analysis_enabled=False,
        )
        app = create_app(settings, credential_store=self.credentials)
        repo: SettingsRepository = app.state.settings_repository
        base_url = (
            self.local_stub.base_url if self.local_stub is not None else "http://127.0.0.1:1234/v1"
        )
        _configure_local_assistant_connection(
            repo,
            self.credentials,
            base_url=base_url,
            enabled=self._enabled,
            consent_revision=self._consent_revision,
        )

        production_deps_for_run = app.state.assistant.deps_for_run
        allowed_scopes = self.allowed_scopes
        captured_at = self._captured_at
        turn_caches = self.turn_caches

        def deps_for_run(page_hint: str | None, timezone: str | None) -> Any:
            deps = production_deps_for_run(page_hint, timezone)
            overrides: dict[str, Any] = {"captured_at": captured_at}
            if allowed_scopes != ALL_ACCOUNT_SCOPES:
                overrides["allowed_scopes"] = frozenset(allowed_scopes)
            deps = replace(deps, **overrides)
            cache = turn_cache(deps.store)
            if cache is not None:
                turn_caches.append(cache)
            return deps

        app.state.assistant.deps_for_run = deps_for_run
        app.state.assistant.clock = lambda: captured_at

        if self.scripted_model is not None:
            scripted = self.scripted_model
            shutdown_event = app.state.shutdown_event

            async def bind_scripted_model(
                target: AssistantTier | ChatRoute, *, background: bool = False
            ) -> BoundModel:
                chat_route = target if isinstance(target, ChatRoute) else None
                explicit = chat_route is not None and chat_route.route_id is not None
                tier: AssistantTier = "complex" if chat_route is not None else target
                try:
                    connection = await asyncio.to_thread(
                        resolve_assistant_connection,
                        settings,
                        repo,
                        self.credentials,
                        chat_route=chat_route,
                        tier=tier,
                        background=background,
                        stop=shutdown_event,
                    )
                except ProviderRuntimeError as exc:
                    status = (
                        503
                        if exc.code == "credential_store_unavailable"
                        else 422
                        if explicit
                        else _ASSISTANT_REFUSAL_STATUS.get(exc.code, 409)
                    )
                    raise AssistantUnavailable(exc.code, status) from None
                return BoundModel(
                    scripted.as_function_model(),
                    run_settings(connection.reasoning),
                    connection.cancellation_token,
                    capabilities=()
                    if background
                    else (
                        ChatRouteCapability(
                            LLMRoute(connection.provider, connection.model),
                            connection.reasoning,
                        ),
                    ),
                )

            app.state.assistant.bind_model = bind_scripted_model
        elif self.model_context_window is not None:
            production_bind = app.state.assistant.bind_model
            window = self.model_context_window

            async def bind_windowed_model(tier: AssistantTier) -> BoundModel:
                bound = await production_bind(tier)
                return replace(bound, model=_WindowedModel(bound.model, window))

            app.state.assistant.bind_model = bind_windowed_model

        return app

    async def start(self) -> None:
        try:
            if self.local_stub is not None and self.local_stub._server is None:
                await self.local_stub.start()
                self._started_stub = True
            self._app = self._build_app()
            self._socket, self._port = _bind_loopback_socket()
            asgi_app: Any = (
                self._asgi_wrapper(self._app) if self._asgi_wrapper is not None else self._app
            )
            config = uvicorn.Config(
                asgi_app,
                log_level="warning",
                access_log=False,
            )
            self._server = _TestUvicornServer(config)
            self._serve_task = asyncio.create_task(self._server.serve(sockets=[self._socket]))
            deadline = asyncio.get_running_loop().time() + 10.0
            while not self._server.started:
                if self._serve_task.done():
                    self._serve_task.result()
                    raise RuntimeError("Uvicorn server stopped before startup completed")
                if asyncio.get_running_loop().time() > deadline:
                    raise TimeoutError("Timed out starting in-loop uvicorn server")
                await asyncio.sleep(0.005)
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                trust_env=False,
                timeout=httpx.Timeout(15.0),
            )
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        try:
            if self._client is not None:
                client = self._client
                self._client = None
                await client.aclose()
        finally:
            try:
                if self._server is not None:
                    self._server.should_exit = True
                if self._serve_task is not None:
                    task = self._serve_task
                    self._serve_task = None
                    try:
                        await asyncio.wait_for(task, timeout=10.0)
                    except TimeoutError:
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await task
                    except asyncio.CancelledError:
                        pass
            finally:
                try:
                    if self._socket is not None:
                        sock = self._socket
                        self._socket = None
                        sock.close()
                finally:
                    try:
                        if self._started_stub and self.local_stub is not None:
                            self._started_stub = False
                            await self.local_stub.close()
                    finally:
                        self._server = None
                        self._app = None
                        self._port = None

    async def __aenter__(self) -> MaxAIHarness:
        await self.start()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    @contextlib.asynccontextmanager
    async def open_chat_stream(
        self,
        conversation_id: str,
        prompt: str,
        *,
        message_id: str = "u1",
        context: dict[str, Any] | None = None,
        response_format: ChatFormat | None = None,
        headers: dict[str, str] | None = AUTH_HEADERS,
        extra_messages: list[dict[str, Any]] | None = None,
        route_id: str | None = None,
        reasoning: str | None = None,
        trigger: str = "submit-message",
        target_message_id: str | None = None,
    ) -> AsyncIterator[LiveSSEStream]:
        if self._client is None:
            raise RuntimeError("MaxAIHarness has not been started")
        params = {"format": response_format} if response_format is not None else None
        payload = user_turn_payload(
            conversation_id,
            prompt,
            message_id=message_id,
            context=context,
            extra_messages=extra_messages,
            route_id=route_id,
            reasoning=reasoning,
            trigger=trigger,
            target_message_id=target_message_id,
        )
        async with self._client.stream(
            "POST",
            "/v1/assistant/chat",
            params=params,
            headers=headers or {},
            json=payload,
        ) as response:
            stream = LiveSSEStream(response)
            try:
                yield stream
            finally:
                await stream.close()

    async def chat(
        self,
        conversation_id: str,
        prompt: str,
        *,
        message_id: str = "u1",
        context: dict[str, Any] | None = None,
        response_format: ChatFormat | None = None,
        headers: dict[str, str] | None = AUTH_HEADERS,
        extra_messages: list[dict[str, Any]] | None = None,
        wait_seconds: float = 10.0,
        route_id: str | None = None,
        reasoning: str | None = None,
        trigger: str = "submit-message",
        target_message_id: str | None = None,
    ) -> CompletedTurn:
        async with self.open_chat_stream(
            conversation_id,
            prompt,
            message_id=message_id,
            context=context,
            response_format=response_format,
            headers=headers,
            extra_messages=extra_messages,
            route_id=route_id,
            reasoning=reasoning,
            trigger=trigger,
            target_message_id=target_message_id,
        ) as stream:
            raw_body = b""
            assert stream.response is not None
            if stream.response.status_code == 200:
                await stream.drain(wait_seconds=wait_seconds)
            else:
                raw_body = await stream.response.aread()
            return CompletedTurn(
                status_code=stream.response.status_code,
                headers=dict(stream.response.headers),
                events=list(stream.events),
                saw_done=stream.saw_done,
                done_event_index=stream.done_event_index,
                body=raw_body,
            )

    async def get_conversation(self, conversation_id: str) -> httpx.Response:
        if self._client is None:
            raise RuntimeError("MaxAIHarness has not been started")
        return await self._client.get(f"/v1/assistant/conversations/{conversation_id}")

    async def list_conversations(self) -> httpx.Response:
        if self._client is None:
            raise RuntimeError("MaxAIHarness has not been started")
        return await self._client.get("/v1/assistant/conversations")

    async def delete_conversation(
        self, conversation_id: str, *, headers: dict[str, str] | None = AUTH_HEADERS
    ) -> httpx.Response:
        if self._client is None:
            raise RuntimeError("MaxAIHarness has not been started")
        return await self._client.delete(
            f"/v1/assistant/conversations/{conversation_id}",
            headers=headers or {},
        )

    async def status(self) -> httpx.Response:
        if self._client is None:
            raise RuntimeError("MaxAIHarness has not been started")
        return await self._client.get("/v1/assistant/status")

    async def wait_until_idle(self, *, wait_seconds: float = 5.0) -> None:
        deadline = asyncio.get_running_loop().time() + wait_seconds
        while self.app.state.assistant._active:
            if asyncio.get_running_loop().time() > deadline:
                raise TimeoutError(
                    f"Assistant active runs did not drain: {self.app.state.assistant._active!r}"
                )
            await asyncio.sleep(0.01)

    async def wait_until_requests_drained(self, *, wait_seconds: float = 5.0) -> None:
        if self._server is None:
            raise RuntimeError("MaxAIHarness has not been started")
        deadline = asyncio.get_running_loop().time() + wait_seconds
        while self._server.server_state.tasks:
            if asyncio.get_running_loop().time() > deadline:
                raise TimeoutError(
                    f"Uvicorn request tasks did not drain: {len(self._server.server_state.tasks)}"
                )
            await asyncio.sleep(0.01)

    @contextlib.asynccontextmanager
    async def reopened_app(self) -> AsyncIterator[MaxAIHarness]:
        """Start a fresh create_app instance over the same data_root and SQLite database."""
        reopened = MaxAIHarness(
            self.data_root,
            scripted_model=self.scripted_model,
            local_stub=self.local_stub,
            model_context_window=self.model_context_window,
            profile=self.profile,
            allowed_scopes=self.allowed_scopes,
            workspace=self.workspace,
            enabled=self._enabled,
            consent_revision=self._consent_revision,
            captured_at=self._captured_at,
        )
        async with reopened:
            yield reopened
