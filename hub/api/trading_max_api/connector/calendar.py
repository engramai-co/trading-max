"""Select dated calendar observations without forwarding publisher text."""

from datetime import date, timedelta

from max_connector.contract.tools import EventsArgs
from max_connector.runtime import ToolError
from pydantic import ValidationError

from ..agent.events import MARKET_ZONES, TimelineEventArgs, UpcomingEventArgs, event_data
from .readings import Reading, instant, on, symbol

_EVENTS = {
    "earnings": ("earnings", "财报"),
    "ex_dividend": ("ex-dividend date", "除息日"),
    "dividend_pay": ("dividend payment", "派息"),
    "dividend": ("dividend", "股息"),
    "filing": ("regulatory filing", "监管披露"),
    "macro": ("economic release", "经济数据公布"),
}


def _event(read: Reading, row: dict) -> None:
    kind, status = row["kind"], row.get("status")
    if status in {"cancelled", "postponed", "withdrawn"} or kind not in _EVENTS:
        return
    subject = row.get("market") if kind == "macro" else symbol(row.get("ticker"))
    if not subject or (kind == "macro" and subject not in MARKET_ZONES):
        read.gap("Calendar", "unresolved_listing_or_market")
        return
    try:
        day = date.fromisoformat(row["local_date"])
        end = date.fromisoformat(row["end_date"]) if row.get("end_date") else day
    except ValueError:
        read.gap("Calendar", "imprecise_event_date")
        return
    en, zh = _EVENTS[kind]
    estimate = status == "provisional" or (
        kind == "earnings" and status not in {"confirmed", "reported"}
    )
    dates = [on("date", day)]
    span = str(day)
    if end > day:
        dates.append(on("end_date", end))
        span += f" – {end}"
    read.add(
        "Trading Max published calendar",
        f"{subject} {en} · {span}" + (" (estimated)" if estimate else ""),
        f"{subject} {zh} · {span}" + ("（预计）" if estimate else ""),
        *dates,
        as_of=instant(row.get("source_as_of")) or read.manifest.created_at,
        quality="unverified" if estimate else "verified",
    )


def calendar(read: Reading, args: EventsArgs, *, limit: int = 50) -> None:
    start = args.start or read.day
    if start > date.max - timedelta(days=60) and args.end is None:
        raise ToolError("invalid_arguments", "Supply an end date within the calendar.")
    end = args.end or start + timedelta(days=60)
    if args.headlines:
        read.gap("Headlines", "raw_text_withheld")
    queries = []
    try:
        params = {
            "scope": read.account,
            "ticker": args.ticker,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "limit": 20,
        }
        if args.start and start <= read.day:
            queries.append(TimelineEventArgs(**params, kinds=["earnings", "dividend", "filing"]))
        else:
            queries.append(UpcomingEventArgs(**params, kinds=["earnings", "dividend"]))
        if not args.ticker:
            queries.append(UpcomingEventArgs(**params, kinds=["macro"]))
    except ValidationError:
        raise ToolError(
            "invalid_arguments", "Check the listing and use an ordered window of at most 366 days."
        ) from None

    before = len(read.facts)
    for query in queries:
        while True:
            result = event_data(read.deps, query, upcoming=isinstance(query, UpcomingEventArgs))
            if result["status"] != "ok":
                if query.kinds == ["macro"]:
                    read.gap("Official releases", "macro_calendar_incomplete")
                else:
                    read.gap("Security calendar", "event_sources_incomplete")
            page = result.get("data") or {}
            for row in page.get("items", []):
                if len(read.facts) - before >= limit:
                    read.gap("Calendar", "result_limit")
                    return
                _event(read, row)
            if (cursor := page.get("next_cursor")) is None:
                break
            query = query.model_copy(update={"cursor": cursor})
    if len(read.facts) == before:
        read.gap("Calendar", "no_published_events_in_window")
