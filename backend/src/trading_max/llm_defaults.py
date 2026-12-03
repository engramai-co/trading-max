"""Single source of truth for OpenAI model defaults and GPT-5.6 read-time normalisation."""

from __future__ import annotations

DEFAULT_OPENAI_MODEL: str = "gpt-6-luna"
OPENAI_COMPLEX_MODEL: str = "gpt-6.2-sol"
OPENAI_ASTRA_MODEL: str = "gpt-6.2-astra"
OPENAI_MODELS: tuple[str, ...] = (
    DEFAULT_OPENAI_MODEL,
    OPENAI_COMPLEX_MODEL,
    OPENAI_ASTRA_MODEL,
)
OPENAI_6_2_MODELS: frozenset[str] = frozenset({OPENAI_COMPLEX_MODEL, OPENAI_ASTRA_MODEL})
DEFAULT_OPENAI_ROUTE: str = f"openai/{DEFAULT_OPENAI_MODEL}"

LEGACY_GPT_5_6_MODELS: tuple[str, ...] = (
    "gpt-5.6-luna",
    "gpt-5.6-terra",
    "gpt-5.6-sol",
)
OPENAI_LEGACY_MODELS: tuple[str, ...] = (
    *LEGACY_GPT_5_6_MODELS,
    "gpt-5.4-mini",
    "gpt-5.4",
    "gpt-4.1-mini",
)

OPENAI_MIGRATABLE_PROVIDERS: frozenset[str] = frozenset({"openai", "openai-codex"})
OPENAI_MODEL_MIGRATIONS: dict[str, str] = {
    "gpt-5.6-luna": DEFAULT_OPENAI_MODEL,
    "gpt-5.6-terra": OPENAI_COMPLEX_MODEL,
    "gpt-5.6-sol": OPENAI_COMPLEX_MODEL,
}


def is_gpt_6_2_model(model: str, *, provider: str | None = None) -> bool:
    """Return True when a first-party OpenAI route or (provider, model) targets GPT-6.2."""
    if provider is not None:
        if provider not in OPENAI_MIGRATABLE_PROVIDERS:
            return False
        candidate = model
    else:
        head, sep, rest = model.partition("/")
        if not sep or head not in OPENAI_MIGRATABLE_PROVIDERS:
            return False
        candidate = rest
    return candidate.strip().lower() in OPENAI_6_2_MODELS


def normalize_openai_model(provider: str, model: str) -> str:
    """Map retired GPT-5.6 selections for OpenAI providers without modifying non-5.6 models."""
    if provider not in OPENAI_MIGRATABLE_PROVIDERS:
        return model
    return OPENAI_MODEL_MIGRATIONS.get(model, model)


def normalize_openai_route(route: str) -> str:
    """Map retired GPT-5.6 provider/model routes for OpenAI providers."""
    provider, sep, model = route.partition("/")
    if not sep:
        return route
    normalized_model = normalize_openai_model(provider, model)
    if normalized_model == model:
        return route
    return f"{provider}/{normalized_model}"


def normalize_reasoning_for_model(
    model: str, reasoning: str | None, *, provider: str | None = None
) -> str | None:
    """Map reasoning effort none or minimal on first-party OpenAI GPT-6.2 models to low."""
    if reasoning is None:
        return None
    if is_gpt_6_2_model(model, provider=provider) and reasoning.strip().lower() in {
        "none",
        "minimal",
    }:
        return "low"
    return reasoning
