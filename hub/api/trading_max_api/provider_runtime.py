"""Build short-lived, route-aware LLM providers from persisted settings."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any

from pydantic_ai import CancellationToken
from pydantic_ai.providers.openai_codex import OpenAICodexCredentialSource
from trading_max.infrastructure.sqlite import SqliteDatabase
from trading_max.llm import ModelConnection
from trading_max.llm_defaults import normalize_reasoning_for_model
from trading_max.synthesis.providers import create_provider

from .assistant_settings import (
    ASSISTANT_CONSENT_REVISION,
    AssistantSettingsError,
    parse_assistant_route,
    resolve_complex_assistant_route,
    validate_assistant_integration,
)
from .config import Settings
from .credentials import CredentialStore, CredentialStoreError, secret_fingerprint
from .llm_routing import (
    DEFAULT_ROUTE,
    PROVIDER_REGISTRY,
    AssistantTier,
    ChatRoute,
    LLMProvider,
    LLMRoute,
    LLMRouteError,
    ProviderSpec,
    parse_route,
)
from .models import AssistantReasoning, IntegrationSummary
from .oauth import OAuthCredentialVault
from .settings import SettingsRepository


class ProviderRuntimeError(RuntimeError):
    """Stable, non-secret error raised before a provider request is made."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True, slots=True)
class AssistantConnection:
    provider: LLMProvider
    model: str
    quick_model: str | None
    complex_model: str | None
    base_url: str
    api_key: str | None = field(repr=False)
    codex_credentials: OpenAICodexCredentialSource | None = field(repr=False)
    reasoning: AssistantReasoning | None
    route_id: str
    provider_revision: int
    preferences_revision: int
    consent_revision: int
    before_request: Callable[[], None] = field(repr=False, compare=False)
    cancellation_token: CancellationToken = field(repr=False, compare=False)
    database: SqliteDatabase = field(repr=False, compare=False)

    def to_model_connection(self) -> ModelConnection:
        return ModelConnection(
            database=self.database,
            provider=self.provider,
            model=self.model,
            base_url=self.base_url,
            api_key=self.api_key,
            codex_credentials=self.codex_credentials,
            before_request=self.before_request,
            cancellation_token=self.cancellation_token,
        )


def assistant_provider_credentials(
    settings: Settings,
    spec: ProviderSpec,
    credentials: CredentialStore,
    fingerprint: str | None,
    *,
    select_oauth_reference: Callable[[], str | None] | None = None,
    stop: threading.Event | None = None,
) -> tuple[str | None, OpenAICodexCredentialSource | None]:
    """Read an API key or obtain the credential source for a stored OAuth connection."""
    vault = (
        OAuthCredentialVault(settings.data_root, credentials)
        if spec.auth_method == "oauth"
        else None
    )
    try:
        key = (
            vault.read_selected(select_oauth_reference, stop=stop)
            if vault is not None
            else credentials.get(spec.credential_ref)
        )
    except CredentialStoreError:
        raise ProviderRuntimeError(
            "credential_store_unavailable",
            "operating-system credential store is unavailable",
        ) from None
    if key is None or not key.strip():
        raise ProviderRuntimeError(
            "provider_not_configured",
            "configure the assistant provider in Settings",
        )
    if vault is None:
        if secret_fingerprint(key) != fingerprint:
            raise ProviderRuntimeError(
                "assistant_settings_changed", "the saved key does not match the selected connection"
            )
        return key, None
    try:
        return None, vault.credential_source(select_oauth_reference)
    except CredentialStoreError:
        raise ProviderRuntimeError(
            "credential_store_unavailable",
            "operating-system credential store is unavailable",
        ) from None
    except (OSError, KeyError, TypeError, ValueError):
        raise ProviderRuntimeError(
            "provider_auth_failed", "the assistant provider authorization failed"
        ) from None


