"""Per-security assistant research slices and compact event projections."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from trading_max.domain import ArtifactRef
from trading_max.infrastructure import ArtifactIntegrityError, ContentAddressedArtifactStore

from .coverage import _dataset_rows, compact_venue_stub
from .held_funds import BROKER_SNAPSHOT_KEY, FUND_PRICES_KEY
from .listing import LONDON, broker_listing
from .news import NEWS_KEY, NEWS_STATUS_KEY

Json = dict[str, Any]
SLICE_VERSION = 1
SLICE_INDEX_KEY = "assistant/research/index.json"
EVENTS_SLICE_KEY = "assistant/research/events.json"
_SLICE_PREFIX = "assistant/research/"
_SAFE_TICKER_RE = re.compile(r"^[A-Za-z0-9^=._-]{1,32}$")
_TICKER_DATASET_KEYS = (
    "research/fundamentals.json",
    "research/technical.json",
    "research/market_snapshot.json",
    "research/financials.json",
    "research/analyst.json",
    "research/valuation.json",
    "research/options.json",
    "research/earnings.json",
)
_EVENT_DATASET_KEYS = (
    "research/analyst.json",
    "research/earnings.json",
    "research/fundamentals.json",
    "research/financials.json",
    "research/technical.json",
    FUND_PRICES_KEY,
)
SLICE_SOURCE_KEYS = (*_TICKER_DATASET_KEYS, NEWS_KEY, NEWS_STATUS_KEY, FUND_PRICES_KEY)
_PUBLIC_VALUATION_ASSUMPTION_KEYS = (
    "family",
    "isAdr",
    "listing",
    "shareUnitVenue",
    "quotedSharesOutstanding",
    "sharesOutstanding",
    "fxRate",
    "financialFactsVersion",
)
_EVENT_DROPPED_FIELDS = {"research/technical.json": "price_series", FUND_PRICES_KEY: "points"}


def _as_dict(value: Any) -> Json:
    return value if isinstance(value, dict) else {}


def _timestamps(source: Mapping[str, Any]) -> Json:
    return {field: source[field] for field in ("generated_at", "as_of") if field in source}


def ticker_slice_key(ticker: str) -> str | None:
    symbol = str(ticker or "").strip().upper()
    if not symbol or ".." in symbol or not _SAFE_TICKER_RE.fullmatch(symbol):
        return None
    return f"{_SLICE_PREFIX}tickers/{symbol}.json"


def has_ticker_slice(manifest: Any, ticker: str) -> bool:
    key = ticker_slice_key(ticker)
    return manifest is not None and any(item.key == key for item in manifest.artifacts)


def public_valuation_row(row: Mapping[str, Any]) -> Json:
    stored = row.get("assumptions") or {}
    assumptions = {field: stored.get(field) for field in _PUBLIC_VALUATION_ASSUMPTION_KEYS}
    if "shareUnit" in stored:
        assumptions["shareUnit"] = stored["shareUnit"]
    discount_inputs = stored.get("discountRateInputs") or {}
    assumptions["discountRateInputs"] = {"costEquity": discount_inputs.get("costEquity")}
    return {"currency": row.get("currency"), "assumptions": assumptions}


def canonical_article_references(raw_rows: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    by_url: dict[str, str] = {}
    aliases: dict[str, set[str]] = defaultdict(set)
    for row in raw_rows:
        url = row.get("url")
        article_id = row.get("id")
        if not url or not article_id or article_id == url:
            continue
        existing_id = by_url.setdefault(url, article_id)
        if article_id != existing_id:
            aliases[article_id].add(existing_id)
            aliases[existing_id].add(article_id)
    canonical_by_id: dict[str, str] = {}
    for article_id in aliases:
        if article_id not in canonical_by_id:
            component: set[str] = set()
            pending = [article_id]
            while pending:
                current = pending.pop()
                if current not in component:
                    component.add(current)
                    pending.extend(aliases[current] - component)
            canonical_by_id.update(dict.fromkeys(component, min(component)))
    return {url: canonical_by_id.get(article_id, article_id) for url, article_id in by_url.items()}


def _read_dict(
    artifacts: ContentAddressedArtifactStore, refs: Mapping[str, ArtifactRef], key: str
) -> Json:
    ref = refs.get(key)
    if ref is not None:
        with suppress(FileNotFoundError, ArtifactIntegrityError, ValueError):
            return _as_dict(artifacts.get_json(ref.artifact_id).payload)
    return {}


def _preferred_account_positions(snapshot: Mapping[str, Any], live: Mapping[str, Any]) -> list[Any]:
    live_verified = (
        live.get("positions_status") == "verified"
        and _as_dict(live.get("checks")).get("positions_match_investments") is True
    )
    snapshot_at = str(snapshot.get("fetched_at") or snapshot.get("fetched_at_utc") or "")
    live_at = str(live.get("fetched_at") or live.get("fetched_at_utc") or "")
    use_live = live_verified and (not snapshot_at or live_at >= snapshot_at)
    positions = live.get("positions") if use_live else snapshot.get("positions")
    return positions if isinstance(positions, list) else []


def _target_slice_tickers(
    artifacts: ContentAddressedArtifactStore, state_root: Path, refs: Mapping[str, ArtifactRef]
) -> set[str]:
    candidates: list[Any] = []
    with suppress(OSError, ValueError):
        watchlist = json.loads((state_root / "watchlist.json").read_text("utf-8"))
        for item in _as_dict(watchlist).get("items") or ():
            if isinstance(item, Mapping):
                candidates.append(item.get("ticker"))
    snap_accounts = _as_dict(_read_dict(artifacts, refs, BROKER_SNAPSHOT_KEY).get("accounts"))
    live_doc = _read_dict(artifacts, refs, "account/intraday/broker_values.json")
    live_accounts = _as_dict(live_doc.get("accounts"))
    for code in snap_accounts.keys() | live_accounts.keys():
        positions = _preferred_account_positions(
            _as_dict(snap_accounts.get(code)), _as_dict(live_accounts.get(code))
        )
        for position in positions:
            if isinstance(position, Mapping):
                candidates.append(position.get("ticker"))
                listing = broker_listing(position.get("broker_ticker"))
                if listing and listing.startswith(("LSE:", "US:")):
                    market, symbol = listing.split(":", 1)
                    candidates.append(f"{symbol}.L" if market == LONDON else symbol)
    normalized = (str(value or "").strip().upper() for value in candidates)
    return {symbol for symbol in normalized if ticker_slice_key(symbol)}


def _ticker_dataset_slice(key: str, payload: Json, symbol: str, rows: list[Json]) -> Json | None:
    is_market = key == "research/market_snapshot.json"
    box = payload.get("technical") if is_market else payload
    if not isinstance(box, dict):
        return None
    row_clocks = box.get("rowClocks")
    has_clock = isinstance(row_clocks, Mapping) and symbol in row_clocks
    if not rows and not has_clock:
        return None
    if key in {"research/technical.json", "research/market_snapshot.json"}:
        rows = [
            {field: value for field, value in row.items() if field != "price_series"}
            for row in rows
        ]
    elif key == "research/valuation.json":
        rows = [
            {**row, "assumptions": public_valuation_row(row)["assumptions"]}
            if isinstance(row.get("assumptions"), Mapping)
            else row
            for row in rows
        ]
    sliced = {**_timestamps(box), "rows": rows}
    if row_clocks is not None:
        sliced["rowClocks"] = {symbol: row_clocks[symbol]} if has_clock else {}
    return {**_timestamps(payload), "technical": sliced} if is_market else sliced


def _trim_event_row(key: str, row: Json) -> Json:
    if key == "research/financials.json" and isinstance(row.get("financials"), dict):
        financials = row["financials"]
        trimmed_financials = compact_venue_stub(financials, include_nested=False)
        evidence = financials.get("evidence")
        if isinstance(evidence, dict):
            trimmed_financials["evidence"] = evidence
        trimmed_row = compact_venue_stub(row, include_nested=False)
        if "ticker" in row:
            trimmed_row["ticker"] = row["ticker"]
        return {**trimmed_row, "financials": trimmed_financials}
    dropped = _EVENT_DROPPED_FIELDS.get(key, "business_summary")
    return {field: value for field, value in row.items() if field != dropped}


def _events_slice(
    targets: set[str], payloads: Mapping[str, Json], grouped: Mapping[str, dict[str, list[Json]]]
) -> Json:
    raw_news = payloads.get(NEWS_KEY)
    raw_news_status = payloads.get(NEWS_STATUS_KEY)
    news_rows = _as_dict(_as_dict(raw_news).get("securities"))
    status_rows = _as_dict(_as_dict(raw_news_status).get("securities"))
    research_symbols = raw_news.get("research_symbols") if isinstance(raw_news, dict) else None
    universe = research_symbols if isinstance(research_symbols, list) else news_rows
    universe_tickers = {str(symbol).strip().upper() for symbol in universe if str(symbol).strip()}
    covered = sorted(targets | universe_tickers)
    datasets: Json = {}
    for key in _EVENT_DATASET_KEYS:
        if key in payloads:
            by_ticker = grouped.get(key, {})
            rows = [
                _trim_event_row(key, by_ticker[symbol][-1])
                for symbol in covered
                if symbol in by_ticker
            ]
            datasets[key] = {"rows": rows}
    if isinstance(raw_news, dict):
        sliced_news = {symbol: news_rows[symbol] for symbol in covered if symbol in news_rows}
        datasets[NEWS_KEY] = {"securities": sliced_news}
        if isinstance(research_symbols, list):
            datasets[NEWS_KEY]["research_symbols"] = research_symbols
    if isinstance(raw_news_status, dict) and raw_news_status:
        sliced_status = {symbol: status_rows[symbol] for symbol in covered if symbol in status_rows}
        datasets[NEWS_STATUS_KEY] = {"securities": sliced_status}
    financials_by_ticker = grouped.get("research/financials.json", {})
    headlines: list[Json] = []
    for symbol in sorted(news_rows.keys() | financials_by_ticker.keys()):
        news_items = _as_dict(news_rows.get(symbol)).get("items") or ()
        headlines.extend(row for row in news_items if isinstance(row, dict))
        financial_row = financials_by_ticker[symbol][-1] if symbol in financials_by_ticker else {}
        evidence = _as_dict(_as_dict(financial_row.get("financials")).get("evidence"))
        headlines.extend(row for row in (evidence.get("news") or ()) if isinstance(row, dict))
    return {
        "version": SLICE_VERSION,
        "covered": covered,
        "article_references": canonical_article_references(headlines),
        "datasets": datasets,
    }


def _slices_current(
    index: Json, source_ids: dict[str, str], targets: set[str], refs: Mapping[str, ArtifactRef]
) -> bool:
    events_ref = refs.get(EVENTS_SLICE_KEY)
    tickers = index.get("tickers")
    if (
        index.get("version") != SLICE_VERSION
        or index.get("sources") != source_ids
        or not isinstance(tickers, dict)
        or set(tickers) != targets
        or events_ref is None
        or events_ref.artifact_id != index.get("events")
    ):
        return False
    for symbol, artifact_id in tickers.items():
        if artifact_id is not None:
            existing = refs.get(ticker_slice_key(symbol) or "")
            if existing is None or existing.artifact_id != artifact_id:
                return False
    return True


def _group_dataset_rows(payloads: Mapping[str, Json]) -> dict[str, dict[str, list[Json]]]:
    grouped: dict[str, dict[str, list[Json]]] = {}
    for key in (*_TICKER_DATASET_KEYS, FUND_PRICES_KEY):
        payload = payloads.get(key)
        is_market = key == "research/market_snapshot.json"
        box = payload.get("technical") if is_market and isinstance(payload, dict) else payload
        if isinstance(box, dict):
            by_ticker: dict[str, list[Json]] = defaultdict(list)
            for row in _dataset_rows(box):
                symbol = str(row.get("ticker") or "").upper()
                if symbol:
                    by_ticker[symbol].append(row)
            grouped[key] = by_ticker
    return grouped


def sync_assistant_slices(
    artifacts: ContentAddressedArtifactStore,
    state_root: Path,
    refs: dict[str, ArtifactRef],
    *,
    loaded: Mapping[str, Json] | None = None,
) -> None:
    source_ids = {key: refs[key].artifact_id for key in SLICE_SOURCE_KEYS if key in refs}
    if not source_ids:
        for existing_key in [key for key in refs if key.startswith(_SLICE_PREFIX)]:
            del refs[existing_key]
        return
    targets = _target_slice_tickers(artifacts, state_root, refs)
    if _slices_current(_read_dict(artifacts, refs, SLICE_INDEX_KEY), source_ids, targets, refs):
        return
    preloaded = loaded or {}
    payloads: dict[str, Json] = {}
    for key, artifact_id in source_ids.items():
        payload = preloaded[key] if key in preloaded else artifacts.get_json(artifact_id).payload
        if isinstance(payload, dict):
            payloads[key] = payload
    grouped = _group_dataset_rows(payloads)

    def write_slice(key: str, data: Json, kind: str) -> ArtifactRef:
        return artifacts.put_json(
            key=key, payload=data, kind=kind, producer_version="assistant-research-slice-v1"
        ).ref

    new_refs: dict[str, ArtifactRef] = {}
    ticker_ids: dict[str, str | None] = {}
    for symbol in sorted(targets):
        datasets: dict[str, Json] = {}
        for key in _TICKER_DATASET_KEYS:
            if key in payloads:
                rows = grouped.get(key, {}).get(symbol, [])
                sliced = _ticker_dataset_slice(key, payloads[key], symbol, rows)
                if sliced is not None:
                    datasets[key] = sliced
        slice_key = ticker_slice_key(symbol)
        if not datasets or not slice_key:
            ticker_ids[symbol] = None
            continue
        ticker_payload = {"version": SLICE_VERSION, "ticker": symbol, "datasets": datasets}
        ref = write_slice(slice_key, ticker_payload, "assistant-research-slice")
        ticker_ids[symbol] = ref.artifact_id
        new_refs[slice_key] = ref
    events_payload = _events_slice(targets, payloads, grouped)
    events_ref = write_slice(EVENTS_SLICE_KEY, events_payload, "assistant-research-events")
    new_refs[EVENTS_SLICE_KEY] = events_ref
    index = {
        "version": SLICE_VERSION,
        "sources": source_ids,
        "tickers": ticker_ids,
        "events": events_ref.artifact_id,
    }
    new_refs[SLICE_INDEX_KEY] = write_slice(SLICE_INDEX_KEY, index, "assistant-research-index")
    for existing_key in [key for key in refs if key.startswith(_SLICE_PREFIX)]:
        del refs[existing_key]
    refs.update(new_refs)


def load_slice(store: Any, manifest: Any, ticker: str | None = None) -> Json | None:
    if manifest is None:
        return None
    refs = {item.key: item for item in manifest.artifacts}
    if SLICE_INDEX_KEY not in refs:
        return None

    def read_verified(key: str, expected_sha256: str | None = None) -> Json:
        ref = refs.get(key)
        if ref is None or (expected_sha256 is not None and ref.sha256 != expected_sha256):
            raise ArtifactIntegrityError(f"assistant slice mismatch: {key}")
        try:
            payload = store.read_json(manifest.run_id, key)
        except ArtifactIntegrityError:
            raise
        except (FileNotFoundError, KeyError, TypeError, ValueError) as exc:
            raise ArtifactIntegrityError(f"unreadable assistant slice: {key}") from exc
        if not isinstance(payload, dict) or payload.get("version") != SLICE_VERSION:
            raise ArtifactIntegrityError(f"invalid assistant slice: {key}")
        return payload

    slice_index = read_verified(SLICE_INDEX_KEY)
    sources = slice_index.get("sources")
    tickers = slice_index.get("tickers")
    if not isinstance(sources, dict) or not isinstance(tickers, dict):
        raise ArtifactIntegrityError("invalid assistant slice index")
    expected_sources = {key: refs[key].sha256 for key in SLICE_SOURCE_KEYS if key in refs}
    if sources != expected_sources:
        raise ArtifactIntegrityError("assistant slice source mismatch")
    if ticker is None:
        events_id = slice_index.get("events")
        if not isinstance(events_id, str) or not events_id:
            raise ArtifactIntegrityError("missing assistant events slice")
        events_slice = read_verified(EVENTS_SLICE_KEY, events_id)
        if (
            not isinstance(events_slice.get("covered"), list)
            or not isinstance(events_slice.get("datasets"), dict)
            or not isinstance(events_slice.get("article_references"), dict)
        ):
            raise ArtifactIntegrityError("invalid assistant events slice")
        return events_slice
    symbol = ticker.strip().upper()
    if symbol not in tickers:
        return None
    expected_id = tickers[symbol]
    if expected_id is None:
        return {}
    slice_key = ticker_slice_key(symbol)
    if not isinstance(expected_id, str) or not slice_key:
        raise ArtifactIntegrityError(f"invalid assistant slice entry: {symbol}")
    ticker_slice = read_verified(slice_key, expected_id)
    if ticker_slice.get("ticker") != symbol or not isinstance(ticker_slice.get("datasets"), dict):
        raise ArtifactIntegrityError(f"invalid assistant ticker slice: {symbol}")
    return ticker_slice["datasets"]
