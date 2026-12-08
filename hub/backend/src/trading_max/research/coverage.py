"""Per-security research freshness, independent of whole-artifact publication."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .facts import fingerprint

COVERAGE_INDEX_VERSION = 2

_VENUE_SCALAR_KEYS: tuple[str, ...] = (
    "ticker",
    "t",
    "symbol",
    "yf_ticker",
    "yfTicker",
    "exchange",
    "mic",
    "exchangeName",
    "fullExchangeName",
    "isin",
    "currency",
    "ccy",
)
_PROVIDER_VENUE_KEYS: tuple[str, ...] = ("symbol", "mic", "exchangeName", "fullExchangeName")
_METRICS_VENUE_KEYS: tuple[str, ...] = (
    "symbol",
    "mic",
    "exchange",
    "exchangeName",
    "fullExchangeName",
    "currency",
)
_NESTED_VENUE_BLOCKS: tuple[str, ...] = ("calendar", "analyst", "financials", "evidence")

LENS_ORDER: tuple[str, ...] = (
    "overview",
    "fundamentals",
    "technical",
    "analyst",
    "valuation",
    "options",
    "ledger",
)

LENS_DATASET_FIELDS: dict[str, dict[str, tuple[str, ...]]] = {
    "overview": {
        "fundamentals": ("name", "sector", "industry", "country", "business_summary"),
        "technical": ("price", "currency", "as_of", "asset_type"),
    },
    "fundamentals": {
        "fundamentals": ("name", "sector", "industry", "country", "metrics", "business_summary"),
        "financials": ("financials", "trailingPeHistory"),
    },
    "technical": {
        "technical": (
            "price",
            "currency",
            "as_of",
            "technical_score",
            "technical_state",
            "signals",
            "returns",
            "moving_averages",
            "momentum",
            "trend_strength",
            "volume",
            "structure",
            "relative_strength",
            "seasonality",
            "history_coverage",
        ),
    },
    "analyst": {"analyst": ("analyst",)},
    "valuation": {
        "valuation": ("price", "currency", "med", "method", "valuationPolicy", "model_status"),
    },
    "options": {
        "options": (
            "spot",
            "currency",
            "captured_at",
            "expiry_count",
            "expiry_range",
            "aggregate",
            "gamma_proxy",
            "expiries",
            "available_expiries",
        ),
    },
    "ledger": {"earnings": ("calendar", "source")},
}


def row_identity(row: dict[str, Any]) -> str:
    return str(row.get("ticker") or row.get("t") or "").upper()


def _dataset_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows = payload.get("rows")
    if not isinstance(rows, list):
        rows = payload.get("fundamentals")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def compact_venue_stub(row: dict[str, Any], *, include_nested: bool = True) -> dict[str, Any]:
    stub: dict[str, Any] = {}
    for key in _VENUE_SCALAR_KEYS:
        value = row.get(key)
        if isinstance(value, str) and value:
            stub[key] = value
    for key in ("provider_venue", "providerVenue"):
        block = row.get(key)
        if isinstance(block, dict):
            compact = {
                field: block[field]
                for field in _PROVIDER_VENUE_KEYS
                if isinstance(block.get(field), str) and block[field]
            }
            if compact:
                stub[key] = compact
    for key in ("metrics", "info"):
        block = row.get(key)
        if isinstance(block, dict):
            compact = {
                field: block[field]
                for field in _METRICS_VENUE_KEYS
                if isinstance(block.get(field), str) and block[field]
            }
            if compact:
                stub[key] = compact
    if include_nested:
        for key in _NESTED_VENUE_BLOCKS:
            child = row.get(key)
            if isinstance(child, dict):
                nested_stub = compact_venue_stub(child, include_nested=True)
                if nested_stub:
                    stub[key] = nested_stub
    return stub


def _market_listing_stubs(payload: dict[str, Any]) -> list[dict[str, Any]]:
    typed_technical = payload.get("technical")
    if isinstance(typed_technical, dict):
        rows = [r for r in typed_technical.get("rows") or [] if isinstance(r, dict)]
        stubs = []
        for row in rows:
            ticker = row_identity(row)
            if not ticker:
                continue
            stub = compact_venue_stub(row, include_nested=False)
            stub["ticker"] = ticker
            stubs.append(stub)
        return stubs
    stubs = []
    for row in payload.get("rows") or []:
        if not isinstance(row, dict):
            continue
        ticker = row_identity(row)
        if not ticker:
            continue
        stub = compact_venue_stub(row, include_nested=False)
        stub["ticker"] = ticker
        if "currency" not in stub and isinstance(stub.get("ccy"), str):
            stub["currency"] = stub["ccy"]
        stubs.append(stub)
    return stubs


def _fund_listing_stubs(payload: dict[str, Any]) -> list[dict[str, Any]]:
    stubs = []
    for row in _dataset_rows(payload):
        ticker = row_identity(row)
        if not ticker:
            continue
        stub = compact_venue_stub(row, include_nested=False)
        stub["ticker"] = ticker
        stubs.append(stub)
    return stubs


def row_lenses(dataset_name: str, payload: dict[str, Any]) -> dict[str, set[str]]:
    relevant = [
        (lens, fields)
        for lens, datasets in LENS_DATASET_FIELDS.items()
        if (fields := datasets.get(dataset_name)) is not None
    ]
    if not relevant:
        return {}
    result: dict[str, set[str]] = {}
    counts: dict[str, int] = {}
    for row in _dataset_rows(payload):
        ticker = row_identity(row)
        if not ticker:
            continue
        counts[ticker] = counts.get(ticker, 0) + 1
        if counts[ticker] > 1:
            result.pop(ticker, None)
            continue
        matched = {
            lens
            for lens, fields in relevant
            if any(row.get(field) not in (None, {}, []) for field in fields)
        }
        if matched:
            result[ticker] = matched
    return result


def row_venues(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = {}
    for row in _dataset_rows(payload):
        ticker = row_identity(row)
        if not ticker:
            continue
        counts[ticker] = counts.get(ticker, 0) + 1
        if counts[ticker] == 1:
            stub = compact_venue_stub(row, include_nested=True)
            stub["ticker"] = ticker
            result[ticker] = stub
        else:
            result.pop(ticker, None)
    return result


def build_coverage_payload(
    datasets: Mapping[str, tuple[dict[str, Any], str | None]],
    *,
    market_payload: dict[str, Any] | None = None,
    legacy_market_payload: dict[str, Any] | None = None,
    fund_prices_payload: dict[str, Any] | None = None,
    fund_price_directory_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    coverage: dict[str, dict[str, dict[str, Any]]] = {}
    lenses_by_ticker: dict[str, set[str]] = {}
    dataset_lenses_by_ticker: dict[str, dict[str, list[str]]] = {}
    dataset_venues_by_ticker: dict[str, dict[str, dict[str, Any]]] = {}
    technical_order: list[str] = []

    for name, (raw, generated_at) in datasets.items():
        if name == "technical":
            technical_order = [
                ticker for row in _dataset_rows(raw) if (ticker := row_identity(row))
            ]
        for ticker, clock in row_clocks(raw, generated_at=generated_at).items():
            coverage.setdefault(ticker, {})[name] = clock
        for ticker, matched in row_lenses(name, raw).items():
            lenses_by_ticker.setdefault(ticker, set()).update(matched)
            ordered = [lens for lens in LENS_ORDER if lens in matched]
            if ordered:
                dataset_lenses_by_ticker.setdefault(ticker, {})[name] = ordered
        for ticker, stub in row_venues(raw).items():
            coverage.setdefault(ticker, {})
            dataset_venues_by_ticker.setdefault(ticker, {})[name] = stub

    rows = []
    for ticker, clocks in coverage.items():
        row: dict[str, Any] = {
            "ticker": ticker,
            "datasets": clocks,
            "lenses": [lens for lens in LENS_ORDER if lens in lenses_by_ticker.get(ticker, ())],
            "datasetLenses": dataset_lenses_by_ticker.get(ticker, {}),
            "datasetVenues": dataset_venues_by_ticker.get(ticker, {}),
        }
        rows.append(row)

    market_stubs = _market_listing_stubs(market_payload) if market_payload else []
    if not market_stubs and legacy_market_payload:
        market_stubs = _market_listing_stubs(legacy_market_payload)

    return {
        "indexVersion": COVERAGE_INDEX_VERSION,
        "rows": rows,
        "listingSources": {
            "technicalOrder": technical_order,
            "market": market_stubs,
            "fundPrices": _fund_listing_stubs(fund_prices_payload) if fund_prices_payload else [],
            "fundPriceDirectory": (
                _fund_listing_stubs(fund_price_directory_payload)
                if fund_price_directory_payload
                else []
            ),
        },
    }


def row_clocks(payload: dict[str, Any], *, generated_at: str | None = None) -> dict[str, dict]:
    existing = payload.get("rowClocks") or {}
    result = {
        ticker: {
            "state": "missing",
            "reason": reason,
            "lastAttemptAt": payload.get("generated_at") or generated_at,
        }
        for ticker, reason in (payload.get("missing") or {}).items()
    }
    for row in _dataset_rows(payload):
        ticker = row_identity(row)
        if not ticker:
            continue
        result[ticker] = {
            "state": "available",
            "asOf": row.get("asOf")
            or row.get("as_of")
            or payload.get("as_of")
            or payload.get("asOf"),
            "fetchedAt": payload.get("generated_at") or generated_at,
            "lastSuccessfulAt": payload.get("generated_at") or generated_at,
            "version": fingerprint(row),
        }
    return {**result, **existing}


def merge_rows(
    previous: dict[str, Any], payload: dict[str, Any], refreshed: tuple[str, ...]
) -> dict:
    """Missing results are failures, never deletion of last successful data.

    An explicit empty row is still a successful observation (e.g. no options).
    Only requested symbols are marked failed; untouched symbols keep their clock.
    """
    old_rows, new_rows = previous.get("rows"), payload.get("rows")
    if not isinstance(old_rows, list) or not isinstance(new_rows, list):
        return payload
    old = {row_identity(r): r for r in old_rows if isinstance(r, dict)}
    new = {row_identity(r): r for r in new_rows if isinstance(r, dict)}
    previous_clocks = row_clocks(previous)
    fresh_clocks = row_clocks(payload)
    clocks = {**previous_clocks, **fresh_clocks}
    attempted = {s.upper() for s in refreshed}
    for ticker in attempted - new.keys():
        fresh = fresh_clocks.get(ticker, {})
        reason = fresh.get("reason") if fresh.get("state") == "missing" else None
        reason = reason or "refresh-failed"
        retained = ticker in old
        clocks[ticker] = {
            **(previous_clocks.get(ticker, {}) if retained else {}),
            "state": "stale" if retained else "missing",
            "reason": f"{reason}-retained" if retained else reason,
            "lastAttemptAt": payload.get("generated_at"),
        }
    return {
        **payload,
        "rows": [*([r for ticker, r in old.items() if ticker not in new]), *new.values()],
        "tickers": list(
            dict.fromkeys(
                [*(previous.get("tickers") or old.keys()), *(payload.get("tickers") or new.keys())]
            )
        ),
        "rowClocks": clocks,
    }
