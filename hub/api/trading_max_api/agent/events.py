"""Read dated evidence from a single publication with account-scoped trades."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from itertools import chain
from typing import Any, Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

from exchange_calendars.errors import CalendarError
from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError
from trading_max.infrastructure.artifacts import ArtifactIntegrityError
from trading_max.infrastructure.snapshots import SnapshotIntegrityError
from trading_max.research.assistant_projection import canonical_article_references
from trading_max.research.calendar import market_calendar
from trading_max.research.calendars.events import window_bounds
from trading_max.research.calendars.refresh import MACRO_KEY
from trading_max.research.listing import LONDON, broker_listing
from trading_max.research.news import NEWS_KEY, NEWS_STATUS_KEY, web_url
from trading_max.stage_timing import stage, staged

from ..research_listing import PinnedListing
from .cache import TurnSnapshotCache, turn_cache
from .tools import (
    ANALYST,
    CFD_LEDGER,
    CODE_SCOPE,
    COVERAGE,
    EARNINGS,
    FINANCIALS,
    FUNDAMENTALS,
    TECHNICAL,
    CalendarDay,
    Context,
    Json,
    Paged,
    Scoped,
    Ticker,
    _number,
    _position_rows,
    _Read,
    _rows,
    _short_id,
)

MARKERS = "account/trade_markers.json"
FUND_PRICES = "research/fund_prices.json"
YAHOO = "Yahoo Finance"


MARKET_ZONES = {
    "US": "America/New_York",
    "GB": "Europe/London",
    "EA": "Europe/Paris",
    "HK": "Asia/Hong_Kong",
    "JP": "Asia/Tokyo",
    "KR": "Asia/Seoul",
}


ReleaseMarket = Literal["US", "GB", "EA", "JP", "HK", "KR"]


class EventArgs(Scoped, Paged):
    market: ReleaseMarket | None = Field(default=None, exclude_if=lambda value: value is None)
    start: CalendarDay
    end: CalendarDay
    ticker: Ticker | None = None

    @model_validator(mode="after")
    def window(self):
        days = (date.fromisoformat(self.end) - date.fromisoformat(self.start)).days
        if self.start <= date.min.isoformat() or self.end >= date.max.isoformat():
            raise ValueError("Dates are outside the supported calendar range.")
        if not 0 <= days <= 365:
            raise PydanticCustomError(
                "calendar_window_bounds", "Choose an ordered window of at most 366 calendar days."
            )
        return self


EventKind = Literal["macro", "earnings", "dividend", "exchange"]
TimelineKind = Literal["news", "filing", "own_trade", "earnings", "dividend", "rating_change"]
_EVENT_KIND_GROUPS = {
    "ex_dividend": "dividend",
    "dividend_pay": "dividend",
    "holiday": "exchange",
    "half_day": "exchange",
}


class UpcomingEventArgs(EventArgs):
    kinds: list[EventKind] | None = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        description="Only return these calendar categories. Use macro for economic releases.",
    )


class TimelineEventArgs(EventArgs):
    kinds: list[TimelineKind] | None = Field(
        default=None, min_length=1, exclude_if=lambda value: value is None
    )


def _stamp(raw):
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            return datetime.fromtimestamp(raw, UTC).isoformat()
        except (ValueError, OverflowError, OSError):
            return None
    if isinstance(raw, str):
        try:
            return (
                datetime.fromisoformat(raw).isoformat()
                if len(raw) > 10
                else date.fromisoformat(raw).isoformat()
            )
        except ValueError:
            return None
    return None


def _entry(kind, title, zh, raw, *, ticker=None, publisher=YAHOO, url=None, end=None, **extra):
    stamp = _stamp(raw)
    if not stamp or not isinstance(title, str) or not title:
        return None
    instant = datetime.fromisoformat(stamp) if len(stamp) > 10 else None
    return dict(
        kind=kind,
        title_en=title[:320],
        title_zh=zh[:320],
        date=stamp[:10],
        end_date=end,
        instant=instant.isoformat() if instant and instant.utcoffset() is not None else None,
        ticker=ticker,
        publisher=publisher,
        source_url=web_url(url),
        **extra,
    )


def _indexed(payload):
    payload = payload or {}
    return {
        str(r.get("ticker", "")).upper(): r
        for r in _rows(payload.get("rows", payload.get("fundamentals")))
    }


def _security_entry(ticker, kind, title, zh, raw, **kw):
    url = "https://finance.yahoo.com/quote/" + quote(ticker, safe="") + "/"
    return _entry(kind, title, zh, raw, ticker=ticker, url=kw.pop("url", url), **kw)


def listed_dividends(ticker, cal, metrics, evidence):
    for key, metric, kind, en, zh in [
        ("Ex-Dividend Date", "exDividendDate", "ex_dividend", "Ex-dividend date", "除息日"),
        ("Dividend Date", "dividendDate", "dividend_pay", "Dividend payment date", "派息日"),
    ]:
        stamp = _stamp(cal.get(key)) or _stamp(metrics.get(metric))
        if stamp:
            yield _security_entry(ticker, kind, en, zh, stamp[:10])
    yield from _reported_dividends(ticker, evidence)


def _reported_dividends(ticker, evidence):
    for r in _rows(evidence.get("dividends")):
        yield _security_entry(
            ticker,
            "dividend",
            "Dividend",
            "股息",
            r.get("date"),
            amount=_number(r.get("amount")),
            currency=r.get("currency"),
            unit="per_share",
            basis=r.get("basis"),
        )


def listed_headlines(ticker, rows):
    for row in rows:
        url_value = web_url(row.get("url"))
        if not url_value or not (row.get("publisher") or row.get("source")):
            continue
        yield _security_entry(
            ticker,
            "news",
            row.get("title"),
            row.get("title") or "",
            row.get("instant") or row.get("publishedAt") or row.get("date"),
            url=url_value,
            publisher=row.get("publisher") or row.get("source"),
            provider_id=row.get("id") if row.get("id") != url_value else None,
            role="lead",
        )


def _public(ticker, data, upcoming):
    def add(kind, title, zh, raw, **kw):
        return _security_entry(ticker, kind, title, zh, raw, **kw)

    analyst = data[ANALYST].get(ticker, {}).get("analyst", {})
    recorded = set()
    for e in _rows(analyst.get("earningsEvents")):
        recorded.add(e.get("date"))
        if upcoming and e.get("status") == "reported":
            continue
        currency = e.get("currency") or e.get("epsCurrency")
        yield add(
            "earnings",
            "Earnings",
            "业绩公布",
            e.get("instant") or e.get("date"),
            **({"research_event_id": e["id"]} if e.get("id") else {}),
            status=e.get("status"),
            estimated_eps=_number(e.get("estimatedEps")) if currency else None,
            actual_eps=_number(e.get("actualEps")) if currency else None,
            currency_missing=e.get("epsCurrencyMissing")
            or (
                not currency
                and any(_number(e.get(k)) is not None for k in ("estimatedEps", "actualEps"))
            ),
            fiscal_period=e.get("fiscalPeriod"),
            source_as_of=e.get("asOf") or analyst.get("asOf"),
            currency=currency,
            unit="per_share",
        )
    cal = data[EARNINGS].get(ticker, {}).get("calendar", {})
    raw_days = cal.get("Earnings Date")
    values = raw_days if isinstance(raw_days, list) else [raw_days]
    days = sorted({v[:10] for v in values if isinstance(v, str) and _stamp(v)})
    if days and not any(days[0] <= d <= days[-1] for d in recorded if d):
        yield add(
            "earnings",
            "Estimated earnings date",
            "预计业绩公布",
            days[0],
            end=days[-1] if len(days) > 1 else None,
            status="provider-estimate",
        )
    fundamental = data[FUNDAMENTALS].get(ticker, {})
    metrics = fundamental.get("metrics") or fundamental.get("info") or {}
    evidence = data.get(FINANCIALS, {}).get(ticker, {}).get("financials", {}).get("evidence", {})
    yield from listed_dividends(ticker, cal, metrics, {} if upcoming else evidence)
    if upcoming:
        return
    for r in _rows(analyst.get("upgradesDowngrades")):
        firm = r.get("Firm") or r.get("firm")
        if not firm:
            continue
        stamp = _stamp(r.get("epochGradeDate")) or _stamp(
            r.get("GradeDate") or r.get("gradeDate") or r.get("index")
        )
        if stamp and len(stamp) > 10 and datetime.fromisoformat(stamp).utcoffset() is None:
            stamp = datetime.fromisoformat(stamp).replace(tzinfo=UTC).isoformat()
        yield add(
            "rating_change",
            "Analyst rating update",
            "分析师评级变动",
            stamp,
            firm=firm,
            action=r.get("Action") or r.get("action"),
            from_grade=r.get("FromGrade") or r.get("fromGrade"),
            to_grade=r.get("ToGrade") or r.get("toGrade"),
        )
    for r in _rows(evidence.get("filings")):
        yield add(
            "filing",
            r.get("title") or r.get("form") or "Filing",
            "监管披露",
            r.get("date"),
            url=r.get("url"),
            publisher="SEC",
            form=r.get("form"),
            reference=r.get("accession") or r.get("id"),
        )
    yield from listed_headlines(ticker, _headline_rows(data, ticker))


def prior_decision_events(read: _Read, listing: str | None, day: str, first_fill: str | None):
    """The latest verified item of each kind, from the selected listing and before its first fill."""
    trade_day = date.fromisoformat(day)
    if not listing or trade_day <= date.min + timedelta(days=8):
        return None
    cutoff = datetime.fromisoformat(first_fill) if first_fill else None
    cutoff = (
        cutoff.astimezone(UTC)
        if cutoff and cutoff.tzinfo
        else datetime.combine(trade_day, time.min, UTC)
    )
    start = cutoff - timedelta(days=7)
    data = {
        ANALYST: _indexed(read.read(ANALYST)),
        FINANCIALS: _indexed(read.read(FINANCIALS)),
        NEWS_KEY: (read.read(NEWS_KEY) or {}).get("securities", {}),
        EARNINGS: {},
        FUNDAMENTALS: {},
    }
    latest = {}
    for item in _public(listing, data, upcoming=False):
        if not item:
            continue
        kind = item["kind"]
        if kind not in {"news", "rating_change"} and not (
            kind == "earnings" and item.get("status") == "reported"
        ):
            continue
        if item["instant"]:
            stamp = datetime.fromisoformat(item["instant"])
            if kind == "news" and stamp.astimezone(UTC).date() >= trade_day:
                continue
            if not start <= stamp < cutoff:
                continue
            local_date = stamp.astimezone(read.deps.timezone).date()
        else:
            local_date = date.fromisoformat(item["date"])
            if kind == "news" and local_date >= trade_day:
                continue
            stamp = datetime.combine(local_date, time.min, UTC)
            if local_date < start.date() or stamp + timedelta(hours=36) > cutoff:
                continue
        if kind not in latest or latest[kind][0] < stamp:
            fields = {
                k: item[k]
                for k in (
                    "kind",
                    "firm",
                    "to_grade",
                    "title_en",
                    "title_zh",
                    "publisher",
                    "source_url",
                )
                if k in item
            }
            if kind != "news":
                fields["record_id"] = _published_row(read.deps.snapshot_id, item, None)[
                    "evidence_id"
                ]
            latest[kind] = (stamp, {**fields, "local_date": local_date.isoformat()})
    return [item for _, item in latest.values()]


def _headline_rows(data, ticker):
    headlines = data[NEWS_KEY].get(ticker, {}).get("items", [])
    evidence = data.get(FINANCIALS, {}).get(ticker, {}).get("financials", {}).get("evidence", {})
    return chain(headlines, _rows(evidence.get("news")))


def headline_stories(articles, raw_rows):
    references = canonical_article_references(raw_rows) if articles else {}
    headlines = {}
    for row in articles:
        identity = references.get(row["source_url"], row["source_url"])
        story = headlines.get(identity)
        if story is None:
            story = headlines[identity] = {**row, "reference": identity, "tickers": []}
        elif row["instant"] and not story["instant"]:
            story.update(row)
        if row["ticker"] not in story["tickers"]:
            story["tickers"].append(row["ticker"])
    return list(headlines.values())


def _market_days(names, start, end, issues):
    for name in sorted(names):
        try:
            cal = market_calendar(name, start.year, end.year)
        except (CalendarError, ValueError, OverflowError):
            issues.append("exchange_calendar_unavailable")
            continue
        early = {v.date() for v in cal.early_closes}
        day = start
        while day <= end:
            if day in early:
                yield _entry(
                    "half_day",
                    f"{name} early close",
                    f"{name} 提早收市",
                    cal.session_close(day.isoformat()).isoformat(),
                    publisher="exchange_calendars",
                    market=name,
                    timezone=str(cal.tz),
                )
            elif cal.weekmask[day.weekday()] == "1" and not cal.is_session(day.isoformat()):
                yield _entry(
                    "holiday",
                    f"{name} market holiday",
                    f"{name} 休市",
                    day.isoformat(),
                    publisher="exchange_calendars",
                    market=name,
                    timezone=str(cal.tz),
                )
            day += timedelta(days=1)


def _listing_symbol(listing):
    if isinstance(listing, str) and listing.startswith(("LSE:", "US:")):
        market, symbol = listing.split(":", 1)
        return symbol + ".L" if market == LONDON else symbol
    return None


def _listing(row):
    return _listing_symbol(broker_listing(row.get("broker_ticker"))) or row["ticker"].upper()


def _trade_symbol(read, args, issues, listing, ticker, raw, *, marker_ticker=None):
    resolved = _listing_symbol(listing)
    if not args.ticker:
        return resolved or ticker
    if resolved:
        return resolved if resolved == args.ticker else None
    stamp = _stamp(raw)
    if stamp and {ticker, marker_ticker} & {args.ticker, args.ticker.removesuffix(".L")}:
        instant = datetime.fromisoformat(stamp)
        day = (
            instant.astimezone(read.deps.timezone).date().isoformat()
            if instant.tzinfo
            else stamp[:10]
        )
        if args.start <= day <= args.end:
            issues.append("trade_listing_unresolved")
    return None


def _trades(read, args, codes, issues, keys):
    accounts = {CODE_SCOPE[c] for c in codes}
    if accounts & {"invest", "isa"}:
        markers = read.read(MARKERS)
        keys.append(MARKERS)
        if markers is None:
            issues.append("trade_markers_unavailable")
        for row in _rows((markers or {}).get("rows")):
            ticker = row.get("ticker")
            scoped_fills = (f for f in _rows(row.get("fills")) if f.get("account") in accounts)
            for index, fill in enumerate(scoped_fills):
                instrument = fill.get("broker_ticker")
                listing = broker_listing(instrument)
                fill_ticker = _trade_symbol(
                    read,
                    args,
                    issues,
                    listing,
                    instrument.upper() if instrument else ticker,
                    fill.get("at"),
                    marker_ticker=ticker,
                )
                if fill_ticker:
                    yield _entry(
                        "own_trade",
                        "Broker fill",
                        "账户成交",
                        fill.get("at"),
                        ticker=fill_ticker,
                        publisher="Trading 212",
                        account=fill["account"],
                        listing_verified=bool(_listing_symbol(listing)),
                        side=fill.get("side"),
                        quantity=_number(fill.get("quantity")),
                        amount=_number(fill.get("amount")),
                        currency=fill.get("currency"),
                        reference=str(index),
                    )
            if (
                not row.get("fills")
                and args.ticker
                and args.ticker.removesuffix(".L") == ticker
                and args.start <= str(row.get("date") or "") <= args.end
                and accounts.intersection(row.get("accounts") or [])
            ):
                issues.append("trade_listing_unresolved")
            if (
                not row.get("fills")
                and not args.ticker
                and row.get("accounts")
                and set(row["accounts"]) <= accounts
            ):
                yield _entry(
                    "own_trade",
                    "Daily trade marker",
                    "当日交易记录",
                    row.get("date"),
                    ticker=ticker,
                    publisher="Trading 212",
                    listing_verified=False,
                    side=row.get("kind"),
                )
    if "C" in codes:
        ledger = read.read(CFD_LEDGER)
        keys.append(CFD_LEDGER)
        if ledger is None:
            issues.append("cfd_ledger_unavailable")
        for row in _rows((ledger or {}).get("events")):
            ticker = row.get("symbol")
            if row.get("record_type") in {"Closed position", "closed_position"} or (
                row.get("record_type") == "Order" and row.get("order_status") == "EXECUTED"
            ):
                listing = broker_listing(row.get("instrument")) or broker_listing(ticker)
                ticker = _trade_symbol(read, args, issues, listing, ticker, row.get("occurred_at"))
                if not ticker:
                    continue
                yield _entry(
                    "own_trade",
                    "Imported CFD trade",
                    "已导入的差价合约交易",
                    row.get("occurred_at"),
                    ticker=ticker,
                    publisher="Trading 212",
                    account="cfd",
                    listing_verified=bool(listing),
                    side=row.get("direction"),
                    quantity=_number(row.get("units")),
                )


def _macros(payload, start, end, issues):
    events = {}
    revisions = {}
    for name, source in payload.get("sources", {}).items():
        if source.get("error"):
            issues.append(f"{name}_refresh_failed")
        as_of = source.get("as_of")
        stamp = _stamp(as_of)
        observed = datetime.fromisoformat(stamp) if stamp else None
        if observed is None or observed.tzinfo is None:
            observed = datetime.min.replace(tzinfo=UTC)
        for row in _rows(source.get("events")):
            result = {
                **row,
                "kind": "macro",
                "ticker": None,
                "reference": row["id"],
                "source_as_of": as_of,
            }
            revision = (observed, row["status"] == "cancelled")
            if row["id"] not in revisions or revision > revisions[row["id"]]:
                revisions[row["id"]] = revision
                events[row["id"]] = result
    joint_days = {
        e["date"]
        for e in events.values()
        if e["publisher"] == "Bureau of Economic Analysis"
        and "international trade in goods and services" in e["title_en"].lower()
    }
    return [
        e
        for e in events.values()
        if window_bounds(e["date"], e.get("end_date"))[0] <= end
        and window_bounds(e["date"], e.get("end_date"))[1] >= start
        and not (
            e["publisher"] == "U.S. Census Bureau"
            and e["date"] in joint_days
            and "international trade in goods and services" in e["title_en"].lower()
        )
    ]


def _published_row(snapshot_id, row, local):
    row = {k: v for k, v in row.items() if k != "currency_missing"}
    identity = (
        ["news", row["reference"]]
        if row["kind"] == "news"
        else {key: value for key, value in row.items() if key != "research_event_id"}
    )
    return {
        **row,
        "evidence_id": _short_id("ev_", [snapshot_id, identity]),
        "local_date": local.date().isoformat() if local else row["date"],
        "local_time": local.isoformat() if local else None,
    }


def cited_holding_event(deps, ticker, kind, event_id, research_event_id):
    """Resolve a publication's exact security event without reading the account calendar."""
    args = Scoped(scope="broker_total")
    read = _Read(deps, "upcoming_events", args, args.scope)
    if kind == "macro" and ticker == "MARKET":
        entries = _macros(read.read(MACRO_KEY) or {}, "0001-01-01", "9999-12-31", [])
    elif kind == "dividend":
        financials = _indexed(read.read(FINANCIALS)).get(ticker, {}).get("financials", {})
        entries = _reported_dividends(ticker, financials.get("evidence", {}))
    else:
        data = {
            key: _indexed(read.read(key)) for key in (ANALYST, EARNINGS, FUNDAMENTALS, FINANCIALS)
        }
        data[NEWS_KEY] = {}
        entries = _public(ticker, data, upcoming=False)
    for row in entries:
        if not row or row["kind"] != kind:
            continue
        local = (
            datetime.fromisoformat(row["instant"]).astimezone(deps.timezone)
            if row.get("instant")
            else None
        )
        item = _published_row(deps.snapshot_id, row, local)
        if event_id == item["evidence_id"] or (
            research_event_id and research_event_id == item.get("research_event_id")
        ):
            return item
    return None


