"""Per-turn fact slot minting and deterministic Hub rendering for MaxAI chat."""

from __future__ import annotations

import re
import unicodedata
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from functools import partial
from itertools import pairwise
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo

from anyio import Event

if TYPE_CHECKING:
    from .roles import ReadingEvidence, Source

_VALID_SCOPES = frozenset({"invest", "isa", "broker_total", "household", "cfd"})
_ISO_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:T[\d:.+Z-]+)?$")
_CURRENCY_SYMBOLS = {"GBP": "£", "USD": "$", "EUR": "€"}
_MINUS_SIGN = "\u2212"
_SCOPE_LABELS = {
    "invest": ("Invest", "投资账户"),
    "isa": ("ISA", "ISA"),
    "cfd": ("CFD", "CFD"),
    "broker_total": ("All investment accounts", "全部投资账户"),
    "household": ("Household", "家庭账户"),
}


@dataclass(frozen=True, slots=True)
class FactSlot:
    id: str
    tool: str
    field: str
    value: float | int | str
    unit: str
    scope: str
    evidence: ReadingEvidence
    ticker: str | None = None
    range: str | None = None
    period: tuple[str, str] | None = None
    as_of: str | None = None
    subject: str | None = None
    period_end: str | None = None
    basis: str | None = None
    precision: int | None = None

    def wire_summary(self) -> dict[str, Any]:
        summary: dict[str, Any] = {
            key: value
            for key in (
                "id",
                "field",
                "value",
                "unit",
                "scope",
                "ticker",
                "range",
                "subject",
                "basis",
            )
            if (value := getattr(self, key)) is not None
        }
        if self.period:
            summary["period"] = f"{self.period[0]}..{self.period[1]}"
        elif self.as_of:
            summary["as_of"] = self.as_of
        if self.period_end:
            summary["period_end"] = self.period_end
        return summary


@dataclass(slots=True)
class FactTable:
    slots: dict[str, FactSlot] = field(default_factory=dict)
    next_id: int = 1
    pending_reads: deque[Event] = field(default_factory=deque, repr=False)

    @asynccontextmanager
    async def order_read(self) -> AsyncIterator[Event]:
        ready = Event()
        if not self.pending_reads:
            ready.set()
        self.pending_reads.append(ready)
        try:
            yield ready
        finally:
            self.pending_reads.remove(ready)
            if ready.is_set() and self.pending_reads:
                self.pending_reads[0].set()

    def get(self, slot_id: str) -> FactSlot | None:
        return self.slots.get(slot_id)

    def commit(self, slots: list[FactSlot]) -> None:
        self.slots.update((slot.id, slot) for slot in slots)
        self.next_id += len(slots)


def _iso_date(value: Any) -> str | None:
    if isinstance(value, str) and _ISO_DATE_RE.fullmatch(value):
        try:
            if "T" not in value:
                return date.fromisoformat(value).isoformat()
            datetime.fromisoformat(value)
            return value
        except ValueError:
            pass
    return None


def _price_unit(unit: Any) -> str | None:
    if unit in ("GBp", "GBX", "GBx"):
        return "GBp"
    return unit if isinstance(unit, str) and _ISO_CURRENCY_RE.fullmatch(unit) else None


@dataclass(frozen=True, slots=True)
class _Row:
    value: dict[str, Any]
    data: dict[str, Any]
    scope: str
    pointer: str
    args: dict[str, Any]

    @property
    def key(self) -> str:
        return self.pointer.rsplit("/", 1)[-1]


@dataclass(frozen=True, slots=True)
class _Details:
    scope: str | None = None
    ticker: str | None = None
    range: str | None = None
    period: tuple[str, str] | None = None
    as_of: str | Callable[[str], str | None] | None = None
    period_end: str | None = None
    subject: str | None = None
    route: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Field:
    path: str
    unit: str | Callable[[_Row], str | None]
    label: str | None = None
    basis: str | None = None
    precision: int | None = None


@dataclass(frozen=True, slots=True)
class _Rows:
    path: str
    details: Callable[[_Row], _Details | None]
    fields: tuple[_Field, ...]
    source: Source | None = None


@dataclass(frozen=True, slots=True)
class _Evidence:
    source: Source
    rows: tuple[_Rows, ...]
    access: Literal["scope", "public_research"] = "scope"
    strict_numbers: bool = False
    statuses: tuple[str, ...] = ("ok", "partial")


