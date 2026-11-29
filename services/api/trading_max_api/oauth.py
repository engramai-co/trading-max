"""Device login sessions and native credential persistence around Pi OAuth."""

from __future__ import annotations

import json
import logging
import math
import os
import secrets
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anyio
from pydantic_ai.providers.openai_codex import OpenAICodexCredentials, OpenAICodexCredentialSource
from trading_max.llm import ProviderError
from trading_max.llm.device_login import PI_ROOT, bridge_environment, node_executable
from trading_max.llm.model import TimedCodexCredentials
from trading_max.synthesis.providers.model import ModelProvider

from .credentials import CredentialStore, CredentialStoreError, secret_fingerprint
from .llm_routing import provider_spec
from .models import OAuthLoginStatus
from .settings import SettingsRepository

PROVIDER = "openai-codex"
REFERENCE = "openai-codex:default"
ALTERNATE_REFERENCE = "openai-codex:alternate"
LOGGER = logging.getLogger(__name__)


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
            while not _try_credential_lock(handle):  # noqa: ASYNC110 - another process owns the lock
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
    ):
        self._store = credentials
        self._lock_path = lock_path
        self._select_reference = select_reference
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
        try:
            async with _async_credential_lock(self._lock_path):
                reference = await anyio.to_thread.run_sync(self._selected_reference)
                # Once a grant starts, cancellation cannot strand a rotated
                # token before the native provider saves it.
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
        self, select_reference: Callable[[], str | None] | None = None
    ) -> OpenAICodexCredentialSource:
        """Return an explicit, lazy credential source for a new model instance."""
        return _KeychainCodexCredentialSource(
            self.credentials, self.lock_path, select_reference or (lambda: REFERENCE)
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
        publish: AbstractContextManager[None] | None = None,
    ):
        encoded = json.dumps(_credential(credential))
        with _credential_lock(self.lock_path, stop):
            previous = preferences.selected_credential_reference(PROVIDER)
            self._clear_unselected(previous, stop)
            # Keep the selected slot intact until SQLite commits. The inactive
            # slot is always discoverable for cleanup after a process exit.
            reference = ALTERNATE_REFERENCE if previous == REFERENCE else REFERENCE
            if stop is not None and stop.is_set():
                raise InterruptedError("OAuth login cancelled")
            self.credentials.put(reference, encoded)
            # Only SQLite publishes a credential to readers. No native store
            # call holds the settings connection lock.
            preferences.save_integration(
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

    def delete(self, preferences: SettingsRepository):
        with _credential_lock(self.lock_path):
            preferences.remove_integration(provider=PROVIDER, profile=None)
            self._clear_unselected(None, None)


@dataclass
class _OAuthWorker:
    thread: threading.Thread
    stop: threading.Event
    process: subprocess.Popen | None = None

    def stopped(self) -> bool:
        return not self.thread.is_alive() and (
            self.process is None or self.process.poll() is not None
        )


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

    def start(self, model: str, use_as_default: bool) -> OAuthLoginStatus:
        with self._lock:
            if self._disconnecting:
                raise RuntimeError("OAuth disconnect is in progress")
            if self._session and self._session.state in {"starting", "pending"}:
                self.cancel(self._session.session_id)
            with self._workers_lock:
                if self._stopping.is_set():
                    raise RuntimeError("OAuth login is shutting down")
                self._workers = {
                    key: worker for key, worker in self._workers.items() if not worker.stopped()
                }
                self._session = OAuthLoginStatus(
                    session_id=secrets.token_urlsafe(24),
                    state="starting",
                    expires_at=datetime.now(UTC) + timedelta(minutes=15),
                )
                session_id = self._session.session_id
                stop = threading.Event()
                thread = threading.Thread(
                    target=self._run,
                    args=(session_id, model, use_as_default, stop),
                    name="trading-max-oauth",
                    daemon=True,
                )
                self._workers[session_id] = _OAuthWorker(thread, stop)
                thread.start()
            return self._session.model_copy()

    def start_cleanup(self) -> None:
        # Staging opens this file before touching the native credential store.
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
                if worker is None:
                    return
                worker.stop.set()
                process = worker.process
            if process and process.poll() is None:
                process.terminate()

    def disconnect(self):
        with self._lock:
            if self._disconnecting:
                raise CredentialStoreError("OAuth disconnect is in progress")
            if self._session:
                self.cancel(self._session.session_id)
            self._disconnecting = True
        try:
            self.vault.delete(self.preferences)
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
            workers = list(self._workers.values())
            for worker in workers:
                worker.stop.set()
        for worker in workers:
            process = worker.process
            if process and process.poll() is None:
                with suppress(OSError):
                    process.terminate()

    def _remaining(self, limit: float = math.inf) -> float:
        return max(0.0, min(limit, self._shutdown_deadline - time.monotonic()))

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

        # Give all helpers one termination window, reserving time for killing,
        # reaping, and joining after the window expires.
        terminate_until = min(time.monotonic() + 2, self._shutdown_deadline - 0.05)
        for worker in workers:
            process = worker.process
            if process and process.poll() is None:
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=max(0.0, terminate_until - time.monotonic()))
        for worker in workers:
            process = worker.process
            if process and process.poll() is None:
                with suppress(OSError):
                    process.kill()
        for worker in workers:
            process = worker.process
            if process and process.poll() is None:
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=self._remaining())
            worker.thread.join(timeout=self._remaining())
        if all(worker.stopped() for worker in workers):
            return True
        LOGGER.warning("OAuth login cleanup exceeded the shutdown deadline")
        return False

    def _run(self, session_id: str, model: str, default: bool, stop: threading.Event):
        process = None
        watchdog = None
        try:
            if stop.is_set():
                return
            process = subprocess.Popen(  # noqa: S603
                [node_executable(), str(PI_ROOT / "index.mjs")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                env=bridge_environment(),
            )
            with self._workers_lock:
                self._workers[session_id].process = process
            if stop.is_set():
                process.kill()
                return
            watchdog = threading.Timer(
                905, lambda: process.kill() if process.poll() is None else None
            )
            watchdog.daemon = True
            watchdog.start()
            with self._lock:
                if stop.is_set() or self.status(session_id).state != "starting":
                    return
            process.stdin.write(json.dumps({"provider": PROVIDER, "operation": "login"}))
            process.stdin.close()
            for line in process.stdout:
                # Pipe is private. Never log a line: final messages contain credentials.
                event = json.loads(line)
                with self._lock:
                    if stop.is_set() or self.status(session_id).state not in {
                        "starting",
                        "pending",
                    }:
                        return
                    if event.get("type") == "device_code":
                        # The SDK's fixed device-verification origin is the only browser destination.
                        if event.get("verificationUri") != "https://auth.openai.com/codex/device":
                            raise ValueError("invalid verification URL")
                        code = event.get("userCode")
                        if not isinstance(code, str) or not 1 <= len(code) <= 64:
                            raise ValueError("invalid device code")
                        self._session = self._session.model_copy(
                            update={
                                "state": "pending",
                                "user_code": code,
                                "verification_url": event["verificationUri"],
                            }
                        )
                        continue
                    if "credential" not in event:
                        expired = event.get("error") == "oauth_expired"
                        self._finish(
                            session_id,
                            "expired" if expired else "error",
                            "oauth_expired" if expired else "oauth_login_failed",
                        )
                        return
                self.vault.save(
                    event["credential"],
                    self.preferences,
                    model,
                    default,
                    stop=stop,
                    publish=self._publish(session_id, stop),
                )
                return
            raise RuntimeError("OAuth child exited")
        except Exception as exc:
            with self._lock:
                if (
                    self._session
                    and self._session.session_id == session_id
                    and self._session.state in {"starting", "pending"}
                ):
                    if stop.is_set():
                        self._finish(session_id, "cancelled")
                    else:
                        self._finish(
                            session_id,
                            "error",
                            "credential_store_unavailable"
                            if isinstance(exc, CredentialStoreError)
                            else "oauth_login_failed",
                        )
        finally:
            if watchdog:
                watchdog.cancel()
            if process:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=self._remaining(2))
                except subprocess.TimeoutExpired:
                    process.kill()
                    with suppress(subprocess.TimeoutExpired):
                        process.wait(timeout=self._remaining(2))
                if process.stdout:
                    process.stdout.close()
                if process.stdin and not process.stdin.closed:
                    process.stdin.close()