_UNIQUE_KINDS = frozenset({"macro", "news", "holiday", "half_day"})


@dataclass(frozen=True, slots=True)
class _EventBucket:
    key: tuple[str, str, str]
    size: int
    entries: tuple[tuple[dict, datetime | None], ...]
    materialized: tuple[dict, ...] | None = None


@dataclass(frozen=True, slots=True)
class _EventBucketIndex:
    buckets: tuple[_EventBucket, ...]
    total_items: int
    keys: tuple[str, ...]
    issues: tuple[str, ...]
    integrity_keys: tuple[str, ...]


def _outside_pad(raw, pad_start: str, pad_end: str, pad_start_ts: float, pad_end_ts: float) -> bool:
    if isinstance(raw, str):
        if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
            day = raw[:10]
            return day < pad_start or day > pad_end
        return False
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return raw < pad_start_ts or raw > pad_end_ts
    return False


def _clamp_date_offset(day: date, delta_days: int) -> date:
    if delta_days < 0:
        min_allowed = date.min + timedelta(days=-delta_days)
        return date.min if day <= min_allowed else day + timedelta(days=delta_days)
    max_allowed = date.max - timedelta(days=delta_days)
    return date.max if day >= max_allowed else day + timedelta(days=delta_days)


class _IndexedRows:
    __slots__ = ("_offsets", "_rows")

    def __init__(self, rows: list[dict], offsets: dict[str, int]) -> None:
        self._rows = rows
        self._offsets = offsets

    def get(self, symbol: str, default=None):
        idx = self._offsets.get(symbol)
        return self._rows[idx] if idx is not None else default

    def keys(self):
        return self._offsets.keys()


