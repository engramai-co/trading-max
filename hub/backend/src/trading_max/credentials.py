"""Shared credential-namespace policy for local Trading Max installations."""

from __future__ import annotations

import os
import subprocess
import threading
from collections.abc import Callable, Mapping
from time import monotonic

from keyring.errors import KeyringLocked

DEFAULT_CREDENTIAL_SERVICE = "com.engram.trading-max.credentials"
CREDENTIAL_SERVICE_ENV = "TRADING_MAX_CREDENTIAL_SERVICE"
LEGACY_CREDENTIAL_LOOKUP_ENV = "TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP"


READ_TIMEOUT_SECONDS = 2.0
_read_slots = threading.BoundedSemaphore(4)


class CredentialStoreError(RuntimeError):
    """Raised when the host credential manager cannot store or read a secret."""

    code = "credential_store_unavailable"


class CredentialReadTimeout(CredentialStoreError):
    code = "credential_store_timeout"


class CredentialStoreLocked(CredentialStoreError):
    code = "credential_store_locked"


def read_credential(
    service: str,
    reference: str,
    lookup: Callable[[str, str], str | None],
    *,
    check_missing: bool = False,
) -> str | None:
    deadline = monotonic() + READ_TIMEOUT_SECONDS
    finished = threading.Event()
    result: str | CredentialStoreError | None = None

    def read() -> None:
        nonlocal result
        try:
            result = lookup(service, reference)
        except KeyringLocked:
            result = CredentialStoreLocked("credential store is locked")
        except TimeoutError:
            result = CredentialReadTimeout("credential read timed out")
        except Exception:
            result = CredentialStoreError("credential store is unavailable")
        finally:
            _read_slots.release()
            finished.set()

    if not _read_slots.acquire(timeout=READ_TIMEOUT_SECONDS):
        raise CredentialReadTimeout("credential read timed out")
    try:
        threading.Thread(target=read, daemon=True).start()
    except RuntimeError:
        _read_slots.release()
        raise CredentialStoreError("credential store is unavailable") from None
    if not finished.wait(deadline - monotonic()):
        raise CredentialReadTimeout("credential read timed out")
    if isinstance(result, (CredentialStoreLocked, CredentialReadTimeout)):
        raise result
    if not isinstance(result, CredentialStoreError) and (result is not None or not check_missing):
        return result

    remaining = deadline - monotonic()
    if remaining <= 0:
        raise CredentialReadTimeout("credential read timed out")
    failure: CredentialStoreError = CredentialStoreError("credential store is unavailable")
    try:
        response = subprocess.run(  # noqa: S603
            ["/usr/bin/security", "find-generic-password", "-a", reference, "-s", service, "-w"],
            check=False,
            capture_output=True,
            text=True,
            timeout=remaining,
        )
    except (subprocess.TimeoutExpired, TimeoutError):
        failure = CredentialReadTimeout("credential read timed out")
    except (OSError, UnicodeError) as exc:
        if isinstance(exc, FileNotFoundError) and result is None:
            return None
    else:
        if response.returncode == 0:
            return response.stdout.rstrip("\n")
        error = response.stderr.lower()
        if response.returncode == 44 or "could not be found" in error or "item not found" in error:
            return None
        if response.returncode == 36 or "locked" in error or "interaction is not allowed" in error:
            raise CredentialStoreLocked("credential store is locked")
    raise failure


def configured_credential_service(
    environment: Mapping[str, str] | None = None,
) -> str:
    """Return the credential service selected for this installation."""

    values = os.environ if environment is None else environment
    configured = values.get(CREDENTIAL_SERVICE_ENV, "").strip()
    return configured or DEFAULT_CREDENTIAL_SERVICE


def legacy_credential_lookup_enabled(
    environment: Mapping[str, str] | None = None,
) -> bool:
    """Discover scoped broker credentials before Settings enrollment on the default install."""

    values = os.environ if environment is None else environment
    if configured_credential_service(values) != DEFAULT_CREDENTIAL_SERVICE:
        return False
    explicit = values.get(LEGACY_CREDENTIAL_LOOKUP_ENV)
    if explicit is not None:
        return explicit.strip().lower() in {"1", "true", "yes", "on"}
    return True


__all__ = [
    "CREDENTIAL_SERVICE_ENV",
    "DEFAULT_CREDENTIAL_SERVICE",
    "LEGACY_CREDENTIAL_LOOKUP_ENV",
    "READ_TIMEOUT_SECONDS",
    "CredentialReadTimeout",
    "CredentialStoreError",
    "CredentialStoreLocked",
    "configured_credential_service",
    "legacy_credential_lookup_enabled",
    "read_credential",
]
