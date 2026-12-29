"""Dated FX evidence for GBP analytics; no conversion without an observed rate."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path

import pandas as pd
from yfinance.exceptions import YFException

from trading_max.domain.contracts import utc_now

from . import market_history

LOGGER = logging.getLogger(__name__)

FX_CACHE_VERSION = "historical-fx-v1"
MAX_FX_AGE = timedelta(days=7)


def normalized_currency(value: object) -> str:
    """Keep provider pence spelling distinct from pounds before uppercasing."""
    text = str(value).strip() if value is not None else ""
    return "GBX" if text in {"GBp", "GBX"} else text.upper()


@dataclass(frozen=True)
class FxQuote:
    currency: str
    native_per_gbp: Decimal
    observed_at: datetime
    source: str

    def to_gbp(self, amount: Decimal) -> Decimal:
        if (
            not amount.is_finite()
            or not self.native_per_gbp.is_finite()
            or self.native_per_gbp <= 0
        ):
            raise ValueError("FX amounts and rates must be finite and the rate positive")
        return amount / self.native_per_gbp

    def as_dict(self) -> dict[str, str]:
        return {
            "currency": self.currency,
            "native_per_gbp": str(self.native_per_gbp),
            "observed_at": self.observed_at.isoformat(),
            "source": self.source,
        }


FxResolver = Callable[[str, datetime], FxQuote | None]
FxHistoryLoader = Callable[[str, date, date], pd.DataFrame]


def resolve_fx(
    currency: str,
    occurred_at: datetime,
    *,
    resolver: FxResolver | None = None,
    broker_rate_native_per_gbp: Decimal | None = None,
) -> FxQuote | None:
    """Prefer a proven broker GBP conversion, otherwise use earlier FX evidence.

    The caller must establish that a broker rate relates this currency to GBP;
    a quote-to-wallet rate between two foreign currencies is not such evidence.
    No currency default, future quote, or stale rate is silently accepted.
    """
    currency = normalized_currency(currency)
    if occurred_at.tzinfo is None or not re.fullmatch(r"[A-Z]{3}", currency):
        return None
    occurred_at = occurred_at.astimezone(UTC)
    if currency in {"GBP", "GBX"}:
        return FxQuote(
            currency, Decimal(1 if currency == "GBP" else 100), occurred_at, "currency-unit"
        )
    if broker_rate_native_per_gbp is not None:
        try:
            rate = Decimal(str(broker_rate_native_per_gbp))
        except InvalidOperation:
            return None
        if not rate.is_finite() or rate <= 0:
            return None
        return FxQuote(currency, rate, occurred_at, "broker-exchange-rate")
    if resolver is None:
        return None
    try:
        quote = resolver(currency, occurred_at)
        if (
            not isinstance(quote, FxQuote)
            or normalized_currency(quote.currency) != currency
            or not isinstance(quote.observed_at, datetime)
            or quote.observed_at.tzinfo is None
            or not isinstance(quote.native_per_gbp, Decimal)
            or not quote.native_per_gbp.is_finite()
            or quote.native_per_gbp <= 0
            or not timedelta(0) <= occurred_at - quote.observed_at < MAX_FX_AGE
        ):
            return None
        return quote
    except (ArithmeticError, OSError, RuntimeError, TypeError, ValueError):
        return None


class HistoricalFxResolver:
    """Cache public daily FX observations using the existing NAV price adapter.

    Daily closes are conservatively available only at the following UTC
    midnight. Event queries use the latest completed close at or before the
    event, for at most seven days (weekends/holidays); never a future backfill.
    The selected quote retains its source and availability timestamp.
    """

    def __init__(
        self,
        cache_root: Path,
        *,
        history_loader: FxHistoryLoader | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.clock = clock
        self.cache_root = cache_root
        self.history_loader = history_loader
        self._quotes: dict[tuple[str, int], list[FxQuote]] = {}
        self._checked: dict[tuple[str, int], set[date]] = {}
        self._today: date | None = None

    def __call__(self, currency: str, occurred_at: datetime) -> FxQuote | None:
        currency = normalized_currency(currency)
        if occurred_at.tzinfo is None or not re.fullmatch(r"[A-Z]{3}", currency):
            return None
        occurred_at = occurred_at.astimezone(UTC)
        key = (currency, occurred_at.year)
        today = self.clock().astimezone(UTC).date()
        if self._today != today:
            self._quotes.clear()
            self._checked.clear()
            self._today = today
        through = min(date(occurred_at.year, 12, 31), today - timedelta(days=1))
        if key not in self._quotes:
            self._checked[key] = set()
            self._quotes[key] = self._load(*key, through)
            self._checked[key].update(
                quote.observed_at.date() - timedelta(days=1) for quote in self._quotes[key]
            )

        def latest() -> FxQuote | None:
            eligible = (
                quote
                for quote in self._quotes[key]
                if timedelta(0) <= occurred_at - quote.observed_at < MAX_FX_AGE
            )
            return max(eligible, key=lambda quote: quote.observed_at, default=None)

        quote = latest()
        if quote is not None:
            return quote
        checked = self._checked[key]
        target = min(through, occurred_at.date() - timedelta(days=1))
        earliest = occurred_at.date() - MAX_FX_AGE
        while target >= earliest and target in checked:
            target -= timedelta(days=1)
        if target < earliest:
            return None
        start = max(
            (day + timedelta(days=1) for day in checked if day < target),
            default=date(occurred_at.year, 1, 1) - MAX_FX_AGE,
        )
        end = min(
            (day - timedelta(days=1) for day in checked if target < day <= through), default=through
        )
        self._quotes[key] = self._load(*key, end, gap_start=start)
        return latest()

    def _load(
        self, currency: str, year: int, end: date, *, gap_start: date | None = None
    ) -> list[FxQuote]:
        start = date(year, 1, 1) - MAX_FX_AGE
        path = self.cache_root / f"{FX_CACHE_VERSION}-{currency}-{year}.json"
        old: list[FxQuote] = []
        covered_until = date.min
        try:
            cached = json.loads(path.read_text())
            if not isinstance(cached, dict):
                raise ValueError("FX cache must contain an object")
            if cached.get("version") == FX_CACHE_VERSION and cached.get("currency") == currency:
                covered_until = date.fromisoformat(cached["covered_until"])
                for row in cached["quotes"]:
                    rate = Decimal(row["native_per_gbp"])
                    stamp = datetime.fromisoformat(row["observed_at"])
                    if rate.is_finite() and rate > 0 and stamp.tzinfo is not None:
                        old.append(FxQuote(currency, rate, stamp, row["source"]))
        except (OSError, ValueError, TypeError, KeyError, InvalidOperation):
            old = []
            covered_until = date.min
        if gap_start is None and old and covered_until >= end:
            return old
        if end < start:
            return old
        loader = self.history_loader or market_history.daily_history
        symbol = f"GBP{currency}=X"
        request_start = gap_start or (max(start, covered_until - MAX_FX_AGE) if old else start)
        self._checked[currency, year].update(
            request_start + timedelta(days=i) for i in range((end - request_start).days + 1)
        )
        try:
            frame = loader(symbol, request_start, end)
        except (OSError, RuntimeError, YFException):
            LOGGER.warning("FX history provider unavailable")
            return old
        fresh = []
        if not frame.empty and "Close" in frame:
            for stamp, value in frame["Close"].items():
                close_date = pd.Timestamp(stamp).date()
                if not request_start <= close_date <= end:
                    continue
                rate = Decimal(str(value))
                if not rate.is_finite() or rate <= 0:
                    continue
                available = close_date + timedelta(days=1)
                fresh.append(
                    FxQuote(
                        currency,
                        rate,
                        datetime.combine(available, datetime.min.time(), tzinfo=UTC),
                        f"yahoo-daily-close:{symbol}",
                    )
                )
        quotes = {quote.observed_at: quote for quote in [*old, *fresh]}
        result = sorted(quotes.values(), key=lambda quote: quote.observed_at)
        if fresh:
            payload = {
                "version": FX_CACHE_VERSION,
                "currency": currency,
                "covered_until": max(covered_until, end).isoformat(),
                "quotes": [quote.as_dict() for quote in result],
            }
            self.cache_root.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(
                dir=self.cache_root, prefix=".fx-", suffix=".tmp"
            )
            try:
                with os.fdopen(descriptor, "w") as handle:
                    json.dump(payload, handle, sort_keys=True)
                    handle.flush()
                    os.fsync(handle.fileno())
                Path(temporary).replace(path)
            finally:
                Path(temporary).unlink(missing_ok=True)
        return result


@lru_cache(maxsize=1)
def historical_fx_for_job(state_root: Path, job_id: str) -> HistoricalFxResolver:
    return HistoricalFxResolver(state_root / "raw" / "fx")