def _build_row_offsets(rows: list[dict]) -> dict[str, int]:
    return {str(r.get("ticker", "")).upper(): idx for idx, r in enumerate(rows)}


def _cached_indexed(
    read: _Read, key: str, cache: TurnSnapshotCache | None
) -> tuple[dict | None, _IndexedRows]:
    raw = read.read(key)
    if raw is None:
        return None, _IndexedRows([], {})
    rows = _rows(raw.get("rows", raw.get("fundamentals")))
    if cache is not None and cache.enabled and read.deps.snapshot_id:
        offsets = cache.derived(
            ("events_row_offsets", read.deps.snapshot_id, key),
            lambda: _build_row_offsets(rows),
            depends_on=(("json", read.deps.snapshot_id, key),),
        )
    else:
        offsets = _build_row_offsets(rows)
    return raw, _IndexedRows(rows, offsets)


def _macro_table(
    payload: dict,
) -> tuple[list[tuple[str, str, str | None, str, int, str | None]], tuple[str, ...]]:
    revisions: dict[str, tuple[tuple[datetime, bool], str, int, dict, str | None]] = {}
    source_issues: list[str] = []
    for name, source in payload.get("sources", {}).items():
        if source.get("error"):
            source_issues.append(f"{name}_refresh_failed")
        as_of = source.get("as_of")
        stamp = _stamp(as_of)
        observed = datetime.fromisoformat(stamp) if stamp else None
        if observed is None or observed.tzinfo is None:
            observed = datetime.min.replace(tzinfo=UTC)
        raw_events = source.get("events")
        if not isinstance(raw_events, list):
            continue
        for idx, row in enumerate(raw_events):
            if not isinstance(row, dict):
                continue
            row_id = row["id"]
            revision = (observed, row["status"] == "cancelled")
            prev = revisions.get(row_id)
            if prev is None or revision > prev[0]:
                revisions[row_id] = (revision, name, idx, row, as_of)
    joint_days = {
        row["date"]
        for _, _, _, row, _ in revisions.values()
        if row["publisher"] == "Bureau of Economic Analysis"
        and "international trade in goods and services" in row["title_en"].lower()
    }
    records: list[tuple[str, str, str | None, str, int, str | None]] = []
    for _, source_name, idx, row, as_of in revisions.values():
        if (
            row["publisher"] == "U.S. Census Bureau"
            and row["date"] in joint_days
            and "international trade in goods and services" in row["title_en"].lower()
        ):
            continue
        first, last = window_bounds(row["date"], row.get("end_date"))
        records.append((first, last, row.get("market"), source_name, idx, as_of))
    return records, tuple(source_issues)


