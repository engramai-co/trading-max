"""Device login sessions and native credential persistence for Codex OAuth."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anyio
import httpx2
from pydantic_ai.exceptions import UserError
from pydantic_ai.providers.openai_codex import (
    OpenAICodexCredentials,
    OpenAICodexCredentialSource,
    OpenAICodexDeviceOAuthFlow,
)
from trading_max.llm import ProviderError
from trading_max.llm.model import TimedCodexCredentials, _base_transport, codex_access_account_id
from trading_max.synthesis.providers.model import ModelProvider

from .credentials import CredentialStore, CredentialStoreError, secret_fingerprint
from .llm_routing import provider_spec
from .models import OAuthLoginStatus
from .settings import SettingsRepository

PROVIDER = "openai-codex"
REFERENCE = "openai-codex:default"
ALTERNATE_REFERENCE = "openai-codex:alternate"
LOGGER = logging.getLogger(__name__)
_DEVICE_LOGIN_SECONDS = 15 * 60
_DEVICE_VERIFICATION_URI = "https://auth.openai.com/codex/device"
_CODEX_GRANT_URL = "https://auth.openai.com/oauth/token"


def _credential(value: object) -> dict:
    if not isinstance(value, dict) or value.get("type") != "oauth":
        raise ValueError("invalid OAuth credential")
    if any(
        not isinstance(value.get(k), str) or not value[k]
        for k in ("access", "refresh", "accountId")
    ):
        raise ValueError("invalid OAuth credential")
    if not isinstance(value.get("expires"), (float, int)) or not math.isfinite(value["expires"]):
        raise ValueError("invalid OAuth expiry")
    return value


@contextmanager
def _credential_lock_file(path: Path):
    """Open the shared lock file; it contains no credentials."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise CredentialStoreError("invalid credential lock")
    with path.open("a+b") as handle:
        path.chmod(0o600)
        if os.name == "nt":
            handle.write(b"\0")
            handle.flush()
        yield handle


def _try_credential_lock(handle) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


@contextmanager
def _credential_lock(path: Path, stop: threading.Event | None = None, *, wait: bool = True):
    """Serialize synchronous sign-in or disconnect with model refresh."""
    with _credential_lock_file(path) as handle:
        deadline = time.monotonic() + 60
        while not _try_credential_lock(handle):
            if not wait or time.monotonic() >= deadline:
                raise CredentialStoreError("credential store busy")
            if stop is None:
                time.sleep(0.05)
            elif stop.wait(0.05):
                raise InterruptedError("OAuth login cancelled")
        if stop is not None and stop.is_set():
            raise InterruptedError("OAuth login cancelled")
        yield


@asynccontextmanager
async def _async_credential_lock(path: Path):
    with _credential_lock_file(path) as handle:
        with anyio.fail_after(60):
            while not _try_credential_lock(handle):  # noqa: ASYNC110
                await anyio.sleep(0.05)
        yield


def _read_selected_credential(
    credentials: CredentialStore, select_reference: Callable[[], str | None]
) -> str | None:
    reference = select_reference()
    return credentials.get(reference) if reference is not None else None


class _KeychainCodexCredentialSource(OpenAICodexCredentialSource):
    def __init__(
        self,
        credentials: CredentialStore,
        lock_path: Path,
        select_reference: Callable[[], str | None],
        *,
        allow_refresh: bool,
    ):
        self._store = credentials
        self._lock_path = lock_path
        self._select_reference = select_reference
        self._allow_refresh = allow_refresh
        self._refresh_reference: ContextVar[str | None] = ContextVar(
            "oauth_refresh_reference", default=None
        )

    def _selected_reference(self) -> str:
        reference = self._select_reference()
        if reference is None:
            raise ProviderError(provider=PROVIDER, code="provider_not_configured")
        return reference

    async def load(self) -> OpenAICodexCredentials:
        try:
            if (reference := self._refresh_reference.get()) is not None:
                stored = await anyio.to_thread.run_sync(self._store.get, reference)
            else:
                async with _async_credential_lock(self._lock_path):
                    stored = await anyio.to_thread.run_sync(
                        _read_selected_credential, self._store, self._select_reference
                    )
            if not stored:
                raise ProviderError(provider=PROVIDER, code="provider_not_configured")
            value = _credential(json.loads(stored))
            return TimedCodexCredentials(
                access_token=value["access"],
                refresh_token=value["refresh"],
                account_id=value["accountId"],
                expires_ms=float(value["expires"]),
            )
        except (CredentialStoreError, OSError, KeyError, TypeError, ValueError, sqlite3.Error):
            raise ProviderError(provider=PROVIDER, code="provider_auth_failed") from None

    async def save(self, credentials: OpenAICodexCredentials) -> None:
        reference = self._refresh_reference.get()
        if reference is None or not isinstance(credentials, TimedCodexCredentials):
            raise ProviderError(provider=PROVIDER, code="provider_auth_failed")
        value = {
            "type": "oauth",
            "access": credentials.access_token,
            "refresh": credentials.refresh_token,
            "accountId": credentials.account_id,
            "expires": round(credentials.expires_ms),
        }
        await anyio.to_thread.run_sync(self._store.put, reference, json.dumps(value))

    @asynccontextmanager
    async def refresh_lock(self):
        if not self._allow_refresh:
            raise ProviderError(provider=PROVIDER, code="provider_auth_failed")
        try:
            async with _async_credential_lock(self._lock_path):
                reference = await anyio.to_thread.run_sync(self._selected_reference)
                token = self._refresh_reference.set(reference)
                try:
                    with anyio.CancelScope(shield=True), anyio.fail_after(25):
                        yield
                finally:
                    self._refresh_reference.reset(token)
        except (CredentialStoreError, OSError, sqlite3.Error):
            raise ProviderError(provider=PROVIDER, code="provider_auth_failed") from None