def resolve_assistant_connection(
    settings: Settings,
    preferences: SettingsRepository,
    credentials: CredentialStore,
    *,
    chat_route: ChatRoute | None = None,
    requested_route: str | None = None,
    register_at_revision: int | None = None,
    tier: AssistantTier = "quick",
    for_readiness: bool = False,
    background: bool = False,
    stop: threading.Event | None = None,
) -> AssistantConnection:
    """Resolve the selected, consented assistant route using OS credentials.

    Run in a worker thread: the credential manager is synchronous.
    """
    registering = register_at_revision is not None
    explicit_route_id = chat_route.route_id if chat_route is not None else None
    current, integration, access = preferences.assistant_connection_snapshot(background=background)
    if (not current.enabled and not registering) or (
        background and not (current.background_briefs_enabled and current.visible)
    ):
        raise ProviderRuntimeError("assistant_disabled", "enable the assistant in Settings")
    if current.accepted_consent_revision != ASSISTANT_CONSENT_REVISION:
        raise ProviderRuntimeError(
            "assistant_consent_required", "accept the current assistant consent revision"
        )
    if registering and current.revision != register_at_revision:
        raise ProviderRuntimeError(
            "assistant_settings_changed", "review the current assistant connection"
        )
    try:
        quick = parse_assistant_route(current.route)
        complex_route = resolve_complex_assistant_route(quick, current.complex_route)
        spec = PROVIDER_REGISTRY[quick.provider]
        known_models = integration.assistant_models if integration is not None else ()
        quick_available = not spec.freeform_models or quick.model in known_models
        complex_available = not spec.freeform_models or complex_route.model in known_models
        route = complex_route if tier == "complex" or background else quick
        if registering:
            route = parse_assistant_route(requested_route)
            if not spec.freeform_models or route.provider != quick.provider:
                raise ProviderRuntimeError(
                    "assistant_consent_required", "review the selected assistant destination"
                )
        elif explicit_route_id is not None:
            route = parse_assistant_route(explicit_route_id)
            if route.provider != quick.provider:
                spec = PROVIDER_REGISTRY[route.provider]
                integration = preferences.get_integration(route.provider)
        elif requested_route is not None:
            if requested_route == quick.route_id:
                route = quick
            elif requested_route == complex_route.route_id:
                route = complex_route
            else:
                raise ProviderRuntimeError(
                    "assistant_consent_required", "review the selected assistant destination"
                )
        elif for_readiness and not quick_available:
            route = complex_route
        integration, base_url = validate_assistant_integration(
            route,
            integration,
            preferences=current,
            allow_unregistered_model=registering,
            restrict_to_eligible=explicit_route_id is not None,
        )
    except AssistantSettingsError as exc:
        raise ProviderRuntimeError(exc.code, str(exc)) from None

    def before_request() -> None:
        try:
            enabled, consent, revision, integration_revision, background_enabled = (
                preferences.assistant_dispatch_state(integration.integration_id)
            )
        except sqlite3.Error:
            raise ProviderRuntimeError(
                "assistant_settings_changed", "the current assistant settings could not be verified"
            ) from None
        if (not enabled and not registering) or (background and not background_enabled):
            raise ProviderRuntimeError("assistant_disabled", "enable the assistant in Settings")
        if (
            consent != ASSISTANT_CONSENT_REVISION
            or revision != current.revision
            or integration_revision != integration.revision
            or access.cancelled
        ):
            raise ProviderRuntimeError(
                "assistant_settings_changed", "start a new turn with the current settings"
            )

    before_request()
    key, codex_credentials = (
        (None, None)
        if spec.auth_method == "optional_api_key" and not integration.credential_fingerprint
        else assistant_provider_credentials(
            settings,
            spec,
            credentials,
            integration.credential_fingerprint,
            select_oauth_reference=partial(
                preferences.selected_credential_reference, route.provider
            )
            if spec.auth_method == "oauth"
            else None,
            stop=stop,
        )
    )
    before_request()
    reasoning = (
        chat_route.reasoning
        if chat_route is not None and chat_route.reasoning is not None
        else current.reasoning
        if requested_route is None
        and explicit_route_id is None
        and (tier == "complex" or background)
        else None
    )
    return AssistantConnection(
        database=preferences.database,
        provider=route.provider,
        model=route.model,
        quick_model=quick.model if quick_available else None,
        complex_model=complex_route.model if complex_available else None,
        base_url=base_url,
        api_key=key,
        codex_credentials=codex_credentials,
        reasoning=normalize_reasoning_for_model(route.route_id, reasoning),
        route_id=route.route_id,
        provider_revision=integration.revision,
        preferences_revision=current.revision,
        consent_revision=ASSISTANT_CONSENT_REVISION,
        before_request=before_request,
        cancellation_token=access,
    )