def _cached_macro_table(
    read: _Read, payload: dict, cache: TurnSnapshotCache | None
) -> tuple[list[tuple[str, str, str | None, str, int, str | None]], tuple[str, ...]]:
    if cache is not None and cache.enabled and read.deps.snapshot_id:
        return cache.derived(
            ("events_macro_offsets", read.deps.snapshot_id),
            lambda: _macro_table(payload),
            depends_on=(("json", read.deps.snapshot_id, MACRO_KEY),),
        )
    return _macro_table(payload)


def _macros_windowed(
    payload: dict,
    records: list[tuple[str, str, str | None, str, int, str | None]],
    start: str,
    end: str,
    market: str | None,
):
    sources = payload.get("sources", {})
    for first, last, row_market, source_name, idx, as_of in records:
        if market and row_market != market:
            continue
        if first <= end and last >= start:
            row = sources[source_name]["events"][idx]
            yield {
                **row,
                "kind": "macro",
                "ticker": None,
                "reference": row["id"],
                "source_as_of": as_of,
            }


def _market_days_fast(names, start: date, end: date, issues: list[str]):
    for name in sorted(names):
        try:
            cal = market_calendar(name, start.year, end.year)
        except (CalendarError, ValueError, OverflowError):
            issues.append("exchange_calendar_unavailable")
            continue
        tz_str = str(cal.tz)
        early = {v.date() for v in cal.early_closes if start <= v.date() <= end}
        sessions = {s.date() for s in cal.sessions_in_range(start.isoformat(), end.isoformat())}
        weekmask = cal.weekmask
        day = start
        one_day = timedelta(days=1)
        while day <= end:
            if day in early:
                yield _entry(
                    "half_day",
                    f"{name} early close",
                    f"{name} 提早收市",
                    cal.session_close(day.isoformat()).isoformat(),
                    publisher="exchange_calendars",
                    market=name,
                    timezone=tz_str,
                )
            elif weekmask[day.weekday()] == "1" and day not in sessions:
                yield _entry(
                    "holiday",
                    f"{name} market holiday",
                    f"{name} 休市",
                    day.isoformat(),
                    publisher="exchange_calendars",
                    market=name,
                    timezone=tz_str,
                )
            if day == end:
                break
            day += one_day


def _public_windowed(
    ticker: str,
    data: dict,
    upcoming: bool,
    pad_start: str,
    pad_end: str,
    pad_start_ts: float,
    pad_end_ts: float,
    issues: list[str],
):
    def add(kind, title, zh, raw, **kw):
        return _security_entry(ticker, kind, title, zh, raw, **kw)

    analyst = data.get(ANALYST, {}).get(ticker, {}).get("analyst", {})
    recorded = set()
    for e in _rows(analyst.get("earningsEvents")):
        recorded.add(e.get("date"))
        if upcoming and e.get("status") == "reported":
            continue
        currency = e.get("currency") or e.get("epsCurrency")
        currency_missing = e.get("epsCurrencyMissing") or (
            not currency
            and any(_number(e.get(k)) is not None for k in ("estimatedEps", "actualEps"))
        )
        raw_when = e.get("instant") or e.get("date")
        if _outside_pad(raw_when, pad_start, pad_end, pad_start_ts, pad_end_ts):
            if currency_missing and _stamp(raw_when):
                issues.append("earnings_currency_unavailable")
            continue
        entry = add(
            "earnings",
            "Earnings",
            "业绩公布",
            raw_when,
            **({"research_event_id": e["id"]} if e.get("id") else {}),
            status=e.get("status"),
            estimated_eps=_number(e.get("estimatedEps")) if currency else None,
            actual_eps=_number(e.get("actualEps")) if currency else None,
            currency_missing=currency_missing,
            fiscal_period=e.get("fiscalPeriod"),
            source_as_of=e.get("asOf") or analyst.get("asOf"),
            currency=currency,
            unit="per_share",
        )
        if entry and entry.pop("currency_missing", False):
            issues.append("earnings_currency_unavailable")
        yield entry
    cal = data.get(EARNINGS, {}).get(ticker, {}).get("calendar", {})
    raw_days = cal.get("Earnings Date")
    values = raw_days if isinstance(raw_days, list) else [raw_days]
    days = sorted({v[:10] for v in values if isinstance(v, str) and _stamp(v)})
    if days and not any(days[0] <= d <= days[-1] for d in recorded if d):
        yield add(
            "earnings",
            "Estimated earnings date",
            "预计业绩公布",
            days[0],
            end=days[-1] if len(days) > 1 else None,
            status="provider-estimate",
        )
    fundamental = data.get(FUNDAMENTALS, {}).get(ticker, {})
    metrics = fundamental.get("metrics") or fundamental.get("info") or {}
    evidence = data.get(FINANCIALS, {}).get(ticker, {}).get("financials", {}).get("evidence", {})
    for key, metric, kind, en, zh in [
        ("Ex-Dividend Date", "exDividendDate", "ex_dividend", "Ex-dividend date", "除息日"),
        ("Dividend Date", "dividendDate", "dividend_pay", "Dividend payment date", "派息日"),
    ]:
        stamp = _stamp(cal.get(key)) or _stamp(metrics.get(metric))
        if stamp:
            yield add(kind, en, zh, stamp[:10])
    if upcoming:
        return
    for r in _rows(evidence.get("dividends")):
        raw_day = r.get("date")
        if _outside_pad(raw_day, pad_start, pad_end, pad_start_ts, pad_end_ts):
            continue
        yield add(
            "dividend",
            "Dividend",
            "股息",
            raw_day,
            amount=_number(r.get("amount")),
            currency=r.get("currency"),
            unit="per_share",
            basis=r.get("basis"),
        )
    for r in _rows(analyst.get("upgradesDowngrades")):
        firm = r.get("Firm") or r.get("firm")
        if not firm:
            continue
        raw_epoch = r.get("epochGradeDate")
        raw_grade = r.get("GradeDate") or r.get("gradeDate") or r.get("index")
        if (
            raw_epoch is not None
            and _outside_pad(raw_epoch, pad_start, pad_end, pad_start_ts, pad_end_ts)
            and (
                raw_grade is None
                or _outside_pad(raw_grade, pad_start, pad_end, pad_start_ts, pad_end_ts)
            )
        ):
            continue
        if raw_epoch is None and _outside_pad(
            raw_grade, pad_start, pad_end, pad_start_ts, pad_end_ts
        ):
            continue
        stamp = _stamp(raw_epoch) or _stamp(raw_grade)
        if stamp and len(stamp) > 10 and datetime.fromisoformat(stamp).utcoffset() is None:
            stamp = datetime.fromisoformat(stamp).replace(tzinfo=UTC).isoformat()
        yield add(
            "rating_change",
            "Analyst rating update",
            "分析师评级变动",
            stamp,
            firm=firm,
            action=r.get("Action") or r.get("action"),
            from_grade=r.get("FromGrade") or r.get("fromGrade"),
            to_grade=r.get("ToGrade") or r.get("toGrade"),
        )
    for r in _rows(evidence.get("filings")):
        raw_day = r.get("date")
        if _outside_pad(raw_day, pad_start, pad_end, pad_start_ts, pad_end_ts):
            continue
        yield add(
            "filing",
            r.get("title") or r.get("form") or "Filing",
            "监管披露",
            raw_day,
            url=r.get("url"),
            publisher="SEC",
            form=r.get("form"),
            reference=r.get("accession") or r.get("id"),
        )
    yield from listed_headlines(ticker, _headline_rows(data, ticker))