def _get(value: Any, path: str) -> Any:
    for key in path.split("."):
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _walk(value: Any, path: tuple[str, ...], pointer: str) -> Iterator[tuple[str, dict]]:
    if not path:
        if isinstance(value, dict):
            yield pointer, value
        return
    key, *rest = path
    if key == "*" and isinstance(value, dict | list):
        entries = value.items() if isinstance(value, dict) else enumerate(value)
        for index, row in entries:
            yield from _walk(row, tuple(rest), f"{pointer}/{index}")
    elif isinstance(value, dict):
        yield from _walk(value.get(key), tuple(rest), f"{pointer}/{key}")


def _row_currency(row: _Row) -> str | None:
    return _price_unit(row.value.get("currency"))


def _fields(unit: str | Callable[[_Row], str | None], *names: str) -> tuple[_Field, ...]:
    return tuple(_Field(name, unit) for name in names)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _dates(start: Any, end: Any) -> tuple[str, str] | None:
    first, last = _iso_date(start), _iso_date(end)
    return (first, last) if first and last else None


def _overview_time(component: dict, name: str) -> str | None:
    if name == "unrealized_pnl_gbp" and (
        observed := _iso_date(component.get("unrealized_pnl_as_of"))
    ):
        return observed
    return (_iso_date(component.get("pnl_as_of")) if "pnl" in name else None) or _iso_date(
        component.get("values_as_of")
    )


def _overview(row: _Row, *, component: bool = False) -> _Details | None:
    components = [item for item in (row.data.get("components") or ()) if isinstance(item, dict)]
    single = (
        components[0] if len(components) == 1 and components[0].get("scope") == row.scope else None
    )
    scope = row.value.get("scope") if component else row.scope
    if (
        scope not in _VALID_SCOPES
        or row.data.get("currency") != "GBP"
        or (component and row.value is single)
    ):
        return None
    return _Details(
        scope=scope,
        as_of=partial(_overview_time, row.value if component else single or row.value),
    )


def _holding(row: _Row) -> _Details | None:
    scope = row.value.get("scope")
    if scope in _VALID_SCOPES and (ticker := _text(row.value.get("ticker"))):
        return _Details(
            scope=scope,
            ticker=ticker,
            route={"ticker": ticker},
            as_of=_iso_date(row.value.get("observed_at")),
        )
    return None


def _decision(row: _Row) -> _Details | None:
    scope, ticker = row.value.get("scope"), _text(row.value.get("ticker"))
    day = _iso_date(row.value.get("date"))
    if scope not in {"invest", "isa", "cfd"} or not day:
        return None
    return _Details(
        scope=scope,
        ticker=ticker,
        route={"ticker": ticker, "decision_date": day[:10], "side": row.value.get("side")},
    )


def _window(row: _Row, *, start: str, end: str, observed: bool = False) -> _Details:
    first, last = _iso_date(row.value.get(start)), _iso_date(row.value.get(end))
    name = _text(row.data.get("range"))
    return _Details(
        range=name,
        period=(first, last) if first and last else None,
        as_of=_iso_date(row.value.get("last_observation")) if observed else None,
        route={"range": name, "start": first, "end": last, **({"metric": str} if observed else {})},
    )


def _performance(row: _Row, *, twr: bool = False, observed: bool = False) -> _Details | None:
    if row.data.get("currency") != "GBP" or (twr and row.value.get("status") != "ok"):
        return None
    if twr:
        return _window(row, start="start", end="end")
    return _window(row, start="window_start", end="window_end", observed=observed)


def _research(row: _Row, *, dataset: str, path: str) -> _Details | None:
    ticker, lens = row.data.get("ticker"), row.data.get("lens")
    if ticker and lens and (row.value.get("dataset"), row.value.get("path")) == (dataset, path):
        return _Details(
            ticker=ticker,
            as_of=_iso_date(row.value.get("as_of")),
            route={"ticker": ticker, "lens": lens},
        )
    return None


def _quote_unit(row: _Row) -> str | None:
    return _price_unit(_get(row.value, "value.currency")) or next(
        (
            _price_unit(item.get("value"))
            for item in row.data["items"]
            if isinstance(item, dict)
            and item.get("dataset") == row.value.get("dataset")
            and item.get("path") in {"/currency", "/metrics/currency"}
        ),
        None,
    )


def _earnings(row: _Row, *, forecast: bool = False) -> _Details | None:
    ticker = row.data.get("ticker")
    route = {"ticker": ticker, "lens": "analyst"}
    if not ticker:
        return None
    if forecast:
        end = _iso_date(row.value.get("end"))
        if (
            end
            and row.value.get("metric") in {"eps", "revenue"}
            and row.value.get("period") in {"0q", "+1q", "0y", "+1y"}
        ):
            return _Details(
                ticker=ticker,
                subject=row.value["metric"],
                range=row.value.get("period"),
                period_end=end,
                as_of=_iso_date(row.data.get("as_of")),
                route={**route, "analystView": "forecast"},
            )
    elif row.value.get("id") and (day := _iso_date(row.value.get("date"))):
        return _Details(
            ticker=ticker,
            subject=row.value.get("fiscalPeriod"),
            as_of=day,
            route={**route, "event": "earnings", "eventId": row.value["id"], "date": day[:10]},
        )
    return None


