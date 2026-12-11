"""Server-selected, snapshot-bound dependencies for an assistant run."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel
from pydantic_ai import ModelRetry
from trading_max.stage_timing import staged

from ..dashboard_models import ResearchPriceSeries, ResearchTradeMarker
from ..index_models import IndexHistory
from ..models import SnapshotManifest
from ..research_listing import PinnedListing
from .cache import DEFAULT_TURN_CACHE_MAX_BYTES, TurnSnapshotCache
from .facts import FactTable
from .page_sources import PageSources

ListingReader = Callable[..., PinnedListing]

AccountScope = Literal["invest", "isa", "broker_total", "household", "cfd"]
ALL_ACCOUNT_SCOPES: frozenset[AccountScope] = frozenset(
    ("invest", "isa", "broker_total", "household", "cfd")
)
DEFAULT_TIMEZONE = ZoneInfo("Europe/London")


type MarkerReader = Callable[
    [SnapshotManifest, str, str], tuple[list[ResearchTradeMarker], dict[str, set[str]] | None]
]

type ToolBindings = dict[str, dict[str, str | int | bool | None]]
ToolProfile = Literal["tuned", "legacy", "intent"]


@dataclass(frozen=True, slots=True)
class ToolReadKey:
    arguments: frozenset[tuple[str, str]]
    needs_correction: bool = False

    def matches(self, completed: ToolReadKey) -> bool:
        if self.needs_correction:
            return self.arguments <= completed.arguments
        return self.arguments == completed.arguments


@dataclass(slots=True)
class TurnState:
    """Mutable per-turn routing state shared across steps of one agent run."""

    unlocked_pages: set[str] = field(default_factory=set)
    page_sources: PageSources | None = None
    facts: FactTable = field(default_factory=FactTable)
    retry_feedback: Callable[[], str | None] | None = None
    tool_read_keys: dict[str, ToolReadKey] = field(default_factory=dict)
    observe_tool_dispatch: Callable[[str, dict[str, str], dict[str, Any]], None] | None = None


def _normalize_aliases(supplied: dict[str, Any], schema: type[BaseModel] | None) -> dict[str, Any]:
    normalized = supplied.copy()
    for name, model_field in schema.model_fields.items() if schema else ():
        wire = model_field.validation_alias
        if isinstance(wire, str) and wire != name and name in normalized:
            value = normalized.pop(name)
            if wire in normalized and (
                type(normalized[wire]) is not type(value) or normalized[wire] != value
            ):
                raise ModelRetry("Conflicting tool arguments: " + wire)
            normalized[wire] = value
    return normalized


def bind_arguments(
    supplied: dict[str, Any], bound: dict[str, Any], schema: type[BaseModel] | None = None
) -> dict[str, Any]:
    supplied = _normalize_aliases(supplied, schema)
    for key, selected in bound.items():
        if key in supplied and (
            type(supplied[key]) is not type(selected) or supplied[key] != selected
        ):
            raise ModelRetry("Tool argument conflicts with the selected object: " + key)
    return supplied | bound


def _upper_text(value: Any) -> str | None:
    return value.strip().upper() if isinstance(value, str) and value.strip() else None


_DECISION_IDENTITY_KEYS = ("decision_date", "side", "ordinal")


def bind_page_defaults(
    supplied: dict[str, Any],
    defaults: dict[str, Any],
    schema: type[BaseModel] | None = None,
    *,
    page_meta: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fill omitted or null tool arguments from validated page context without blocking overrides."""
    normalized = _normalize_aliases(supplied, schema)
    meta = page_meta or {}
    effective_defaults = dict(defaults)
    has_decision_defaults = any(key in effective_defaults for key in _DECISION_IDENTITY_KEYS)

    page_scope = meta.get("scope") or effective_defaults.get("scope")
    supplied_scope = normalized.get("scope")
    if (
        has_decision_defaults
        and supplied_scope is not None
        and page_scope is not None
        and supplied_scope != page_scope
    ):
        for dependent in ("ticker", *_DECISION_IDENTITY_KEYS):
            effective_defaults.pop(dependent, None)

    page_ticker = _upper_text(meta.get("ticker") or effective_defaults.get("ticker"))
    page_index = meta.get("index_id") or effective_defaults.get("index_id")
    supplied_ticker = _upper_text(normalized.get("ticker"))
    supplied_index = normalized.get("index_id")
    ticker_changed = supplied_ticker is not None and (
        (page_ticker is not None and supplied_ticker != page_ticker)
        or (
            page_ticker is None
            and page_index is not None
            and supplied_index != page_index
            and supplied_ticker != "INDEX"
        )
    )
    if ticker_changed:
        for dependent in (
            "listing",
            "published_series_id",
            "index_id",
            "start",
            "end",
            *_DECISION_IDENTITY_KEYS,
        ):
            effective_defaults.pop(dependent, None)

    if has_decision_defaults:
        identity_changed = any(
            normalized.get(key) is not None
            and (
                (meta.get(key) if meta.get(key) is not None else effective_defaults.get(key))
                is not None
            )
            and normalized.get(key)
            != (meta.get(key) if meta.get(key) is not None else effective_defaults.get(key))
            for key in _DECISION_IDENTITY_KEYS
        )
        if identity_changed or normalized.get("since") is not None:
            for dependent in _DECISION_IDENTITY_KEYS:
                effective_defaults.pop(dependent, None)

    if supplied_index is not None and supplied_index != page_index:
        for dependent in (
            "ticker",
            "listing",
            "published_series_id",
            "start",
            "end",
            *_DECISION_IDENTITY_KEYS,
        ):
            effective_defaults.pop(dependent, None)

    page_range = meta.get("range") or effective_defaults.get("range")
    supplied_range = normalized.get("range")
    if supplied_range is not None and page_range is not None and supplied_range != page_range:
        for dependent in ("start", "end"):
            effective_defaults.pop(dependent, None)

    supplied_date = normalized.get("date")
    default_start = effective_defaults.get("start")
    default_end = effective_defaults.get("end")
    if (
        isinstance(supplied_date, str)
        and isinstance(default_start, str)
        and isinstance(default_end, str)
        and "published_series_id" in effective_defaults
        and not any(
            normalized.get(k) is not None
            for k in ("published_series_id", "index_id", "start", "end")
        )
        and not (default_start <= supplied_date <= default_end)
    ):
        for dependent in ("published_series_id", "index_id", "start", "end"):
            effective_defaults.pop(dependent, None)

    if normalized.get("discover") is True:
        effective_defaults.pop("lens", None)

    applied: dict[str, Any] = {}
    merged = dict(normalized)
    for key, value in effective_defaults.items():
        if value is None:
            continue
        if key not in merged or merged[key] is None:
            merged[key] = value
            applied[key] = value
    return merged, applied