def _trades_windowed(
    read: _Read,
    args: EventArgs,
    codes: set[str],
    issues: list[str],
    keys: list[str],
    pad_start: str,
    pad_end: str,
    pad_start_ts: float,
    pad_end_ts: float,
):
    accounts = {CODE_SCOPE[c] for c in codes}
    if accounts & {"invest", "isa"}:
        markers = read.read(MARKERS)
        keys.append(MARKERS)
        if markers is None:
            issues.append("trade_markers_unavailable")
        for row in _rows((markers or {}).get("rows")):
            ticker = row.get("ticker")
            scoped_fills = (f for f in _rows(row.get("fills")) if f.get("account") in accounts)
            for index, fill in enumerate(scoped_fills):
                raw_at = fill.get("at")
                if _outside_pad(raw_at, pad_start, pad_end, pad_start_ts, pad_end_ts):
                    continue
                instrument = fill.get("broker_ticker")
                listing = broker_listing(instrument)
                fill_ticker = _trade_symbol(
                    read,
                    args,
                    issues,
                    listing,
                    instrument.upper() if instrument else ticker,
                    raw_at,
                    marker_ticker=ticker,
                )
                if fill_ticker:
                    yield _entry(
                        "own_trade",
                        "Broker fill",
                        "账户成交",
                        raw_at,
                        ticker=fill_ticker,
                        publisher="Trading 212",
                        account=fill["account"],
                        listing_verified=bool(_listing_symbol(listing)),
                        side=fill.get("side"),
                        quantity=_number(fill.get("quantity")),
                        amount=_number(fill.get("amount")),
                        currency=fill.get("currency"),
                        reference=str(index),
                    )
            row_date = row.get("date")
            if (
                not row.get("fills")
                and args.ticker
                and args.ticker.removesuffix(".L") == ticker
                and args.start <= str(row_date or "") <= args.end
                and accounts.intersection(row.get("accounts") or [])
            ):
                issues.append("trade_listing_unresolved")
            if (
                not row.get("fills")
                and not args.ticker
                and row.get("accounts")
                and set(row["accounts"]) <= accounts
                and not _outside_pad(row_date, pad_start, pad_end, pad_start_ts, pad_end_ts)
            ):
                yield _entry(
                    "own_trade",
                    "Daily trade marker",
                    "当日交易记录",
                    row_date,
                    ticker=ticker,
                    publisher="Trading 212",
                    listing_verified=False,
                    side=row.get("kind"),
                )
    if "C" in codes:
        ledger = read.read(CFD_LEDGER)
        keys.append(CFD_LEDGER)
        if ledger is None:
            issues.append("cfd_ledger_unavailable")
        for row in _rows((ledger or {}).get("events")):
            raw_at = row.get("occurred_at")
            if _outside_pad(raw_at, pad_start, pad_end, pad_start_ts, pad_end_ts):
                continue
            ticker = row.get("symbol")
            if row.get("record_type") in {"Closed position", "closed_position"} or (
                row.get("record_type") == "Order" and row.get("order_status") == "EXECUTED"
            ):
                listing = broker_listing(row.get("instrument")) or broker_listing(ticker)
                ticker = _trade_symbol(read, args, issues, listing, ticker, raw_at)
                if not ticker:
                    continue
                yield _entry(
                    "own_trade",
                    "Imported CFD trade",
                    "已导入的差价合约交易",
                    raw_at,
                    ticker=ticker,
                    publisher="Trading 212",
                    account="cfd",
                    listing_verified=bool(listing),
                    side=row.get("direction"),
                    quantity=_number(row.get("units")),
                )


def _headline_stories_with_refs(articles: list[dict], references: dict[str, str]) -> list[dict]:
    headlines: dict[str, dict] = {}
    for row in articles:
        identity = references.get(row["source_url"], row["source_url"])
        story = headlines.get(identity)
        if story is None:
            story = headlines[identity] = {**row, "reference": identity, "tickers": []}
        elif row["instant"] and not story["instant"]:
            story.update(row)
        if row["ticker"] not in story["tickers"]:
            story["tickers"].append(row["ticker"])
    return list(headlines.values())


def _macro_entries(read, args, start, end, cache, keys, issues):
    macro = read.read(MACRO_KEY)
    keys.append(MACRO_KEY)
    if not macro:
        issues.append("macro_calendar_unavailable")
    elif args.start < macro.get("window_start", args.start) or args.end > macro.get(
        "window_end", args.end
    ):
        issues.append("outside_published_macro_window")
    if macro:
        macro_records, macro_issues = _cached_macro_table(read, macro, cache)
        issues.extend(macro_issues)
        return list(
            _macros_windowed(
                macro,
                macro_records,
                _clamp_date_offset(start, -1).isoformat(),
                _clamp_date_offset(end, 1).isoformat(),
                args.market,
            )
        )
    return []