def _calendar(row: _Row) -> _Details | None:
    value, data, args = row.value, row.data, row.args
    if not value.get("evidence_id") or value.get("status") in {"cancelled", "failed"}:
        return None
    return _Details(
        ticker=value.get("ticker"),
        subject=value.get("title_en"),
        as_of=_iso_date(value.get("source_as_of")),
        route={
            "rowCitation": "1",
            "ticker": value.get("ticker") or "MARKET",
            "event": value.get("kind"),
            "eventId": value["evidence_id"],
            "date": value.get("local_date"),
            "endDate": value.get("end_date"),
            "start": data.get("start"),
            "end": data.get("end"),
            "timezone": data.get("timezone"),
            "market": args.get("market"),
            "eventTicker": args.get("ticker"),
            "limit": args.get("limit", 10),
            "cursor": args.get("cursor", 0),
            "kinds": ",".join(args.get("kinds") or ()),
        },
    )


def _freshness(row: _Row) -> _Details | None:
    subject = row.value.get("dataset")
    if row.pointer != "/data" and row.value.get("state") not in {"fresh", "aging", "stale"}:
        return None
    ticker = row.data.get("ticker")
    return _Details(
        ticker=ticker,
        subject=subject,
        as_of=_iso_date(row.data.get("assessed_at")),
        route={"ticker": ticker, "domain": row.data.get("domain"), "dataset": subject},
    )


def _review(row: _Row, *, comparison: bool = False) -> _Details | None:
    window = row.data.get("comparison", {}) if comparison else row.data
    horizon = window.get("horizon")
    if (
        row.data.get("currency") != "GBP"
        or horizon not in {"20_sessions", "to_date"}
        or row.key not in {"before_earnings", "untraded_fall", "basket_buy"}
    ):
        return None
    as_of = _iso_date(_get(row.data, f"as_of.{row.scope}"))
    return _Details(
        range=horizon,
        as_of=as_of,
        subject=row.key,
        route={"horizon": horizon, "habit": row.key, "date": as_of},
    )


def _exposure(row: _Row, *, category: bool = False) -> _Details | None:
    dimension = row.data.get("dimension")
    subject = row.value.get("name") if category else None
    if (
        row.scope != "broker_total"
        or row.data.get("currency") != "GBP"
        or not dimension
        or (category and not subject)
    ):
        return None
    as_of = _iso_date(row.data.get("broker_as_of"))
    return _Details(
        ticker=row.value.get("ticker"),
        subject=subject,
        as_of=as_of,
        route={"dimension": dimension, "category": subject, "entityId": row.value.get("entity_id")},
    )


def _benchmark(row: _Row, *, comparison: bool = False) -> _Details | None:
    ticker = row.value.get("ticker") if comparison else None
    period = _dates(row.data.get("start"), row.data.get("end"))
    if not period or (comparison and not ticker):
        return None
    name = row.data.get("range")
    start, end = period
    return _Details(
        ticker=ticker,
        range=name,
        period=period,
        route={
            "range": name,
            "start": start,
            "end": end,
            "benchmark": ticker or row.args.get("benchmark"),
        },
    )


def _selection(row: _Row, *, daily: bool = False, ticker: str | None = None) -> _Details | None:
    start, end = ("window_start", "window_end") if daily else ("start", "end")
    period = _dates(row.data.get(start), row.data.get(end))
    if (
        row.scope != row.args.get("scope")
        or row.data.get("currency") != "GBP"
        or not period
        or period != (row.args.get("start"), row.args.get("end"))
    ):
        return None
    route = {key: row.args.get(key) for key in ("range", "view", "benchmark", "start", "end")}
    if ticker:
        from .attribution_role import BENCHMARK_BASES

        basis = row.data.get("benchmark_basis")
        currency = row.data.get("benchmark_currency")
        if (
            route["benchmark"] not in (ticker, "ALL")
            or basis not in BENCHMARK_BASES
            or not currency
        ):
            return None
        route.update(benchmark_basis=basis, benchmark_currency=currency)
    return _Details(ticker=ticker, range=route["range"], period=period, route=route)


