"""Shared assistant consent and integration rules."""

from __future__ import annotations

from .llm_routing import LLMRoute, LLMRouteError, parse_route, provider_base_url, provider_spec
from .models import IntegrationSummary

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
    # The first eligible curated model is the floor. A quick model above it
    # retains its capability for complex runs, including when no override is saved.
    if not eligible or quick.model in eligible:
        return quick
    return LLMRoute(quick.provider, eligible[0])


def validate_assistant_integration(
    route: LLMRoute,
    integration: IntegrationSummary | None,
    *,
    allow_unregistered_model: bool = False,
) -> tuple[IntegrationSummary, str]:
    """Resolve a tested integration to its trusted destination."""
    spec = provider_spec(route.provider)
    if (
        integration is None
        or not integration.configured
        or not integration.enabled
        or (
            spec.freeform_models
            and (
                integration.last_test_status != "succeeded"
                or (
                    not allow_unregistered_model and route.model not in integration.assistant_models
                )
            )
        )
    ):
        raise AssistantSettingsError(
            "provider_not_configured", "configure and enable the assistant provider in Settings"
        )
    try:
        return integration, provider_base_url(spec, integration.base_url if spec.local else None)
    except LLMRouteError:
        raise AssistantSettingsError(
            "provider_route_invalid", "the configured assistant base URL is not allowed"
        ) from None
