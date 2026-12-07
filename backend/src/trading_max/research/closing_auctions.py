"""Scheduled closing-price determinations for continuous-trading equities and ETFs."""

from dataclasses import dataclass
from datetime import date, datetime, time

from exchange_calendars.errors import CalendarError

from .calendar import market_calendar

Window = tuple[int, int]
FIXED = (0, 0)
FIVE_MINUTE_CALL = (300, 330)


@dataclass(frozen=True)
class ClosingRule:
    equity: Window
    etf: Window | None = None


_FIXED_CLOSE = ClosingRule(FIXED)
_NORTH_AMERICAN_HOURS = {time(16): _FIXED_CLOSE, time(13): _FIXED_CLOSE}

_FIVE_MINUTE_AUCTION = ClosingRule(FIVE_MINUTE_CALL)
_EUR_HALF = ClosingRule((-300, -270))
_EUR_HOURS = {time(17, 30): _FIVE_MINUTE_AUCTION, time(14, 5): _EUR_HALF}

_NORDIC = ClosingRule((-30, 0), (-300, -300))

_RULES = {
    "XNYS": _NORTH_AMERICAN_HOURS,
    "XTSE": _NORTH_AMERICAN_HOURS,
    "XAMS": _EUR_HOURS,
    "XBRU": _EUR_HOURS,
    "XPAR": _EUR_HOURS,
    "XMIL": {time(17, 30): _FIVE_MINUTE_AUCTION},
    "XLIS": {time(16, 30): _FIVE_MINUTE_AUCTION, time(13, 5): _EUR_HALF},
    "XDUB": {
        time(16, 28): ClosingRule((120, 150), (420, 450)),
        time(12, 28): ClosingRule((120, 150), (1920, 1950)),
    },
    "XOSL": {time(16, 20): _FIVE_MINUTE_AUCTION, time(13): ClosingRule(FIVE_MINUTE_CALL, FIXED)},
    "XCSE": {time(17): _NORDIC},
    "XHEL": {time(18, 30): _NORDIC},
    "XSTO": {time(17, 30): _NORDIC, time(13): _NORDIC},
    "XLON": {time(16, 30): _FIVE_MINUTE_AUCTION, time(12, 30): _FIVE_MINUTE_AUCTION},
    "XFRA": {time(22): _FIXED_CLOSE, time(20): _FIXED_CLOSE, time(14): _FIXED_CLOSE},
    "XETR": {time(17, 30): _FIVE_MINUTE_AUCTION, time(14): _FIVE_MINUTE_AUCTION},
    "XHKG": {time(16): ClosingRule((480, 600)), time(12): ClosingRule((480, 600))},
    "XWBO": {
        time(17, 30): ClosingRule(FIVE_MINUTE_CALL, (120, 150)),
        time(14, 15): ClosingRule(FIVE_MINUTE_CALL, (120, 150)),
    },
    "XMAD": {
        time(17, 30): ClosingRule(FIVE_MINUTE_CALL, (300, 300)),
        time(14): ClosingRule((0, 30), FIXED),
    },
    "XSWX": {time(17, 30): ClosingRule((0, 120), (300, 420))},
    "XTKS": {time(15): _FIXED_CLOSE, time(15, 30): _FIXED_CLOSE},
    "XTAI": {time(13, 30): _FIXED_CLOSE},
    "XKRX": {time(15, 30): ClosingRule((0, 30)), time(16, 30): ClosingRule((0, 30))},
    "XASX": {time(16): ClosingRule((600, 630)), time(14, 10): ClosingRule((0, 30))},
}


_VERIFIED_FROM = {"XHKG": date(2019, 10, 8), "XASX": date(2025, 6, 23), "XWBO": date(2019, 5, 2)}


def _vienna_windows(rule, product, segment, close_time):
    segment = " ".join(str(segment or "").lower().split())
    if segment in {"global market", "gmc1", "gmc2", "gmc3"}:
        return [rule.etf] if product != "ETF" else []
    if segment in {
        "atx",
        "ctp",
        "ctd",
        "dipc",
        "dimc",
        "prime market",
        "standard market continuous",
        "direct market continuous",
        "direct market plus continuous",
    }:
        return [rule.equity] if product != "ETF" else []
    if segment in {"etf", "etf2"} or (
        product == "ETF" and segment == "continuous trading with auctions"
    ):
        return [rule.etf] if product != "EQUITY" else []
    continuous = [rule.etf] if product == "ETF" else [rule.equity, rule.etf]
    if segment == "continuous trading with auctions":
        return continuous
    if close_time != time(17, 30):
        return []
    auction = (-14_400, -14_370)
    if segment in {
        "auction",
        "auction only",
        "standard market auction",
        "direct market auction",
        "direct market plus auction",
        "foao",
        "aod",
        "aof",
        "aonc",
        "dipa",
        "dima",
        "diqi",
    }:
        return [auction]
    return [*continuous, auction]


def headline_session(
    name: str | None, stamp: datetime, asset_type: str | None, *, segment: str | None = None
) -> tuple[str | None, str | None]:
    """Assign a timed lead to its listing's session and disclose a random closing window."""
    if name not in _RULES:
        return None, None
    try:
        exchange = market_calendar(name, stamp.year, stamp.year)
        day = stamp.astimezone(exchange.tz).date()
        session = exchange.date_to_session(day.isoformat(), direction="next")
        if day < _VERIFIED_FROM.get(name, date.min):
            return None, None
        close = exchange.session_close(session)
        rule = _RULES[name].get(close.tz_convert(exchange.tz).time())
        if rule is None:
            return None, None
        product = str(asset_type or "").strip().upper()
        if product in {"ETF", "EQUITY"}:
            windows = [rule.etf or rule.equity] if product == "ETF" else [rule.equity]
        elif product == "FUND":
            if rule.etf is not None and rule.etf != rule.equity:
                return None, None
            windows = [rule.equity]
        elif not product or product == "UNKNOWN":
            windows = [rule.equity, rule.etf or rule.equity]
        else:
            return None, None
        if name == "XWBO":
            windows = _vienna_windows(rule, product, segment, close.tz_convert(exchange.tz).time())
            if not windows:
                return None, None
        if session.date() != day:
            return session.date().isoformat(), None
        seconds = (stamp - close).total_seconds()
        if all(seconds > latest for _, latest in windows):
            return exchange.next_session(session).date().isoformat(), None
        if any(seconds > latest for _, latest in windows):
            return None, None
        random_end = any(first < last and first <= seconds <= last for first, last in windows)
        return day.isoformat(), "closing_auction_window" if random_end else None
    except (CalendarError, OverflowError, ValueError):
        return None, None