@staged("event_index")
def _build_event_index(
    deps,
    args: EventArgs,
    codes: set[str],
    *,
    upcoming: bool,
    kinds: frozenset[EventKind | TimelineKind],
    session_zone=None,
    cache: TurnSnapshotCache | None,
) -> _EventBucketIndex:
    name = "upcoming_events" if upcoming else "news_and_events"
    read = _Read(deps, name, args, args.scope)
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    issues: list[str] = []
    keys: list[str] = []
    if kinds == {"macro"}:
        entries = _macro_entries(read, args, start, end, cache, keys, issues)
        return _bucket_events(read, entries, keys, issues, upcoming, kinds, session_zone)
    pad_start_date = _clamp_date_offset(start, -2)
    pad_end_date = _clamp_date_offset(end, 2)
    pad_start = pad_start_date.isoformat()
    pad_end = pad_end_date.isoformat()
    pad_start_ts = datetime.combine(pad_start_date, time.min, UTC).timestamp()
    pad_end_ts = datetime.combine(pad_end_date, time.max, UTC).timestamp()
    narrow = getattr(deps, "tool_profile", "tuned") == "intent" and bool(kinds)
    security_kinds = kinds - {"macro", "own_trade"}
    needs_listings = not narrow or bool(security_kinds)
    symbols: set[str] = set()
    if needs_listings and args.ticker:
        symbols.add(args.ticker)
    elif needs_listings:
        for code in sorted(codes & {"A", "B"}):
            positions, used, missing = _position_rows(read, CODE_SCOPE[code])
            keys.extend(used)
            issues.extend(missing)
            symbols.update(_listing(r) for r in positions)
        if "C" in codes:
            issues.append("cfd_open_positions_not_published")
    universe = upcoming and args.scope == "household" and not args.ticker
    exchange_pins = (
        {ticker: deps.selected_listing(ticker, light=True) for ticker in sorted(symbols)}
        if narrow and "exchange" in kinds and deps.pin_listing and not universe
        else {}
    )
    if (
        narrow
        and "exchange" in kinds
        and (
            universe
            or not deps.pin_listing
            or any(not pin.venue().venues for pin in exchange_pins.values())
        )
    ):
        narrow = False
    data: dict[str, Any] = {}
    indexed_keys = {
        ANALYST: {"earnings", "rating_change"},
        EARNINGS: {"earnings", "dividend"},
        FUNDAMENTALS: {"dividend"},
        **({FINANCIALS: {"filing", "dividend", "news"}} if not upcoming else {}),
    }
    for key, supported in indexed_keys.items():
        if narrow and not kinds.intersection(supported):
            continue
        raw, indexed = _cached_indexed(read, key, cache)
        keys.append(key)
        if raw is None:
            issues.append(key.split("/")[-1].removesuffix(".json") + "_unavailable")
        data[key] = indexed
    use_news = not narrow or "news" in kinds or universe
    raw_news = read.read(NEWS_KEY) if use_news else None
    diagnostics = read.read(NEWS_STATUS_KEY) if use_news else None
    if use_news:
        keys.append(NEWS_KEY)
        if diagnostics:
            keys.append(NEWS_STATUS_KEY)
        if raw_news is None and not upcoming:
            issues.append("security_news_unavailable")
    news_rows = (raw_news or {}).get("securities", {})
    status_rows = (diagnostics or {}).get("securities", {})
    data[NEWS_KEY] = {
        ticker: {**row, **status_rows.get(ticker, {})} for ticker, row in news_rows.items()
    }
    if universe:
        symbols.update((raw_news or {}).get("research_symbols", data[NEWS_KEY]))
        if raw_news is None:
            issues.append("research_universe_unavailable")
    if deps.pin_listing is None and symbols:
        _, technical = _cached_indexed(read, TECHNICAL, cache)
        _, funds = _cached_indexed(read, FUND_PRICES, cache)
    else:
        technical = _IndexedRows([], {})
        funds = _IndexedRows([], {})
    if not narrow or (deps.pin_listing is None and symbols):
        keys.extend([TECHNICAL, FUND_PRICES])
    elif "exchange" in kinds:
        keys.extend([COVERAGE, TECHNICAL, FUND_PRICES])
    names: set[str] = set()
    entries: list[dict] = []
    selected_tickers: set[str] = set()
    trade_args = args
    if not needs_listings and args.ticker and deps.pin_listing:
        trade_args = args.model_copy(
            update={"ticker": deps.selected_listing(args.ticker, light=True).symbol}
        )
    for requested in sorted(symbols):
        if deps.pin_listing:
            pinned = exchange_pins.get(requested) or deps.selected_listing(requested, light=True)
        else:
            pinned = PinnedListing(requested, requested, requested, ()).with_event_claims(
                technical.get(requested),
                funds.get(requested),
            )
        ticker = pinned.symbol
        if args.ticker:
            trade_args = args.model_copy(update={"ticker": ticker})
        if ticker in selected_tickers:
            continue
        selected_tickers.add(ticker)
        news = pinned.feed_row(news_rows.get)
        status = pinned.feed_row(status_rows.get)
        raw_rows = {
            key: pinned.feed_row(rows.get) or {} for key, rows in data.items() if key != NEWS_KEY
        }
        if not pinned.venue().venues:
            pinned = pinned.with_event_claims(
                news,
                status,
                *raw_rows.values(),
            )
        venue = pinned.venue()
        if venue.conflict:
            issues.append("listing_calendar_unavailable")
            continue
        if venue.calendar:
            names.add(venue.calendar)
        elif upcoming and (not narrow or "exchange" in kinds):
            issues.append("listing_calendar_unavailable")
        selected = {}
        for key, row in raw_rows.items():
            row, rejected = pinned.event_row(row)
            if rejected:
                issues.append("listing_calendar_unavailable")
            selected[key] = {ticker: row}
        feed_pin = pinned.with_event_claims(news, status)
        feed, rejected = feed_pin.event_row({**(news or {}), **(status or {})})
        if rejected:
            issues.append("listing_calendar_unavailable")
        selected[NEWS_KEY] = {ticker: feed}
        if not upcoming and use_news and not feed.get("as_of"):
            issues.append("security_news_unavailable")
        if not upcoming and use_news and feed.get("error"):
            issues.append("security_news_refresh_failed")
        if ANALYST in selected and not selected[ANALYST][ticker]:
            issues.append("analyst_events_unavailable")
        if EARNINGS in selected and not selected[EARNINGS][ticker].get("calendar"):
            issues.append("security_calendar_unavailable")
        for entry in _public_windowed(
            ticker,
            selected,
            upcoming,
            pad_start,
            pad_end,
            pad_start_ts,
            pad_end_ts,
            issues,
        ):
            if entry and (
                not narrow or _EVENT_KIND_GROUPS.get(entry["kind"], entry["kind"]) in kinds
            ):
                entries.append(entry)
    if upcoming:
        if not kinds or "macro" in kinds:
            entries.extend(_macro_entries(read, args, start, end, cache, keys, issues))
        if not kinds or "exchange" in kinds:
            with stage("calendar_lookup"):
                entries.extend(
                    entry
                    for entry in _market_days_fast(
                        names,
                        _clamp_date_offset(start, -1),
                        _clamp_date_offset(end, 1),
                        issues,
                    )
                    if entry
                )
    elif not narrow or "own_trade" in kinds:
        entries.extend(
            entry
            for entry in _trades_windowed(
                read,
                trade_args,
                codes,
                issues,
                keys,
                pad_start,
                pad_end,
                pad_start_ts,
                pad_end_ts,
            )
            if entry
        )
    articles = [row for row in entries if row["kind"] == "news"]
    if articles:
        if cache is not None and cache.enabled and deps.snapshot_id:
            ref_deps = tuple(
                ("json", deps.snapshot_id, k)
                for k in (NEWS_KEY, FINANCIALS)
                if read.ref(k) is not None
            )
            references = cache.derived(
                ("events_article_refs", deps.snapshot_id),
                lambda: canonical_article_references(
                    chain.from_iterable(
                        _headline_rows(data, t)
                        for t in sorted(data[NEWS_KEY].keys() | data.get(FINANCIALS, {}).keys())
                    )
                ),
                depends_on=ref_deps,
            )
        else:
            references = canonical_article_references(
                chain.from_iterable(
                    _headline_rows(data, t)
                    for t in sorted(data[NEWS_KEY].keys() | data.get(FINANCIALS, {}).keys())
                )
            )
        headlines = _headline_stories_with_refs(articles, references)
        entries = [r for r in entries if r["kind"] != "news"] + headlines
    return _bucket_events(read, entries, keys, issues, upcoming, kinds, session_zone)