def _fx(row: _Row, *, account: bool = False) -> _Details | None:
    scope = row.key if account else row.value.get("scope")
    ticker = row.value.get("ticker")
    if (
        row.data.get("currency") != "GBP"
        or scope not in {"invest", "isa"}
        or not (account or ticker)
    ):
        return None
    coverage = _get(row.data, f"accounts.{scope}")
    if not isinstance(coverage, dict):
        return None
    name = row.data.get("period")
    period = _dates(coverage.get("since"), coverage.get("as_of"))
    if name not in {"1D", "5D", "1M", "3M", "6M", "YTD", "1Y", "2Y", "ALL"} or not period:
        return None
    start, end = period
    return _Details(
        scope=scope,
        ticker=ticker,
        subject=row.value.get("instrument"),
        range=name,
        as_of=end,
        period=period,
        route={
            "view": "money",
            "range": name,
            "ticker": ticker,
            "start": start,
            "end": end,
        },
    )


_OVERVIEW_FIELDS = _fields(
    "GBP", "total_value_gbp", "cash_gbp", "invested_gbp", "realized_pnl_gbp", "unrealized_pnl_gbp"
)
_HOLDINGS = _Evidence(
    "holdings",
    (
        _Rows(
            "items.*",
            _holding,
            (
                _Field("ticker", "ticker"),
                _Field("quantity", "quantity"),
                _Field("current_price", lambda row: _price_unit(row.value.get("price_currency"))),
                *_fields(
                    lambda row: "GBP" if row.data.get("value_currency") == "GBP" else None,
                    "current_value_gbp",
                    "total_cost_gbp",
                    "unrealized_profit_loss_gbp",
                    "fx_impact_gbp",
                ),
            ),
        ),
    ),
    strict_numbers=True,
)
_REVIEW_FIELDS = (
    *_fields("count", "count", "evaluated"),
    _Field("effect_gbp", "GBP"),
    _Field("mean_return", "percent"),
)
_FX_FIELDS = _fields("GBP", "fx_effect_gbp", "local_price_effect_gbp", "contribution_gbp")
FACT_EVIDENCE = {
    "portfolio_overview": _Evidence(
        "account",
        (
            _Rows("", _overview, _OVERVIEW_FIELDS),
            _Rows("components.*", partial(_overview, component=True), _OVERVIEW_FIELDS),
        ),
        strict_numbers=True,
    ),
    "list_holdings": _HOLDINGS,
    "position_detail": _HOLDINGS,
    "period_performance": _Evidence(
        "account",
        (
            _Rows(
                "",
                partial(_performance, observed=True),
                _fields(
                    "GBP",
                    "opening_value_gbp",
                    "ending_value_gbp",
                    "net_contributions_gbp",
                    "period_pnl_gbp",
                    "max_money_drawdown_gbp",
                ),
            ),
            _Rows(
                "", _performance, _fields("date", "window_start", "window_end", "last_observation")
            ),
            _Rows(
                "twr",
                partial(_performance, twr=True),
                (
                    _Field("fraction", "percent", label="twr.fraction"),
                    _Field("start", "date", label="twr.start"),
                    _Field("end", "date", label="twr.end"),
                ),
            ),
        ),
        strict_numbers=True,
    ),
    "read_research_lens": _Evidence(
        "market",
        (
            _Rows(
                "items.*",
                partial(_research, dataset="technical", path="/price"),
                (_Field("value", _quote_unit, label="price", precision=4),),
            ),
            _Rows(
                "items.*",
                partial(_research, dataset="technical", path="/technical_score"),
                (_Field("value", "score", label="technical_score"),),
            ),
            _Rows(
                "items.*",
                partial(_research, dataset="fundamentals", path="/metrics"),
                (
                    _Field(
                        "value.regularMarketPrice",
                        _quote_unit,
                        label="regularMarketPrice",
                        precision=4,
                    ),
                ),
            ),
            _Rows(
                "items.*",
                partial(_research, dataset="fundamentals", path="/metrics/regularMarketPrice"),
                (_Field("value", _quote_unit, label="regularMarketPrice", precision=4),),
            ),
        ),
        access="public_research",
    ),
    "research_earnings": _Evidence(
        "financials",
        (
            _Rows(
                "report",
                _earnings,
                (
                    _Field("actual", _row_currency, basis="reported", precision=4),
                    _Field("estimate", _row_currency, basis="expected", precision=4),
                    _Field("date", "date", basis="reported"),
                    _Field("surprise", "percent", basis="reported"),
                ),
            ),
            _Rows(
                "estimates.*",
                partial(_earnings, forecast=True),
                (_Field("mean", _row_currency, basis="expected", precision=4),),
            ),
        ),
        access="public_research",
    ),
    "upcoming_events": _Evidence(
        "calendar",
        (_Rows("items.*", _calendar, _fields("date", "local_date", "local_time", "end_date")),),
    ),
    "data_freshness": _Evidence(
        "health",
        (
            _Rows("", _freshness, (_Field("assessed_at", "date"),)),
            _Rows("items.*", _freshness, (_Field("as_of", "date"),)),
        ),
    ),
    "recent_decisions": _Evidence(
        "review",
        (
            _Rows(
                "items.*",
                _decision,
                (
                    _Field("date", "date"),
                    _Field("amount_gbp", "GBP"),
                    _Field("amount", _row_currency),
                ),
            ),
        ),
    ),
    "review_patterns": _Evidence(
        "review",
        (
            _Rows("groups.*", _review, _REVIEW_FIELDS),
            _Rows("comparison.groups.*", partial(_review, comparison=True), _REVIEW_FIELDS),
        ),
        statuses=("ok",),
    ),
    "lookthrough_exposure": _Evidence(
        "exposure",
        (
            _Rows("", _exposure, (_Field("lookthrough_coverage_fraction", "percent"),)),
            _Rows(
                "items.*",
                partial(_exposure, category=True),
                (
                    _Field("weight_fraction", "percent"),
                    _Field("value_gbp", "GBP"),
                ),
            ),
        ),
    ),
    "compare_benchmarks": _Evidence(
        "market",
        (
            _Rows(
                "",
                _benchmark,
                (
                    _Field("portfolio_twr_fraction", "percent"),
                    *_fields("date", "start", "end"),
                ),
            ),
            _Rows(
                "benchmarks.*",
                partial(_benchmark, comparison=True),
                (_Field("return_fraction", "percent"),),
            ),
        ),
    ),
    "selected_money": _Evidence(
        "account",
        (_Rows("", _selection, (_Field("pnl", "GBP"), *_fields("date", "start", "end"))),),
    ),
    "selected_daily": _Evidence(
        "account",
        (
            _Rows(
                "",
                partial(_selection, daily=True),
                (
                    _Field("window_twr_fraction", "percent"),
                    *_fields("date", "window_start", "window_end", "worst_day.date"),
                    _Field("worst_day.return_fraction", "percent"),
                    *_fields("count", "observed_intervals", "total_intervals", "total_items"),
                ),
            ),
            *(
                _Rows(
                    "",
                    partial(_selection, daily=True, ticker=ticker),
                    (_Field(f"window_benchmarks.{ticker}", "percent"),),
                    source="market",
                )
                for ticker in ("VOO", "QQQ", "VT")
            ),
        ),
    ),
    "selected_fx": _Evidence(
        "holdings",
        (
            _Rows(
                "",
                _selection,
                (
                    *_fields("GBP", "fx_effect_gbp", "local_price_effect_gbp"),
                    *_fields("date", "start", "end"),
                ),
            ),
        ),
    ),
    "holding_fx_split": _Evidence(
        "holdings",
        (
            _Rows("accounts.*", partial(_fx, account=True), _FX_FIELDS),
            _Rows("items.*", _fx, _FX_FIELDS),
        ),
    ),
}


