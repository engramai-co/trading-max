"""Per-turn fact slot minting and deterministic Hub rendering for MaxAI chat."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from itertools import pairwise
from math import isfinite
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from .roles import ReadingEvidence

_VALID_SCOPES = frozenset({"invest", "isa", "broker_total", "household", "cfd"})
_SUPPORTED_TOOLS = frozenset(
    {"portfolio_overview", "list_holdings", "position_detail", "period_performance"}
)
_OVERVIEW_MONEY_FIELDS = (
    "total_value_gbp",
    "cash_gbp",
    "invested_gbp",
    "realized_pnl_gbp",
    "unrealized_pnl_gbp",
)
_HOLDING_GBP_FIELDS = (
    "current_value_gbp",
    "total_cost_gbp",
    "unrealized_profit_loss_gbp",
    "fx_impact_gbp",
)
_PERFORMANCE_MONEY_FIELDS = (
    "opening_value_gbp",
    "ending_value_gbp",
    "net_contributions_gbp",
    "period_pnl_gbp",
    "max_money_drawdown_gbp",
)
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

    def wire_summary(self) -> dict[str, Any]:
        summary: dict[str, Any] = {
            key: value
            for key in ("id", "field", "value", "unit", "scope", "ticker", "range")
            if (value := getattr(self, key)) is not None
        }
        if self.period:
            summary["period"] = f"{self.period[0]}..{self.period[1]}"
        elif self.as_of:
            summary["as_of"] = self.as_of
        return summary


@dataclass(slots=True)
class FactTable:
    slots: dict[str, FactSlot] = field(default_factory=dict)
    next_id: int = 1

    def get(self, slot_id: str) -> FactSlot | None:
        return self.slots.get(slot_id)

    def commit(self, slots: list[FactSlot]) -> None:
        self.slots.update((slot.id, slot) for slot in slots)
        self.next_id += len(slots)


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if isfinite(value) else None


def _iso_date(value: Any) -> str | None:
    return value if isinstance(value, str) and _ISO_DATE_RE.fullmatch(value) else None


def _price_unit(unit: Any) -> str | None:
    if unit in {"GBp", "GBX", "GBx"}:
        return "GBp"
    return unit if isinstance(unit, str) and _ISO_CURRENCY_RE.fullmatch(unit) else None


def _row_as_of(row: dict[str, Any], field_name: str) -> str | None:
    primary = row.get("pnl_as_of") if "pnl" in field_name else None
    return _iso_date(primary) or _iso_date(row.get("values_as_of"))


def mint_slots(
    deps: Any,
    tool_name: str,
    result: dict[str, Any],
    *,
    max_bytes: int = 48 * 1024,
) -> dict[str, Any]:
    """Mint allowlisted turn fact slots and attach compact fact_slots within the byte budget."""
    turn_state = getattr(deps, "turn_state", None)
    data = result.get("data")
    snapshot_id = getattr(deps, "snapshot_id", None)
    evidence_id = result.get("evidence_id")
    quality = result.get("quality") if isinstance(result.get("quality"), dict) else {}
    if (
        turn_state is None
        or tool_name not in _SUPPORTED_TOOLS
        or result.get("status") not in {"ok", "partial"}
        or not isinstance(data, dict)
        or not snapshot_id
        or result.get("snapshot_id") != snapshot_id
        or not (isinstance(evidence_id, str) and evidence_id)
        or quality.get("failed_sources")
        or quality.get("error_category") == "integrity"
    ):
        return result
    source = "holdings" if tool_name in {"list_holdings", "position_detail"} else "account"
    allowed_scopes = getattr(deps, "allowed_scopes", None)
    table: FactTable = turn_state.facts
    candidates: list[FactSlot] = []

    from .roles import ReadingEvidence

    def add_slot(
        field_name: str,
        value: float | int | str,
        unit: str,
        scope: str,
        pointer: str,
        route_args: dict[str, str | None] | None = None,
        **metadata: Any,
    ) -> None:
        if allowed_scopes is not None and scope not in allowed_scopes:
            return
        arguments = {"snapshotId": snapshot_id, "scope": scope, "field": pointer}
        if route_args:
            arguments.update({key: item for key, item in route_args.items() if item})
        evidence = ReadingEvidence(
            source=source, tool=tool_name, evidence_id=evidence_id, arguments=arguments
        )
        slot_id = f"f{table.next_id + len(candidates)}"
        candidates.append(
            FactSlot(slot_id, tool_name, field_name, value, unit, scope, evidence, **metadata)
        )

    if tool_name == "portfolio_overview":
        _collect_overview(add_slot, result)
    elif tool_name in {"list_holdings", "position_detail"}:
        _collect_holdings(add_slot, data)
    else:
        _collect_performance(add_slot, result)
    if not candidates:
        return result
    wire_summaries = [slot.wire_summary() for slot in candidates]
    low, high = 0, len(wire_summaries)
    while low < high:
        mid = (low + high + 1) // 2
        encoded = json.dumps({**result, "fact_slots": wire_summaries[:mid]}, allow_nan=False)
        if len(encoded.encode("utf-8")) <= max_bytes:
            low = mid
        else:
            high = mid - 1
    if low == 0:
        return result
    table.commit(candidates[:low])
    return {**result, "fact_slots": wire_summaries[:low]}


def _collect_overview(add_slot: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    top_scope = result.get("scope")
    if data.get("currency") != "GBP" or top_scope not in _VALID_SCOPES:
        return
    components = [item for item in (data.get("components") or ()) if isinstance(item, dict)]
    single = (
        components[0] if len(components) == 1 and components[0].get("scope") == top_scope else None
    )
    rows = [(top_scope, data, "/data", single or data)]
    for index, component in enumerate(components):
        scope = component.get("scope")
        if scope in _VALID_SCOPES and component is not single:
            rows.append((scope, component, f"/data/components/{index}", component))
    for scope, row, pointer_prefix, timestamp_row in rows:
        for field_name in _OVERVIEW_MONEY_FIELDS:
            if (number := _finite_number(row.get(field_name))) is not None:
                add_slot(
                    field_name,
                    number,
                    "GBP",
                    scope,
                    f"{pointer_prefix}/{field_name}",
                    as_of=_row_as_of(timestamp_row, field_name),
                )


def _collect_holdings(add_slot: Any, data: dict[str, Any]) -> None:
    items = data.get("items") if isinstance(data.get("items"), list) else []
    value_currency_is_gbp = data.get("value_currency") == "GBP"
    for index, row in enumerate(items):
        if not isinstance(row, dict):
            continue
        ticker = row.get("ticker")
        scope = row.get("scope")
        if not isinstance(ticker, str) or not ticker or scope not in _VALID_SCOPES:
            continue
        observed_at = _iso_date(row.get("observed_at"))
        entries: list[tuple[str, Any, str]] = [("ticker", ticker, "ticker")]
        if (quantity := _finite_number(row.get("quantity"))) is not None:
            entries.append(("quantity", quantity, "quantity"))
        price = _finite_number(row.get("current_price"))
        price_unit = _price_unit(row.get("price_currency"))
        if price is not None and price_unit:
            entries.append(("current_price", price, price_unit))
        if value_currency_is_gbp:
            entries.extend(
                (field_name, amount, "GBP")
                for field_name in _HOLDING_GBP_FIELDS
                if (amount := _finite_number(row.get(field_name))) is not None
            )
        for field_name, value, unit in entries:
            add_slot(
                field_name,
                value,
                unit,
                scope,
                f"/data/items/{index}/{field_name}",
                {"ticker": ticker},
                ticker=ticker,
                as_of=observed_at,
            )


def _collect_performance(add_slot: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    scope = result.get("scope")
    if scope not in _VALID_SCOPES or data.get("currency") != "GBP":
        return
    range_name = data.get("range") if isinstance(data.get("range"), str) else None
    window_start = _iso_date(data.get("window_start"))
    window_end = _iso_date(data.get("window_end"))
    last_observation = _iso_date(data.get("last_observation"))
    window_period = (window_start, window_end) if window_start and window_end else None
    window_route = {"range": range_name, "start": window_start, "end": window_end}

    def emit(
        field_name: str,
        value: Any,
        unit: str,
        route: dict[str, str | None],
        period: tuple[str, str] | None,
        as_of: str | None = None,
    ) -> None:
        pointer = f"/data/{field_name.replace('.', '/')}"
        add_slot(
            field_name,
            value,
            unit,
            scope,
            pointer,
            route,
            range=range_name,
            period=period,
            as_of=as_of,
        )

    for field_name in _PERFORMANCE_MONEY_FIELDS:
        if (amount := _finite_number(data.get(field_name))) is not None:
            route = {**window_route, "metric": field_name}
            emit(field_name, amount, "GBP", route, window_period, last_observation)
    for field_name in ("window_start", "window_end", "last_observation"):
        if date_value := _iso_date(data.get(field_name)):
            emit(field_name, date_value, "date", window_route, window_period)
    twr = data.get("twr")
    if not isinstance(twr, dict) or twr.get("status") != "ok":
        return
    twr_start = _iso_date(twr.get("start"))
    twr_end = _iso_date(twr.get("end"))
    twr_period = (twr_start, twr_end) if twr_start and twr_end else None
    twr_route = {"range": range_name, "start": twr_start, "end": twr_end}
    if (fraction := _finite_number(twr.get("fraction"))) is not None:
        emit("twr.fraction", fraction, "percent", twr_route, twr_period)
    for key, date_value in (("start", twr_start), ("end", twr_end)):
        if date_value:
            emit(f"twr.{key}", date_value, "date", twr_route, twr_period)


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
    if slot.unit == "ticker":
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
    digits = 4 if slot.field == "current_price" else 2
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
    if slot.unit in {"ticker", "date"}:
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
_SCOPE_MENTION_RE = re.compile(
    r"(?P<broker_total>全部投资账户|(?i:(?<![A-Za-z])(?:all\s+investment\s+accounts|broker[\s_]total)(?![A-Za-z])))"
    r"|(?P<household>家庭账户|(?i:(?<![A-Za-z])household(?![A-Za-z])))"
    r"|(?P<isa>(?i:(?<![A-Za-z])isa(?![A-Za-z])))"
    r"|(?P<cfd>(?i:(?<![A-Za-z])cfd(?![A-Za-z])))"
    r"|(?P<invest>投资账户|(?<![A-Za-z])Invest(?![A-Za-z])|(?i:(?<![A-Za-z])invest\s+account(?![A-Za-z])))"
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
            return f"Unknown fact slot {self.unknown_slot}."
        return {
            "unknown_slot": "Use only fact slots from this turn.",
            "malformed_slot": "Use the exact [[fN]] syntax for fact slots.",
            "slot_boundary": "Write each fact slot without adjacent signs, digits, or units.",
            "unverified_number": "Use fact slots for figures and percentages.",
            "scope_mismatch": "Use fact slots for the account named in the sentence.",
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


def _has_scope_contradiction(segments: list[str], slots: list[FactSlot]) -> bool:
    for prefix, slot in zip(segments, slots, strict=False):
        mentions = {
            match.lastgroup for match in _SCOPE_MENTION_RE.finditer(prefix) if match.lastgroup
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