class AssistantSnapshotReader(Protocol):
    """Only the immutable read surface is needed by the assistant."""

    def load_manifest(self, run_id: str, *, require_retained: bool = False) -> SnapshotManifest: ...
    def read_json(self, run_id: str, key: str) -> dict: ...
    def read_text(self, run_id: str, key: str) -> str: ...


class AssistantSnapshotSource(AssistantSnapshotReader, Protocol):
    def latest_manifest(self) -> SnapshotManifest | None: ...


class PublishedPriceReader(Protocol):
    def __call__(
        self, ticker: str, manifest: SnapshotManifest, *, limit: int
    ) -> ResearchPriceSeries: ...


@dataclass(frozen=True, slots=True)
class AssistantDeps:
    manifest: SnapshotManifest | None
    allowed_scopes: frozenset[AccountScope]
    store: AssistantSnapshotReader
    timezone: ZoneInfo = DEFAULT_TIMEZONE
    page_hint: str | None = None
    captured_at: datetime | None = None
    price_series: PublishedPriceReader | None = None
    listing_markers: MarkerReader | None = None
    observed_prices: Callable[[str, str, str], ResearchPriceSeries | None] | None = None
    index_history: Callable[[str, str], IndexHistory | None] | None = None

    page_sources: PageSources | None = None
    bind_page_sources: Callable[[], PageSources] | None = None
    pin_listing: ListingReader | None = None
    listing_error: str | None = None
    role_bindings: ToolBindings | None = None
    page_bindings: ToolBindings | None = None
    page_binding_meta: dict[str, Any] = field(default_factory=dict)
    turn_state: TurnState = field(default_factory=TurnState)
    tool_profile: ToolProfile = "tuned"

    def resolved_page_sources(self) -> PageSources | None:
        if self.page_sources is not None:
            return self.page_sources
        return self.turn_state.page_sources

    def ensure_page_sources(self) -> PageSources | None:
        if self.page_sources is not None:
            return self.page_sources
        if self.turn_state.page_sources is None and self.bind_page_sources is not None:
            self.turn_state.page_sources = self.bind_page_sources()
        return self.turn_state.page_sources

    @staged("listing")
    def selected_listing(self, ticker: str, *, light: bool = False) -> PinnedListing:
        if self.pin_listing and self.manifest:
            if (
                light
                and self.tool_profile != "legacy"
                and getattr(self.pin_listing, "supports_light_listing", False)
            ):
                return self.pin_listing(ticker, self.manifest, light=True, store=self.store)
            return self.pin_listing(ticker, self.manifest)
        return PinnedListing(ticker, ticker, ticker, ())

    def displayed_price_series(self, ticker: str, identity: str) -> ResearchPriceSeries | None:
        if self.observed_prices and self.snapshot_id:
            observed = self.observed_prices(self.snapshot_id, ticker, identity)
            if observed:
                return observed
        if self.price_series and self.manifest:
            with suppress(FileNotFoundError, ValueError):
                series = self.price_series(ticker, self.manifest, limit=2)
                if series.published_series_id == identity:
                    return series
        return None

    def bound_evidence(self, tool: str) -> dict[str, str | None]:
        """Use string identifiers in links, retaining null to clear an unselected filter."""
        if self.role_bindings is None:
            return {}
        arguments = {"snapshotId": self.snapshot_id}
        for name, value in self.role_bindings[tool].items():
            if isinstance(value, bool):
                arguments[name] = "true" if value else "false"
            else:
                arguments[name] = str(value) if value is not None else None
        return arguments

    @property
    def snapshot_id(self) -> str | None:
        return self.manifest.run_id if self.manifest is not None else None


