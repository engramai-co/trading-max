"""Shared assistant consent and integration rules."""

from __future__ import annotations

from collections.abc import Sequence

from .llm_routing import (
    PROVIDER_REGISTRY,
    LLMRoute,
    LLMRouteError,
    ProviderSpec,
    parse_route,
    provider_base_url,
    provider_spec,
)
from .models import AssistantPreferences, IntegrationSummary

ASSISTANT_CONSENT_REVISION = 2


class AssistantSettingsError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def parse_assistant_route(value: str | None) -> LLMRoute:
    if value is None or "/" not in value:
        raise AssistantSettingsError("provider_route_invalid", "select an assistant provider/model")
    try:
        return parse_route(value, workload="assistant")
    except LLMRouteError:
        raise AssistantSettingsError(
            "provider_route_invalid", "the assistant provider/model is not allowed"
        ) from None


def resolve_complex_assistant_route(quick: LLMRoute, override: str | None) -> LLMRoute:
    spec = provider_spec(quick.provider)
    eligible = spec.complex_models
    if override is not None:
        route = parse_assistant_route(override)
        if route.provider != quick.provider or (
            not spec.freeform_models and route.model not in eligible
        ):
            raise AssistantSettingsError(
                "provider_route_invalid",
                "select an eligible complex model from the same assistant provider",
            )
        return route
    if not eligible or quick.model in eligible:
        return quick
    return LLMRoute(quick.provider, eligible[0])


def eligible_assistant_models(
    spec: ProviderSpec, integration: IntegrationSummary
) -> tuple[str, ...]:
    if spec.freeform_models:
        return tuple(integration.assistant_models)
    models = (*spec.models, integration.model) if integration.model else spec.models
    return tuple(dict.fromkeys(models))


def validate_assistant_integration(
    route: LLMRoute,
    integration: IntegrationSummary | None,
    *,
    preferences: AssistantPreferences | None = None,
    allow_unregistered_model: bool = False,
    restrict_to_eligible: bool = False,
) -> tuple[IntegrationSummary, str]:
    """Resolve a tested integration to its trusted destination."""
    spec = provider_spec(route.provider)
    if (
        integration is None
        or not integration.configured
        or not integration.enabled
        or integration.last_test_status != "succeeded"
        or (
            spec.freeform_models
            and not allow_unregistered_model
            and route.model not in integration.assistant_models
        )
    ):
        raise AssistantSettingsError(
            "provider_not_configured", "configure and enable the assistant provider in Settings"
        )
    if restrict_to_eligible and route.model not in eligible_assistant_models(spec, integration):
        raise AssistantSettingsError(
            "provider_route_invalid", "the assistant provider/model is not allowed"
        )
    try:
        destination = provider_base_url(spec, integration.base_url if spec.local else None)
    except LLMRouteError:
        raise AssistantSettingsError(
            "provider_route_invalid", "the configured assistant base URL is not allowed"
        ) from None
    if preferences is not None and (
        preferences.accepted_consent_revision != ASSISTANT_CONSENT_REVISION
        or destination
        != (
            preferences.accepted_destination
            if route.provider == (preferences.route or "").partition("/")[0]
            else preferences.chat_destinations.get(route.provider)
        )
    ):
        raise AssistantSettingsError(
            "assistant_consent_required", "review the selected assistant destination"
        )
    return integration, destination


def _option(route_id: str, label: str, route: LLMRoute) -> dict[str, str]:
    return {"route_id": route_id, "label": label, "provider": route.provider, "model": route.model}


def connected_assistant_routes(
    current: AssistantPreferences,
    integrations: Sequence[IntegrationSummary],
    default_route: LLMRoute | None = None,
) -> list[dict[str, str]]:
    if not current.enabled or current.accepted_consent_revision != ASSISTANT_CONSENT_REVISION:
        return []
    options = (
        [_option("default", "Default (follow settings)", default_route)]
        if default_route and current.accepted_destination
        else []
    )
    for item in integrations:
        spec = PROVIDER_REGISTRY.get(item.provider)
        if spec is None or "assistant" not in spec.allowed_workloads:
            continue
        for model in eligible_assistant_models(spec, item):
            route = LLMRoute(spec.provider, model)
            try:
                validate_assistant_integration(route, item, preferences=current)
            except AssistantSettingsError:
                continue
            options.append(_option(route.route_id, f"{spec.label} · {model}", route))
    return options
