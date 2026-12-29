"""Project a single immutable publication into bilingual, ratio-only evidence."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime

from max_connector.contract.common import AccountScope, ToolName
from max_connector.contract.facts import (
    CountValue,
    DateValue,
    Fact,
    FactPack,
    LocalizedText,
    Missing,
    PercentagePointsValue,
    Quality,
    RatioValue,
)
from max_connector.runtime import ToolError
from pydantic import HttpUrl

from ..agent import tools
from ..agent.deps import AssistantDeps, AssistantDepsFactory
from ..artifacts import ArtifactStore
from ..dashboard import published_broker
from ..projections.broker import broker_observed_at
from ..research import FRESHNESS_DAYS
from .workspace import digest

type PublicValue = RatioValue | PercentagePointsValue | CountValue | DateValue


def ratio(name: str, value: float) -> RatioValue:
    return RatioValue(name=name, unit="ratio", value=value)


def on(name: str, value: date) -> DateValue:
    return DateValue(name=name, unit="date", value=value)


def points(name: str, value: float) -> PercentagePointsValue:
    return PercentagePointsValue(name=name, unit="percentage_points", value=value)


def symbol(raw: object) -> str | None:
    if isinstance(raw, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,31}", raw):
        return raw.upper()
    return None


def instant(raw: object) -> datetime | None:
    if isinstance(raw, str):
        try:
            stamp = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)
    return None


class Reading:
    def __init__(self, store: ArtifactStore, scope: AccountScope) -> None:
        self.scope = scope
        self.account = "broker_total" if scope == "all" else scope
        self.deps: AssistantDeps = AssistantDepsFactory(
            store,
            allowed_scopes=frozenset(
                {"broker_total", "invest", "isa"} if scope == "all" else {scope}
            ),
        ).for_run()
        if self.deps.manifest is None:
            raise ToolError("snapshot_unavailable")
        self.manifest = self.deps.manifest
        self.run = self.manifest.run_id
        self.refs = {ref.key: ref for ref in self.manifest.artifacts}
        broker = published_broker(self.deps.store, self.run)
        self.retained_totals = bool(broker.get("aligned_totals"))
        self.published_profiles = frozenset(
            tools.CODE_SCOPE[code]
            for code in broker.get("accounts", {})
            if code in tools.BROKER_CODES
        )
        self.accounts = {
            code: row
            for code, row in broker.get("accounts", {}).items()
            if code in tools.SCOPE_CODES[self.account]
        }
        self.facts: dict[str, Fact] = {}
        self.missing: list[Missing] = []
        clocks = [broker_observed_at(row) for row in self.accounts.values()]
        latest = max((clock for clock in clocks if clock), default=None)
        self.as_of = (
            (instant(broker.get("generated_at_utc")) if scope == "all" else None)
            or latest
            or self.manifest.created_at
        )
        self.day = self.as_of.astimezone(self.deps.timezone).date()
        if not self.accounts:
            self.gap("Portfolio", "broker_account_unavailable")
        elif latest is None:
            self.gap("Broker observation time", "timestamp_unavailable")
        elif (self.deps.captured_at.date() - latest.date()).days > FRESHNESS_DAYS["account"][1]:
            self.gap("Broker observations", "stale_snapshot")

    def data(self, key: str) -> dict:
        if key not in self.refs:
            return {}
        return self.deps.store.read_json(self.run, key)

    def gap(self, subject: str, reason: str) -> None:
        missing = Missing(subject=subject, reason=reason)
        if missing not in self.missing:
            self.missing.append(missing)

    def add(
        self,
        source: str,
        en: str,
        zh: str,
        *values: PublicValue,
        as_of: datetime | date | None = None,
        quality: Quality = "verified",
    ) -> None:
        stamp = as_of or self.as_of
        identifier = (
            "ev_"
            + digest(
                self.run,
                self.scope,
                source,
                stamp.isoformat(),
                en,
                zh,
                [value.model_dump(mode="json") for value in values],
            )[:24]
        )
        label = {"all": "Investment accounts", "invest": "Invest", "isa": "Stocks ISA"}[self.scope]
        self.facts[identifier] = Fact(
            id=identifier,
            source=f"{source} · {label}",
            text=LocalizedText(en=en, zh=zh),
            values=list(values),
            as_of=stamp,
            quality=quality,
            link=HttpUrl(f"https://connect.tradingmax.engramai.co/e/{identifier}"),
        )

    def pack(self, tool: ToolName) -> FactPack:
        return FactPack(
            tool=tool,
            snapshot=self.run,
            as_of=self.as_of,
            disclosure="ratios",
            facts=list(self.facts.values()),
            missing=self.missing,
        )