def mint_slots(
    deps: Any,
    evidence_kind: str,
    result: dict[str, Any],
    *,
    max_bytes: int = 48 * 1024,
    tool_args: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Mint registered turn facts and attach compact fact_slots within the byte budget."""
    turn_state = getattr(deps, "turn_state", None)
    data = result.get("data")
    scope = result.get("scope")
    spec = FACT_EVIDENCE.get(evidence_kind)
    snapshot_id = getattr(deps, "snapshot_id", None)
    evidence_id = result.get("evidence_id")
    quality = result.get("quality") if isinstance(result.get("quality"), dict) else {}
    if (
        turn_state is None
        or spec is None
        or result.get("status") not in spec.statuses
        or not isinstance(data, dict)
        or not snapshot_id
        or result.get("snapshot_id") != snapshot_id
        or not (isinstance(evidence_id, str) and evidence_id)
        or quality.get("failed_sources")
        or quality.get("error_category") == "integrity"
        or any(
            isinstance(issue, str) and issue.endswith("_refresh_failed")
            for issue in (quality.get("issues") or ())
        )
    ):
        return result
    public = spec.access == "public_research"
    if scope not in ({"public_research"} if public else _VALID_SCOPES):
        return result

    from .roles import ReadingEvidence
    from .tools import _bytes, _number

    allowed_scopes = getattr(deps, "allowed_scopes", None) or ()
    candidates: list[FactSlot] = []
    table: FactTable = turn_state.facts
    for group in spec.rows:
        path = tuple(group.path.split(".")) if group.path else ()
        for pointer, item in _walk(data, path, "/data"):
            row = _Row(item, data, scope, pointer, tool_args or {})
            details = group.details(row)
            if details is None:
                continue
            row_scope = details.scope if details.scope is not None else scope
            if not public and row_scope not in allowed_scopes:
                continue
            for fact in group.fields:
                unit = fact.unit(row) if callable(fact.unit) else fact.unit
                raw = _get(item, fact.path)
                if unit is None:
                    continue
                if unit == "date":
                    value = _iso_date(raw)
                elif unit == "ticker":
                    value = _text(raw)
                else:
                    value = None if spec.strict_numbers and isinstance(raw, str) else _number(raw)
                if value is None:
                    continue
                arguments = {
                    "snapshotId": snapshot_id,
                    "field": f"{pointer}/{fact.path.replace('.', '/')}",
                    **({} if public else {"scope": row_scope}),
                    **{
                        key: value(fact.path) if callable(value) else str(value)
                        for key, value in details.route.items()
                        if value not in (None, "")
                    },
                }
                evidence = ReadingEvidence(
                    source=group.source or spec.source,
                    tool=evidence_kind,
                    evidence_id=evidence_id,
                    arguments=arguments,
                )
                candidates.append(
                    FactSlot(
                        f"f{table.next_id + len(candidates)}",
                        evidence_kind,
                        fact.label or fact.path,
                        value,
                        unit,
                        row_scope,
                        evidence,
                        ticker=details.ticker,
                        range=details.range,
                        period=details.period,
                        period_end=details.period_end,
                        subject=details.subject,
                        as_of=details.as_of(fact.path)
                        if callable(details.as_of)
                        else details.as_of,
                        basis=fact.basis,
                        precision=fact.precision,
                    )
                )
    if not candidates:
        return result
    wire_summaries = [slot.wire_summary() for slot in candidates]
    low, high = 0, len(wire_summaries)
    while low < high:
        mid = (low + high + 1) // 2
        if _bytes({**result, "fact_slots": wire_summaries[:mid]}) <= max_bytes:
            low = mid
        else:
            high = mid - 1
    if low == 0:
        return result
    table.commit(candidates[:low])
    return {**result, "fact_slots": wire_summaries[:low]}


def _round_decimal(value: float | int, digits: int, *, scale: int = 1) -> Decimal:
    scaled = Decimal(str(value)) * scale
    rounded = scaled.quantize(Decimal(10) ** -digits, rounding=ROUND_HALF_UP)
    return Decimal(0) if rounded == 0 else rounded


def _trim_decimal(value: Decimal) -> str:
    text = f"{abs(value):,f}"
    body = text.rstrip("0").rstrip(".") if "." in text else text
    return f"{_MINUS_SIGN if value < 0 else ''}{body}"


def format_slot_value(slot: FactSlot, *, timezone: ZoneInfo) -> str:
    """Format a minted slot's value in its original unit with figures.ts precision."""
    if slot.unit in {"ticker", "excerpt"}:
        return str(slot.value)
    if slot.unit == "date":
        raw = str(slot.value)
        return (
            datetime.fromisoformat(raw).astimezone(timezone).strftime("%Y-%m-%d %H:%M")
            if "T" in raw
            else raw
        )
    number = float(slot.value)
    if slot.unit == "percent":
        rounded = _round_decimal(number, 2, scale=100)
        return f"{_MINUS_SIGN if rounded < 0 else ''}{abs(rounded):,.2f}%"
    if slot.unit == "quantity":
        return _trim_decimal(_round_decimal(number, 6))
    if slot.unit in {"count", "score"}:
        return _trim_decimal(_round_decimal(number, 0 if slot.unit == "count" else 2))
    digits = slot.precision or (4 if slot.field == "current_price" else 2)
    if slot.unit == "GBp":
        return f"{_trim_decimal(_round_decimal(number, digits))} GBp"
    rounded = _round_decimal(number, digits)
    sign = _MINUS_SIGN if rounded < 0 else ""
    body = f"{abs(rounded):,.{digits}f}"
    symbol = _CURRENCY_SYMBOLS.get(slot.unit)
    return f"{sign}{symbol}{body}" if symbol else f"{sign}{slot.unit} {body}"


def render_slot(slot: FactSlot, *, turn_scope: str | None, locale: str, timezone: ZoneInfo) -> str:
    """Render a slot value with an account-scope qualifier when the scope differs or is unclear."""
    text = format_slot_value(slot, timezone=timezone)
    if slot.unit in {"ticker", "date", "excerpt"}:
        return text
    if slot.scope in _SCOPE_LABELS and (turn_scope is None or slot.scope != turn_scope):
        label = _SCOPE_LABELS[slot.scope][1 if locale == "zh" else 0]
        return f"{text}（{label}）" if locale == "zh" else f"{text} ({label})"
    return text


_SENTENCE_END_RE = re.compile(r'(?:[。！？!?]+["\'”’」』)）】]*|\.+["\'”’」』)）】]*(?=\s))')
_LIST_MARKER_ONLY_RE = re.compile(r"(?:\s*\n)?[ \t]*[1-9]\d?\.")
_SLOT_RE = re.compile(r"(?<!\[)\[\[(f\d+)\]\](?!\])")
_MALFORMED_SLOT_RE = re.compile(
    r"\[\[|\]\]|\[f\d+\]|\[f\d+(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])f\d+\]"
)
_ALLOWED_OUTSIDE_DIGIT_RE = re.compile(
    r"(?m)^[ \t]*[1-9]\d?[.)](?=[ \t]+\S|\x00|[^\x00-\x7f])"
    r"|(?<![A-Za-z0-9])(?:"
    r"(?i:FY\s*(?:(?:19|20)\d{2}|\d{2})(?:\s*(?:Q[1-4]|H[12]))?)"
    r"|(?i:(?:19|20)\d{2}\s*(?:Q[1-4]|H[12]))"
    r"|(?i:(?:Q[1-4]|H[12])(?:\s+(?:19|20)\d{2})?)"
    r"|(?:19|20)\d{2}\s*财年"
    r")(?![A-Za-z0-9%％])"
)
_CHINESE_NUMERAL_UNIT_RE = re.compile(
    r"[零一二两三四五六七八九十百千万亿][ \t]*(?:英镑|镑|美元|欧元|便士|元|月|日|号|[%％]|个百分点)"
    r"|百分之"
)
_DIGIT_RE = re.compile(r"\d")
_SCOPE_COMPARISON_RE = re.compile(
    r"\b(?:vs|versus|than|compared (?:with|to))\b|高于|低于", re.IGNORECASE
)
_SCOPE_CLAUSE_RE = re.compile(
    rf"{_SCOPE_COMPARISON_RE.pattern}|[,，;；\n]|\b(?:but|while|whereas)\b|而", re.IGNORECASE
)
_SCOPE_TAIL_RE = re.compile(r"[;；]|,\s*but\b|\b(?:while|whereas)\b|而(?!是)", re.IGNORECASE)
_SCOPE_BOUNDARY_RE = re.compile(rf"{_SCOPE_CLAUSE_RE.pattern}|\band\b|和|与", re.IGNORECASE)
_SCOPE_MENTION_RE = re.compile(
    r"(?P<broker_total>全部投资账户|(?i:(?<![A-Za-z])(?:all\s+investment\s+accounts|broker[\s_]total)(?![A-Za-z])))"
    r"|(?P<household>家庭账户|(?i:(?<![A-Za-z])household(?![A-Za-z])))"
    r"|(?P<isa>(?i:(?<![A-Za-z])isa(?![A-Za-z])))"
    r"|(?P<cfd>(?i:(?<![A-Za-z])cfd(?![A-Za-z])))"
    r"|(?P<invest>投资账户|(?<![A-Za-z])Invest(?![A-Za-z])|(?i:(?<![A-Za-z])invest\s+account(?![A-Za-z])))"
)
_SCOPE_COMPARISON_TARGET_RE = re.compile(
    rf"(?:{_SCOPE_COMPARISON_RE.pattern})\s*(?:(?:the|my|your)\s+)?(?:{_SCOPE_MENTION_RE.pattern})",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class SentenceVerification:
    ok: bool
    text: str | None = None
    citations: tuple[ReadingEvidence, ...] = ()
    slot_ids: tuple[str, ...] = ()
    reason: str | None = None
    unknown_slot: str | None = field(default=None, repr=False)
    affected_slot: str | None = None
    source_text: str = ""

    def retry_feedback(self) -> str:
        if self.unknown_slot:
            return (
                f"Unknown fact slot {self.unknown_slot}. "
                "Use only fact slots from this turn without re-reading earlier selections."
            )
        return {
            "unknown_slot": "Use only fact slots from this turn without re-reading earlier selections.",
            "malformed_slot": "Use the exact [[fN]] syntax for fact slots.",
            "slot_boundary": "Write each fact slot without adjacent signs, digits, or units.",
            "unverified_number": "Use fact slots for figures and percentages. Write time windows in words.",
            "scope_mismatch": "Name only the account matching each fact slot in the sentence, without re-reading another account.",
        }.get(self.reason, "Use only verified facts.")


def split_sentences(buffer: str, *, final: bool = False) -> tuple[list[str], str]:
    """Split completed sentences from a streaming buffer, preserving inter-sentence whitespace."""
    sentences: list[str] = []
    start = 0
    for match in _SENTENCE_END_RE.finditer(buffer):
        segment = buffer[start : match.end()]
        if (start == 0 or "\n" in segment) and _LIST_MARKER_ONLY_RE.fullmatch(segment):
            continue
        if segment.strip():
            sentences.append(segment)
        start = match.end()
    remainder = buffer[start:]
    if final and remainder.strip():
        sentences.append(remainder)
    return sentences, "" if final else remainder


def _is_boundary_char(ch: str) -> bool:
    return ch.isdigit() or ch in "+-\u2212\uff0b\uff0d±%％‰‱" or unicodedata.category(ch) == "Sc"


def _has_bad_slot_boundary(segments: list[str]) -> bool:
    if any(not seg for seg in segments[1:-1]):
        return True
    for left, right in pairwise(segments):
        if left and (_is_boundary_char(left[-1]) or left[-1] == "."):
            return True
        if right and (
            _is_boundary_char(right[0])
            or (right[0] == "." and len(right) > 1 and right[1].isdigit())
        ):
            return True
    return False


def _scope_contexts(segments: list[str], slots: list[FactSlot]) -> Iterator[tuple[FactSlot, str]]:
    if not slots:
        return
    yield slots[0], segments[0]
    for (left, right), gap in zip(pairwise(slots), segments[1:-1], strict=True):
        boundary = _SCOPE_BOUNDARY_RE.search(gap)
        if left.scope == "broker_total":
            boundary = _SCOPE_CLAUSE_RE.search(gap) or boundary
        if boundary:
            yield left, gap[: boundary.start()]
            gap = gap[boundary.end() :]
        yield right, gap
    tail = _SCOPE_TAIL_RE.split(segments[-1], maxsplit=1)[0]
    yield slots[-1], _SCOPE_COMPARISON_TARGET_RE.sub(" ", tail)


def _has_scope_contradiction(segments: list[str], slots: list[FactSlot]) -> bool:
    if any(slot.scope == "public_research" for slot in slots) and any(
        _SCOPE_MENTION_RE.search(segment) for segment in segments
    ):
        return True
    for slot, context in _scope_contexts(segments, slots):
        mentions = {
            match.lastgroup for match in _SCOPE_MENTION_RE.finditer(context) if match.lastgroup
        }
        if not (mentions - {slot.scope}):
            continue
        if slot.scope == "broker_total" and len(mentions) >= 2:
            continue
        return True
    return False


def verify_sentence(
    sentence: str,
    table: FactTable,
    *,
    turn_scope: str | None,
    locale: str,
    timezone: ZoneInfo,
) -> SentenceVerification:
    """Verify slots, boundaries, outside-slot numbers, and account attribution for one sentence."""
    parts = _SLOT_RE.split(sentence)
    segments = parts[0::2]
    raw_ids = parts[1::2]
    outside = "\x00".join(segments)
    if _MALFORMED_SLOT_RE.search(outside):
        return SentenceVerification(ok=False, reason="malformed_slot")
    slots: list[FactSlot] = []
    for slot_id in raw_ids:
        slot = table.get(slot_id)
        if slot is None:
            return SentenceVerification(
                ok=False,
                reason="unknown_slot",
                unknown_slot=slot_id if len(slot_id) <= 12 else None,
            )
        slots.append(slot)
    affected = raw_ids[0] if raw_ids and len(set(raw_ids)) == 1 else None
    if _has_bad_slot_boundary(segments):
        return SentenceVerification(ok=False, reason="slot_boundary", affected_slot=affected)
    if _CHINESE_NUMERAL_UNIT_RE.search(outside) or _DIGIT_RE.search(
        _ALLOWED_OUTSIDE_DIGIT_RE.sub("", outside)
    ):
        return SentenceVerification(ok=False, reason="unverified_number")
    if _has_scope_contradiction(segments, slots):
        return SentenceVerification(ok=False, reason="scope_mismatch")
    rendered = [segments[0]]
    citations: dict[str, ReadingEvidence] = {}
    for slot, trailing in zip(slots, segments[1:], strict=True):
        rendered.append(render_slot(slot, turn_scope=turn_scope, locale=locale, timezone=timezone))
        rendered.append(trailing)
        citations.setdefault(slot.evidence.model_dump_json(), slot.evidence)
    return SentenceVerification(
        ok=True,
        text="".join(rendered),
        citations=tuple(citations.values()),
        slot_ids=tuple(dict.fromkeys(raw_ids)),
        source_text=sentence,
    )
