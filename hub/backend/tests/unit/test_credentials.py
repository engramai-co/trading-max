from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest
from trading_max.credentials import DEFAULT_CREDENTIAL_SERVICE, legacy_credential_lookup_enabled
from trading_max.ingestion.brokers import trading212
from trading_max_api import credentials as api_credentials


@pytest.mark.parametrize("enabled", ["true", "1", "yes", "on", "false"])
def test_isolated_namespace_cannot_enable_legacy_lookup(enabled: str) -> None:
    assert not legacy_credential_lookup_enabled(
        {
            "TRADING_MAX_CREDENTIAL_SERVICE": f"{DEFAULT_CREDENTIAL_SERVICE}.isolated",
            "TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP": enabled,
        }
    )


@pytest.mark.parametrize(("enabled", "expected"), [(None, True), ("true", True), ("false", False)])
def test_default_namespace_controls_discovery_before_enrollment(
    enabled: str | None,
    expected: bool,
) -> None:
    environment = {"TRADING_MAX_CREDENTIAL_SERVICE": DEFAULT_CREDENTIAL_SERVICE}
    if enabled is not None:
        environment["TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP"] = enabled
    assert legacy_credential_lookup_enabled(environment) is expected


@pytest.mark.parametrize(
    "service", [DEFAULT_CREDENTIAL_SERVICE, f"{DEFAULT_CREDENTIAL_SERVICE}.isolated"]
)
def test_only_the_configured_keyring_is_queried(monkeypatch, service) -> None:
    calls: list[tuple[str, str]] = []

    def lookup(requested_service: str, reference: str) -> str | None:
        calls.append((requested_service, reference))
        if requested_service != service:
            return json.dumps({"api_key": "other-installation", "api_secret": "synthetic"})
        return None

    def fake_security(arguments: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        calls.append((arguments[arguments.index("-s") + 1], arguments[arguments.index("-a") + 1]))
        return subprocess.CompletedProcess(arguments, 44, "", "item not found")

    monkeypatch.setenv("TRADING_MAX_CREDENTIAL_SERVICE", service)
    monkeypatch.setenv("TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP", "true")
    monkeypatch.setitem(sys.modules, "keyring", SimpleNamespace(get_password=lookup))
    monkeypatch.setattr(subprocess, "run", fake_security)

    assert api_credentials.default_credential_store().get("deepseek:default") is None
    assert trading212._keychain_credentials("invest") is None
    assert calls == [
        (service, "deepseek:default"),
        (service, "trading212:invest"),
        (service, "trading212:invest"),
    ]


def test_default_installation_ignores_ambient_broker_secrets(monkeypatch) -> None:
    monkeypatch.delenv("TRADING_MAX_CREDENTIAL_SERVICE", raising=False)
    monkeypatch.setenv("TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP", "true")
    monkeypatch.setenv("T212_INVEST_API_KEY", "other-installation")
    monkeypatch.setenv("T212_INVEST_API_SECRET", "synthetic")
    monkeypatch.setattr(trading212, "_keychain_credentials", lambda _profile: None)

    with pytest.raises(trading212.Trading212CredentialsError, match="missing credentials"):
        trading212.Trading212Credentials.from_sources("invest")


@pytest.mark.parametrize("reference", ["deepseek:default", "trading212:invest"])
def test_disconnect_clears_legacy_slots_across_restarts(monkeypatch, reference):
    secret = json.dumps({"api_key": "synthetic", "api_secret": "synthetic-secret"})
    entries = {(DEFAULT_CREDENTIAL_SERVICE, reference): secret}
    if reference == "deepseek:default":
        entries["com.engram.trading-max.deepseek", "trading-max-api"] = secret
    else:
        entries["com.engram.trading-max.trading212", "invest"] = secret
        entries["portfolio-research-trading212-api", "invest"] = secret
    monkeypatch.setenv("TRADING_MAX_CREDENTIAL_SERVICE", DEFAULT_CREDENTIAL_SERVICE)
    monkeypatch.setenv("TRADING_MAX_ENABLE_LEGACY_CREDENTIAL_LOOKUP", "true")
    monkeypatch.setitem(
        sys.modules,
        "keyring",
        SimpleNamespace(
            get_password=lambda *slot: entries.get(slot),
            delete_password=lambda *slot: entries.pop(slot, None),
        ),
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **kw: subprocess.CompletedProcess(args, 44, "", "item not found"),
    )
    for _ in range(2):
        api_credentials.default_credential_store().delete(reference)
        if reference == "deepseek:default":
            assert api_credentials.default_credential_store().get(reference) is None
        else:
            assert trading212._keychain_credentials("invest") is None
        assert not entries


@pytest.mark.parametrize("text", ["synthetic-secret", "[]", '{"api_key":"synthetic-secret"}'])
def test_invalid_scoped_credentials_never_fall_through_to_another_source(monkeypatch, text):
    calls = []

    def lookup(*slot):
        calls.append(slot)
        return text

    monkeypatch.setattr("keyring.get_password", lookup)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected fallback"))
    with pytest.raises(trading212.Trading212CredentialsError) as failure:
        trading212.Trading212Credentials.from_sources("invest")
    assert len(calls) == 1
    assert "synthetic-secret" not in str(failure.value)


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("outcome", ["ok", "locked", "missing", "timeout", "unavailable"])
def test_scoped_credential_read_outcomes(monkeypatch, caplog, native, outcome):
    from threading import Event
    from time import monotonic

    from keyring.errors import KeyringLocked
    from trading_max import credentials

    payload = json.dumps({"api_key": "synthetic", "api_secret": "synthetic-secret"})
    release = Event()
    calls = []

    def lookup(*_slot):
        if native:
            raise RuntimeError(payload)
        if outcome == "locked":
            raise KeyringLocked(payload)
        if outcome == "timeout":
            release.wait(2)
        return None if outcome in {"missing", "unavailable"} else payload

    def security(args, *, timeout, **_kw):
        calls.append(args)
        assert 0 < timeout <= credentials.READ_TIMEOUT_SECONDS
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(args, timeout, output=payload, stderr=payload)
        code = {"ok": 0, "locked": 36, "missing": 44, "unavailable": 1}[outcome]
        message = "User interaction is not allowed." if outcome == "locked" else ""
        return subprocess.CompletedProcess(args, code, payload, message + payload)

    monkeypatch.setattr(credentials, "READ_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr("keyring.get_password", lookup)
    monkeypatch.setattr(subprocess, "run", security)
    store = api_credentials.default_credential_store()
    start = monotonic()
    try:
        if outcome == "ok":
            assert store.get("trading212:invest") == payload
            assert trading212.Trading212Credentials.from_sources("invest").api_key == "synthetic"
        elif outcome == "missing":
            assert store.get("trading212:invest") is None
            with pytest.raises(trading212.Trading212CredentialsError, match="missing credentials"):
                trading212.Trading212Credentials.from_sources("invest")
        else:
            if native or outcome != "unavailable":
                with pytest.raises(api_credentials.CredentialStoreError) as failure:
                    store.get("trading212:invest")
                assert failure.value.code == f"credential_store_{outcome}"
                assert failure.value.__context__ is None
                assert "synthetic-secret" not in str(failure.value)
            with pytest.raises(trading212.Trading212CredentialsError) as broker:
                trading212.Trading212Credentials.from_sources("invest")
            assert broker.value.code == f"credential_store_{outcome}"
            assert "synthetic-secret" not in str(broker.value)
    finally:
        release.set()
    assert monotonic() - start < 1
    assert len(calls) == (2 if native else int(outcome in {"missing", "unavailable"}))
    assert "synthetic-secret" not in str(calls) + caplog.text