class OAuthCredentialVault:
    def __init__(self, root: Path, credentials: CredentialStore):
        self.credentials = credentials
        self.lock_path = root / ".openai-oauth.lock"

    def read_selected(
        self,
        select_reference: Callable[[], str | None] | None,
        *,
        stop: threading.Event | None = None,
        wait: bool = True,
    ) -> str | None:
        """Check the credential selected by SQLite while login publication is excluded."""
        try:
            with _credential_lock(self.lock_path, stop, wait=wait):
                return _read_selected_credential(
                    self.credentials, select_reference or (lambda: REFERENCE)
                )
        except OSError:
            raise CredentialStoreError("OAuth credential store is unavailable") from None

    def credential_source(
        self,
        select_reference: Callable[[], str | None] | None = None,
        *,
        allow_refresh: bool = True,
    ) -> OpenAICodexCredentialSource:
        """Return an explicit, lazy credential source for a new model instance."""
        return _KeychainCodexCredentialSource(
            self.credentials,
            self.lock_path,
            select_reference or (lambda: REFERENCE),
            allow_refresh=allow_refresh,
        )

    def provider(
        self, model: str, *, select_reference: Callable[[], str | None] | None = None
    ) -> ModelProvider:
        return ModelProvider(
            api_key=None,
            model=model,
            provider_name=PROVIDER,
            base_url=provider_spec(PROVIDER).base_url,
            codex_credentials=self.credential_source(select_reference),
        )

    def _clear_unselected(self, selected: str | None, stop: threading.Event | None) -> None:
        for reference in (REFERENCE, ALTERNATE_REFERENCE):
            if stop is not None and stop.is_set():
                raise InterruptedError("OAuth login cancelled")
            if reference != selected and self.credentials.get(reference) is not None:
                self.credentials.delete(reference)
                if self.credentials.get(reference) is not None:
                    raise CredentialStoreError("unused OAuth credentials could not be removed")

    def clean_orphans(self, preferences: SettingsRepository, stop: threading.Event) -> None:
        try:
            with _credential_lock(self.lock_path, stop):
                selected = preferences.selected_credential_reference(PROVIDER)
                self._clear_unselected(selected, stop)
        except InterruptedError:
            pass
        except (CredentialStoreError, OSError, sqlite3.Error):
            LOGGER.warning("Unused OAuth credentials could not be removed")

    def save(
        self,
        credential: dict,
        preferences: SettingsRepository,
        model: str,
        default: bool,
        *,
        stop: threading.Event | None = None,
        actor: str = "local",
        publish: AbstractContextManager[None] | None = None,
    ):
        encoded = json.dumps(_credential(credential))
        with _credential_lock(self.lock_path, stop):
            previous = preferences.selected_credential_reference(PROVIDER)
            self._clear_unselected(previous, stop)
            reference = ALTERNATE_REFERENCE if previous == REFERENCE else REFERENCE
            if stop is not None and stop.is_set():
                raise InterruptedError("OAuth login cancelled")
            self.credentials.put(reference, encoded)
            preferences.save_integration(
                actor=actor,
                provider=PROVIDER,
                profile=None,
                enabled=True,
                model=model,
                base_url=provider_spec(PROVIDER).base_url,
                credential_fingerprint=secret_fingerprint(encoded),
                test_status="succeeded",
                use_as_default=default,
                stop=stop,
                credential_ref=reference,
                publish=publish,
                durable=True,
            )
            try:
                self._clear_unselected(reference, stop)
            except InterruptedError:
                pass
            except (CredentialStoreError, OSError):
                LOGGER.warning("Unused OAuth credentials could not be removed")

    def delete(self, preferences: SettingsRepository, *, actor: str = "local"):
        with _credential_lock(self.lock_path):
            preferences.remove_integration(provider=PROVIDER, profile=None, actor=actor)
            self._clear_unselected(None, None)