def _bucket_events(read, entries, keys, issues, upcoming, kinds, session_zone):
    deps, args = read.deps, read.args
    zone = ZoneInfo(MARKET_ZONES[args.market]) if args.market else session_zone
    tz = deps.timezone
    raw_buckets: dict[tuple[str, str, str], list[tuple[dict, datetime | None]]] = defaultdict(list)
    for row in entries:
        kind = row["kind"]
        if kinds and _EVENT_KIND_GROUPS.get(kind, kind) not in kinds:
            continue
        if args.market and row["kind"] == "macro" and row.get("market") != args.market:
            continue
        instant_raw = row.get("instant")
        if instant_raw:
            instant_dt = datetime.fromisoformat(instant_raw)
            local = instant_dt.astimezone(tz)
            local_date = local.date().isoformat()
            filter_day = instant_dt.astimezone(zone).date().isoformat() if zone else local_date
            utc_iso = instant_dt.astimezone(UTC).isoformat()
        else:
            local = None
            local_date = row["date"]
            filter_day = local_date
            utc_iso = ""
        first, last = window_bounds(filter_day, row.get("end_date"))
        if args.start > last or first > args.end:
            continue
        raw_buckets[(local_date, utc_iso, row["kind"])].append((row, local))
    buckets: list[_EventBucket] = []
    total_items = 0
    reverse = not upcoming
    for bucket_key in sorted(raw_buckets, reverse=reverse):
        bucket_entries = raw_buckets[bucket_key]
        kind = bucket_key[2]
        if len(bucket_entries) == 1 or kind in _UNIQUE_KINDS:
            buckets.append(
                _EventBucket(
                    key=bucket_key,
                    size=len(bucket_entries),
                    entries=tuple(bucket_entries),
                    materialized=None,
                )
            )
            total_items += len(bucket_entries)
        else:
            dedup: dict[str, dict] = {}
            for row, local in bucket_entries:
                published = _published_row(deps.snapshot_id, row, local)
                dedup[published["evidence_id"]] = published
            ordered_bucket = tuple(
                sorted(dedup.values(), key=lambda r: r["evidence_id"], reverse=reverse)
            )
            buckets.append(
                _EventBucket(
                    key=bucket_key,
                    size=len(ordered_bucket),
                    entries=(),
                    materialized=ordered_bucket,
                )
            )
            total_items += len(ordered_bucket)
    return _EventBucketIndex(
        buckets=tuple(buckets),
        total_items=total_items,
        keys=tuple(keys),
        issues=tuple(issues),
        integrity_keys=tuple(read._integrity_keys),
    )


def _slice_buckets(
    snapshot_id: str,
    index: _EventBucketIndex,
    *,
    cursor: int,
    limit: int,
    upcoming: bool,
) -> list[dict]:
    if cursor >= index.total_items or limit <= 0:
        return []
    target_end = min(cursor + limit, index.total_items)
    selected: list[dict] = []
    offset = 0
    reverse = not upcoming
    for bucket in index.buckets:
        next_offset = offset + bucket.size
        if next_offset <= cursor:
            offset = next_offset
            continue
        if offset >= target_end:
            break
        start_in_bucket = max(cursor - offset, 0)
        end_in_bucket = min(target_end - offset, bucket.size)
        if bucket.materialized is not None:
            rows = bucket.materialized
        elif bucket.size == 1:
            row, local = bucket.entries[0]
            rows = (_published_row(snapshot_id, row, local),)
        else:
            published = [_published_row(snapshot_id, row, local) for row, local in bucket.entries]
            published.sort(key=lambda r: r["evidence_id"], reverse=reverse)
            rows = tuple(published)
        selected.extend(rows[start_in_bucket:end_in_bucket])
        offset = next_offset
    return selected


def _event_data_tuned(deps, args: EventArgs, *, upcoming: bool, kinds, session_zone=None):
    name = "upcoming_events" if upcoming else "news_and_events"
    read = _Read(deps, name, args, args.scope)
    codes = read.account_codes(args.scope)
    if not deps.manifest:
        return read.missing()
    if deps.listing_error and kinds != {"macro"}:
        return read.missing(deps.listing_error)
    cache = turn_cache(deps.store)
    zone_key = session_zone.key if session_zone is not None else None
    index_key = (
        "events_index",
        deps.snapshot_id,
        upcoming,
        args.scope,
        args.ticker,
        args.market,
        kinds,
        args.start,
        args.end,
        deps.timezone.key,
        zone_key,
    )

    def build():
        return _build_event_index(
            deps,
            args,
            codes,
            upcoming=upcoming,
            kinds=kinds,
            session_zone=session_zone,
            cache=cache,
        )

    try:
        index = (
            cache.derived(index_key, build)
            if cache is not None and cache.enabled and deps.snapshot_id
            else build()
        )
    except (ArtifactIntegrityError, SnapshotIntegrityError):
        return read.integrity("artifact_integrity_error")
    for corrupted_key in index.integrity_keys:
        read.record_integrity(corrupted_key)
    present_keys = [key for key in dict.fromkeys(index.keys) if read.ref(key) is not None]
    if not present_keys and not (
        getattr(deps, "tool_profile", "tuned") == "intent"
        and "exchange" in kinds
        and index.total_items
    ):
        return read.missing("event_sources_unavailable")
    if read.has_integrity_error and index.total_items == 0:
        return read.integrity("artifact_integrity_error", keys=index.keys)
    metadata = {"timezone": deps.timezone.key, "start": args.start, "end": args.end}
    if not upcoming:
        metadata["news_basis"] = "Headlines are dated leads. A price move's cause is unverified."
    with stage("event_page"):
        slice_rows = _slice_buckets(
            deps.snapshot_id,
            index,
            cursor=args.cursor,
            limit=args.limit,
            upcoming=upcoming,
        )
        page = read.page_slice(
            slice_rows,
            total_items=index.total_items,
            args=args,
            data=metadata,
            keys=index.keys,
            issues=index.issues,
        )
        page["evidence_id"] = _short_id("ev_", [page["evidence_id"], deps.timezone.key])
    return page