@dataclass(frozen=True, slots=True)
class AssistantDepsFactory:
    """Create one dependency bundle per run in the authenticated workspace."""

    store: AssistantSnapshotSource
    allowed_scopes: frozenset[AccountScope] = ALL_ACCOUNT_SCOPES

    listing_markers: MarkerReader | None = None
    observed_prices: Callable[[str, str, str], ResearchPriceSeries | None] | None = None
    index_history: Callable[[str, str], IndexHistory | None] | None = None
    bind_price_series: Callable[[], tuple[PublishedPriceReader, ListingReader]] | None = None
    bind_page_sources: Callable[[], PageSources] | None = None
    tool_profile: ToolProfile = "tuned"
    turn_cache_bytes: int = DEFAULT_TURN_CACHE_MAX_BYTES

    def for_run(
        self,
        page_hint: str | None = None,
        timezone: str | None = None,
        *,
        tool_profile: ToolProfile | None = None,
    ) -> AssistantDeps:
        zone = DEFAULT_TIMEZONE
        if timezone and len(timezone) <= 128:
            with suppress(ValueError, ZoneInfoNotFoundError):
                zone = ZoneInfo(timezone)
        manifest = self.store.latest_manifest()
        copied_manifest = manifest.model_copy(deep=True) if manifest is not None else None
        effective_profile = tool_profile or self.tool_profile
        price_series = None
        pin_listing = None
        listing_error = None
        if self.bind_price_series is not None:
            try:
                price_series, pin_listing = self.bind_price_series()
            except (OSError, ValueError):
                listing_error = "watchlist_routing_unavailable"
        cached_store = TurnSnapshotCache(
            self.store,
            manifest=copied_manifest,
            max_bytes=self.turn_cache_bytes,
            enabled=effective_profile != "legacy",
        )
        return AssistantDeps(
            index_history=self.index_history,
            observed_prices=self.observed_prices,
            listing_markers=self.listing_markers,
            page_sources=self.bind_page_sources()
            if self.bind_page_sources
            and page_hint in {"holdings", "analytics", "sectors", "health"}
            else None,
            bind_page_sources=self.bind_page_sources,
            price_series=price_series,
            pin_listing=pin_listing,
            listing_error=listing_error,
            manifest=copied_manifest,
            allowed_scopes=frozenset(self.allowed_scopes),
            store=cached_store,
            timezone=zone,
            page_hint=page_hint[:128] if page_hint else None,
            captured_at=datetime.now(UTC),
            tool_profile=effective_profile,
        )