class _DeviceLoginTransport(httpx2.AsyncBaseTransport):
    def __init__(self):
        self._transport = _base_transport()
        self.expires_ms: int | None = None

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        response = await self._transport.handle_async_request(request)
        if request.url != _CODEX_GRANT_URL or response.status_code != 200:
            return response
        try:
            data = json.loads(await response.aread())
            ttl = data["expires_in"]
            account_id = codex_access_account_id(data["access_token"])
            if not isinstance(ttl, (int, float)) or not math.isfinite(ttl) or not account_id:
                raise ValueError("invalid token metadata")
            self.expires_ms = int(time.time() * 1000 + ttl * 1000)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            raise ProviderError(provider=PROVIDER, code="provider_auth_failed") from None
        return httpx2.Response(200, json={**data, "account_id": account_id})

    async def aclose(self) -> None:
        await self._transport.aclose()


@dataclass
class _OAuthWorker:
    thread: threading.Thread
    stop: threading.Event
    cancel_login: Callable[[], None] | None = None

    def cancel(self) -> None:
        self.stop.set()
        if self.cancel_login is not None:
            self.cancel_login()


class OAuthLoginManager:
    """One bounded, cancellable device login. Never expose OAuth tokens to HTTP."""

    def __init__(self, vault: OAuthCredentialVault, preferences: SettingsRepository):
        self.vault, self.preferences = vault, preferences
        self._lock = threading.RLock()
        self._workers_lock = threading.Lock()
        self._workers: dict[str | None, _OAuthWorker] = {}
        self._session: OAuthLoginStatus | None = None
        self._disconnecting = False
        self._stopping = threading.Event()
        self._shutdown_deadline = math.inf

    def start(self, model: str, use_as_default: bool, *, actor: str = "local") -> OAuthLoginStatus:
        with self._lock:
            if self._disconnecting:
                raise RuntimeError("OAuth disconnect is in progress")
            if self._session and self._session.state in {"starting", "pending"}:
                self.cancel(self._session.session_id)
            with self._workers_lock:
                if self._stopping.is_set():
                    raise RuntimeError("OAuth login is shutting down")
                self._workers = {
                    key: worker for key, worker in self._workers.items() if worker.thread.is_alive()
                }
                self._session = OAuthLoginStatus(
                    session_id=secrets.token_urlsafe(24),
                    state="starting",
                    expires_at=datetime.now(UTC) + timedelta(seconds=_DEVICE_LOGIN_SECONDS),
                )
                session_id = self._session.session_id
                stop = threading.Event()
                thread = threading.Thread(
                    target=self._run,
                    args=(
                        session_id,
                        model,
                        use_as_default,
                        actor,
                        stop,
                        time.monotonic() + _DEVICE_LOGIN_SECONDS,
                    ),
                    name="trading-max-oauth",
                    daemon=True,
                )
                self._workers[session_id] = _OAuthWorker(thread, stop)
                thread.start()
            self.preferences.record_change("chatgpt_login_started")
            return self._session.model_copy()

    def start_cleanup(self) -> None:
        if not self.vault.lock_path.is_file():
            return
        with self._workers_lock:
            if self._stopping.is_set() or None in self._workers:
                return
            thread = threading.Thread(
                target=self.vault.clean_orphans,
                args=(self.preferences, self._stopping),
                name="trading-max-oauth-cleanup",
                daemon=True,
            )
            self._workers[None] = _OAuthWorker(thread, self._stopping)
            thread.start()

    def status(self, session_id: str) -> OAuthLoginStatus:
        with self._lock:
            if not self._session or self._session.session_id != session_id:
                raise KeyError("oauth_session_not_found")
            return self._session.model_copy()

    def _finish(self, session_id: str, state: str, error: str | None = None):
        if self._session and self._session.session_id == session_id:
            self._session = self._session.model_copy(
                update={
                    "state": state,
                    "error_code": error,
                    "user_code": None,
                    "verification_url": None,
                }
            )

    def cancel(self, session_id: str):
        with self._lock:
            current = self.status(session_id)
            if current.state not in {"starting", "pending"}:
                return
            self._finish(session_id, "cancelled")
            with self._workers_lock:
                worker = self._workers.get(session_id)
                if worker is not None:
                    worker.cancel()

    def disconnect(self, *, actor: str = "local"):
        with self._lock:
            if self._disconnecting:
                raise CredentialStoreError("OAuth disconnect is in progress")
            if self._session:
                self.cancel(self._session.session_id)
            self._disconnecting = True
        try:
            self.vault.delete(self.preferences, actor=actor)
        finally:
            with self._lock:
                self._disconnecting = False

    @contextmanager
    def _publish(self, session_id: str, stop: threading.Event):
        with self._lock:
            if stop.is_set():
                raise InterruptedError("OAuth login cancelled")
            yield
            self._finish(session_id, "connected")

    def request_stop(self, *, deadline: float) -> None:
        with self._workers_lock:
            self._shutdown_deadline = min(self._shutdown_deadline, deadline)
            if self._stopping.is_set():
                return
            self._stopping.set()
            for worker in self._workers.values():
                worker.cancel()

    def close(self, *, deadline: float) -> bool:
        self.request_stop(deadline=deadline)
        if self._lock.acquire(blocking=False):
            try:
                if self._session and self._session.state in {"starting", "pending"}:
                    self._finish(self._session.session_id, "cancelled")
            finally:
                self._lock.release()
        with self._workers_lock:
            workers = list(self._workers.values())

        for worker in workers:
            worker.thread.join(timeout=max(0.0, self._shutdown_deadline - time.monotonic()))
        if all(not worker.thread.is_alive() for worker in workers):
            return True
        LOGGER.warning("OAuth login cleanup exceeded the shutdown deadline")
        return False

    async def _login(self, session_id: str, stop: threading.Event, deadline: float) -> dict:
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        with self._workers_lock:
            if stop.is_set():
                raise InterruptedError("OAuth login cancelled")
            self._workers[session_id].cancel_login = lambda: loop.call_soon_threadsafe(task.cancel)
        try:
            transport = _DeviceLoginTransport()
            async with (
                asyncio.timeout(max(0.0, deadline - time.monotonic())),
                httpx2.AsyncClient(
                    transport=transport,
                    timeout=httpx2.Timeout(30, connect=5),
                    follow_redirects=False,
                    trust_env=False,
                ) as client,
            ):
                flow = OpenAICodexDeviceOAuthFlow(http_client=client)
                challenge = await flow.start()
                if challenge.verification_uri != _DEVICE_VERIFICATION_URI:
                    raise ValueError("invalid verification URL")
                if not 1 <= len(challenge.user_code) <= 64:
                    raise ValueError("invalid device code")
                with self._lock:
                    if stop.is_set():
                        raise InterruptedError("OAuth login cancelled")
                    current = self.status(session_id)
                    self._session = current.model_copy(
                        update={
                            "state": "pending",
                            "user_code": challenge.user_code,
                            "verification_url": challenge.verification_uri,
                            "expires_at": min(
                                current.expires_at, challenge.expires_at or current.expires_at
                            ),
                        }
                    )
                try:
                    credentials = await flow.wait_for_authorization()
                except UserError as exc:
                    if str(exc).startswith("The OpenAI Codex device code expired"):
                        raise TimeoutError from None
                    raise
            return {
                "type": "oauth",
                "access": credentials.access_token,
                "refresh": credentials.refresh_token,
                "expires": transport.expires_ms,
                "accountId": credentials.account_id,
            }
        finally:
            with self._workers_lock:
                self._workers[session_id].cancel_login = None

    def _run(
        self,
        session_id: str,
        model: str,
        default: bool,
        actor: str,
        stop: threading.Event,
        deadline: float,
    ):
        try:
            credential = asyncio.run(self._login(session_id, stop, deadline))
            self.vault.save(
                credential,
                self.preferences,
                model,
                default,
                stop=stop,
                actor=actor,
                publish=self._publish(session_id, stop),
            )
        except (Exception, asyncio.CancelledError) as exc:
            with self._lock:
                if (
                    self._session
                    and self._session.session_id == session_id
                    and self._session.state in {"starting", "pending"}
                ):
                    if stop.is_set():
                        self._finish(session_id, "cancelled")
                    elif isinstance(exc, TimeoutError):
                        self._finish(session_id, "expired", "oauth_expired")
                    else:
                        self._finish(
                            session_id,
                            "error",
                            "credential_store_unavailable"
                            if isinstance(exc, CredentialStoreError)
                            else "oauth_login_failed",
                        )