def _event_data_legacy(deps, args, *, upcoming, session_zone=None):
    name = "upcoming_events" if upcoming else "news_and_events"
    read = _Read(deps, name, args, args.scope)
    codes = read.account_codes(args.scope)
    if not deps.manifest:
        return read.missing()
    if deps.listing_error:
        return read.missing(deps.listing_error)
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    issues = []
    keys = []
    symbols = set()
    if args.ticker:
        symbols.add(args.ticker)
    else:
        for code in sorted(codes & {"A", "B"}):
            positions, used, missing = _position_rows(read, CODE_SCOPE[code])
            keys.extend(used)
            issues.extend(missing)
            symbols.update(_listing(r) for r in positions)
        if "C" in codes:
            issues.append("cfd_open_positions_not_published")
    data = {}
    for key in [ANALYST, EARNINGS, FUNDAMENTALS, *([] if upcoming else [FINANCIALS])]:
        raw = read.read(key)
        keys.append(key)
        if raw is None:
            issues.append(key.split("/")[-1].removesuffix(".json") + "_unavailable")
        data[key] = _indexed(raw)
    raw = read.read(NEWS_KEY)
    keys.append(NEWS_KEY)
    diagnostics = read.read(NEWS_STATUS_KEY)
    if diagnostics:
        keys.append(NEWS_STATUS_KEY)
    news_rows = (raw or {}).get("securities", {})
    status_rows = (diagnostics or {}).get("securities", {})
    data[NEWS_KEY] = {
        ticker: {**row, **status_rows.get(ticker, {})} for ticker, row in news_rows.items()
    }
    if raw is None and not upcoming:
        issues.append("security_news_unavailable")
    if upcoming and args.scope == "household" and not args.ticker:
        symbols.update((raw or {}).get("research_symbols", data[NEWS_KEY]))
        if raw is None:
            issues.append("research_universe_unavailable")
    technical = _indexed(read.read(TECHNICAL))
    funds = _indexed(read.read(FUND_PRICES))
    keys.extend([TECHNICAL, FUND_PRICES])
    names = set()
    entries = []
    selected_tickers = set()
    trade_args = args
    for requested in sorted(symbols):
        if deps.pin_listing:
            pinned = deps.pin_listing(requested, deps.manifest)
        else:
            pinned = PinnedListing(requested, requested, requested, ()).with_event_claims(
                technical.get(requested),
                funds.get(requested),
            )
        ticker = pinned.symbol
        if args.ticker:
            trade_args = args.model_copy(update={"ticker": ticker})
        if ticker in selected_tickers:
            continue
        selected_tickers.add(ticker)
        news = pinned.feed_row(news_rows.get)
        status = pinned.feed_row(status_rows.get)
        raw_rows = {
            key: pinned.feed_row(rows.get) or {} for key, rows in data.items() if key != NEWS_KEY
        }
        if not pinned.venue().venues:
            pinned = pinned.with_event_claims(
                news,
                status,
                *raw_rows.values(),
            )
        venue = pinned.venue()
        if venue.conflict:
            issues.append("listing_calendar_unavailable")
            continue
        if venue.calendar:
            names.add(venue.calendar)
        elif upcoming:
            issues.append("listing_calendar_unavailable")
        selected = {}
        for key, row in raw_rows.items():
            row, rejected = pinned.event_row(row)
            if rejected:
                issues.append("listing_calendar_unavailable")
            selected[key] = {ticker: row}
        feed_pin = pinned.with_event_claims(news, status)
        feed, rejected = feed_pin.event_row({**(news or {}), **(status or {})})
        if rejected:
            issues.append("listing_calendar_unavailable")
        selected[NEWS_KEY] = {ticker: feed}
        if not upcoming and not feed.get("as_of"):
            issues.append("security_news_unavailable")
        if not upcoming and feed.get("error"):
            issues.append("security_news_refresh_failed")
        if not selected[ANALYST][ticker]:
            issues.append("analyst_events_unavailable")
        if not selected[EARNINGS][ticker].get("calendar"):
            issues.append("security_calendar_unavailable")
        for entry in _public(ticker, selected, upcoming):
            if entry and entry["kind"] == "earnings" and entry.pop("currency_missing", False):
                issues.append("earnings_currency_unavailable")
            entries.append(entry)
    if upcoming:
        macro = read.read(MACRO_KEY)
        keys.append(MACRO_KEY)
        if not macro:
            issues.append("macro_calendar_unavailable")
        elif args.start < macro.get("window_start", args.start) or args.end > macro.get(
            "window_end", args.end
        ):
            issues.append("outside_published_macro_window")
        entries.extend(
            _macros(
                macro or {},
                (start - timedelta(days=1)).isoformat(),
                (end + timedelta(days=1)).isoformat(),
                issues,
            )
        )
        entries.extend(
            _market_days(names, start - timedelta(days=1), end + timedelta(days=1), issues)
        )
    else:
        entries.extend(_trades(read, trade_args, codes, issues, keys))
    articles = [row for row in entries if row and row["kind"] == "news"]
    raw_headlines = chain.from_iterable(
        _headline_rows(data, ticker)
        for ticker in sorted(data[NEWS_KEY].keys() | data.get(FINANCIALS, {}).keys())
    )
    headlines = headline_stories(articles, raw_headlines)
    entries = [r for r in entries if r and r["kind"] != "news"] + headlines
    rows = {}
    for row in entries:
        if args.market and row["kind"] == "macro" and row.get("market") != args.market:
            continue
        local = (
            datetime.fromisoformat(row["instant"]).astimezone(deps.timezone)
            if row.get("instant")
            else None
        )
        day = local.date().isoformat() if local else row["date"]
        zone = ZoneInfo(MARKET_ZONES[args.market]) if args.market else session_zone
        filter_day = local.astimezone(zone).date().isoformat() if local and zone else day
        first, last = window_bounds(filter_day, row.get("end_date"))
        if args.start > last or first > args.end:
            continue
        item = _published_row(deps.snapshot_id, row, local)
        rows[item["evidence_id"]] = item
    ordered = sorted(
        rows.values(),
        key=lambda r: (
            r["local_date"],
            datetime.fromisoformat(r["instant"]).astimezone(UTC).isoformat()
            if r["instant"]
            else "",
            r["kind"],
            r["evidence_id"],
        ),
        reverse=not upcoming,
    )
    metadata = {"timezone": deps.timezone.key, "start": args.start, "end": args.end}
    if not upcoming:
        metadata["news_basis"] = "Headlines are dated leads. A price move's cause is unverified."
    if not any(read.ref(key) for key in keys):
        return read.missing("event_sources_unavailable")
    page = read.page(ordered, args, metadata, keys=keys, issues=issues)
    page["evidence_id"] = _short_id("ev_", [page["evidence_id"], deps.timezone.key])
    return page


def event_data(deps, args, *, upcoming, session_zone=None):
    kinds = (
        frozenset(args.kinds or ())
        if isinstance(args, (UpcomingEventArgs, TimelineEventArgs))
        else frozenset()
    )
    if getattr(deps, "tool_profile", "tuned") == "legacy" and not kinds:
        return _event_data_legacy(deps, args, upcoming=upcoming, session_zone=session_zone)
    return _event_data_tuned(deps, args, upcoming=upcoming, kinds=kinds, session_zone=session_zone)


def news_and_events(ctx: Context, args: EventArgs) -> Json:
    """Read dated headlines, reports, dividends, rating changes and the selected account's own trades. Headlines are leads only."""
    return event_data(ctx.deps, args, upcoming=False)


def upcoming_events(ctx: Context, args: UpcomingEventArgs) -> Json:
    """Read scheduled macro releases, earnings, dividends, exchange holidays and early closes in the user's timezone."""
    return event_data(ctx.deps, args, upcoming=True)