def _annotate_provider(
    provider: Any,
    route: LLMRoute,
    revision: int,
    *,
    adapter: str,
    provider_revision: int | None,
    effective_route: str | None = None,
) -> Any:
    """Attach non-secret provenance used by the analysis control plane."""

    provider.route_id = effective_route or route.route_id
    provider.adapter = adapter
    provider.provider_revision = provider_revision
    provider.route_policy_revision = revision
    return provider


def make_provider_factory(
    settings: Settings,
    preferences: SettingsRepository,
    credentials: CredentialStore,
    *,
    stop: threading.Event | None = None,
) -> Callable[[str | None], Any]:
    """Return a provider factory shared by API and dedicated worker processes.

    ``None`` is a non-strict bootstrap lookup used while the app starts; an
    unavailable credential then leaves the health surface usable with the fake
    provider. A workload lookup is strict and fails the actual analysis job
    loudly instead of silently spending a fake result in production.
    """

    def credential_for(
        route: LLMRoute,
        integration: IntegrationSummary | None,
        read_credential: Callable[[], str | None],
    ) -> tuple[str | None, CredentialStoreError | None]:
        if integration is not None and not integration.enabled:
            return None, None
        try:
            secret = read_credential()
        except CredentialStoreError as exc:
            secret = None
            credential_error: CredentialStoreError | None = exc
        else:
            credential_error = None
        if not secret:
            secret = {
                "openai": settings.openai_api_key,
                "opencode": settings.opencode_api_key,
                "deepseek": settings.deepseek_api_key,
            }.get(route.provider)
        return secret, credential_error

    def build(workload: str | None = None) -> Any:
        strict = workload is not None
        try:
            route = preferences.get_runtime_route(workload)
        except (RuntimeError, LLMRouteError) as exc:
            if strict:
                raise ProviderRuntimeError(
                    "provider_route_invalid",
                    f"configured LLM route is invalid for {workload}: {exc}",
                ) from exc
            route = parse_route(DEFAULT_ROUTE)
        spec = PROVIDER_REGISTRY[route.provider]
        integration = preferences.get_integration(route.provider)
        vault = None
        select_reference = None
        if spec.auth_method == "oauth":
            vault = OAuthCredentialVault(settings.data_root, credentials)
            select_reference = partial(preferences.selected_credential_reference, route.provider)
            read_credential = partial(vault.read_selected, select_reference, stop=stop, wait=strict)
        else:
            read_credential = partial(credentials.get, spec.credential_ref)
        secret, credential_store_error = credential_for(route, integration, read_credential)
        if strict and stop is not None and stop.is_set():
            raise ProviderRuntimeError(
                "credential_store_unavailable", "the service is shutting down"
            )
        if not secret:
            if settings.llm_provider == "fake":
                return _annotate_provider(
                    create_provider(provider="fake", model="trading-max-fake-v1"),
                    route,
                    preferences.get_route_policy().revision,
                    adapter="fake",
                    provider_revision=None,
                    effective_route="fake/trading-max-fake-v1",
                )
            if strict:
                if credential_store_error is not None:
                    raise ProviderRuntimeError(
                        "credential_store_unavailable",
                        "operating-system credential store is unavailable",
                    ) from credential_store_error
                raise ProviderRuntimeError(
                    "provider_not_configured",
                    f"{route.provider} credential is not configured; configure it in Settings",
                )
            return _annotate_provider(
                create_provider(provider="fake", model="trading-max-fake-v1"),
                route,
                preferences.get_route_policy().revision,
                adapter="fake",
                provider_revision=None,
                effective_route="fake/trading-max-fake-v1",
            )

        if vault is not None:
            provider = vault.provider(route.model, select_reference=select_reference)
        else:
            provider = create_provider(
                provider=route.provider,
                model=route.model,
                api_key=secret,
                base_url=spec.base_url,
            )
        provider.connection = replace(provider.connection, database=preferences.database)
        return _annotate_provider(
            provider,
            route,
            preferences.get_route_policy().revision,
            adapter=spec.adapter,
            provider_revision=integration.revision if integration else None,
        )

    return build


__all__ = [
    "ASSISTANT_CONSENT_REVISION",
    "AssistantConnection",
    "ProviderRuntimeError",
    "assistant_provider_credentials",
    "make_provider_factory",
    "resolve_assistant_connection",
]
