"""Generate a deterministic broker and market preview for offline browser tests."""

from __future__ import annotations

import argparse
import os
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

from tools import build_broker_preview
from tools.serve_broker_preview import offline_preview

VERSION = build_broker_preview.CI_MARKER
AS_OF = datetime(2026, 11, 11, 12, tzinfo=UTC)
DAY = AS_OF.date().isoformat()
FIXTURE = {
    "start_date": "2025-01-01",
    "deposit_date": "2025-01-03",
    "fills": [{"date": "2025-01-07", "fraction": 0.5}, {"date": "2026-03-16", "fraction": 0.5}],
    "accounts": {
        "invest": {
            "positions": {
                "AAPL": 1200,
                "BE": 120,
                "NVDA": 850,
                "AMD": 40,
                "GOOGL": 50,
                "TSM": 90,
                "EQQQ.L": 20,
            },
            "cash_gbp": 10000,
        },
        "isa": {
            "positions": {
                "MSFT": 20,
                "AAPL": 60,
                "ASML": 25,
                "VWRP.L": 60,
                "SWDA.L": 35,
                "VUAG.L": 12,
                "EIMI.L": 25,
            },
            "cash_gbp": 2000,
        },
    },
    "research_tickers": ["AVGO", "MU", "VRT"],
}
NAMES = {
    "AAPL": "Apple Inc.",
    "NVDA": "NVIDIA Corporation",
    "BE": "Bloom Energy",
    "GOOGL": "Alphabet Inc.",
    "AMD": "Advanced Micro Devices",
    "MSFT": "Microsoft Corporation",
}
FUNDS = {
    "EQQQ.L": "IE0032077012",
    "VWRP.L": "IE00BK5BQT80",
    "SWDA.L": "IE00B4L5Y983",
    "VUAG.L": "IE00BFMXXD54",
    "EIMI.L": "IE00BKM4GZ66",
}


class SyntheticTicker:
    options = ("2026-11-20", "2026-12-18")

    def __init__(self, symbol):
        self.symbol = symbol
        self.fund = symbol in FUNDS or symbol in {"SPY", "VOO", "VT", "QQQ", "SOXX"}
        self.london = symbol.endswith(".L")
        self.fx = symbol.endswith("=X")
        self.currency = "GBP" if self.london else "USD"
        self.exchange = "LSE" if self.london else "NMS"

    def get_history_metadata(self):
        return {
            "symbol": self.symbol,
            "exchangeName": self.exchange,
            "currency": self.currency,
            "exchangeTimezoneName": "Europe/London" if self.london else "America/New_York",
            "instrumentType": "ETF" if self.fund else "EQUITY",
        }

    def history(self, *, start=None, end=None, interval="1d", **kwargs):
        metadata = self.get_history_metadata()
        self._price_history = SimpleNamespace(_history_metadata=metadata)
        zone = metadata["exchangeTimezoneName"]
        if interval in {"1h", "60m", "5m", "15m"}:
            freq = "1h" if interval in {"1h", "60m"} else interval + "in"
            dates = pd.date_range("2026-09-11", DAY, freq=freq, tz=zone)
            dates = dates[(dates.weekday < 5) & (dates.hour >= 10) & (dates.hour < 16)]
        else:
            dates = pd.date_range(
                "2015-01-01", "2026-11-10", freq="W-FRI" if interval == "1wk" else "B", tz=zone
            )
        if start is not None:
            dates = dates[dates.date >= pd.Timestamp(start).date()]
        if end is not None:
            dates = dates[dates.date < pd.Timestamp(end).date()]
        offset = sum(map(ord, self.symbol))
        days = (dates.tz_localize(None) - pd.Timestamp("2015-01-01")).days.to_numpy()
        direction = -1 if self.symbol == "NVDA" else 1
        close = (
            140 + offset % 60 + direction * (days - 3300) * 0.065 + 7 * np.sin(days / 19 + offset)
        )
        close = np.maximum(close, 10).round(2)
        if self.fx or self.symbol == "^IRX":
            close = np.full(len(days), 1.25 if self.fx else 4)
        width = 0 if self.fx else 1
        return pd.DataFrame(
            {
                "Open": close - width / 2,
                "High": close + width,
                "Low": close - width,
                "Close": close,
                "Volume": 1000000,
                "Stock Splits": 0.0,
                "Dividends": 0.0,
            },
            index=dates,
        )

    def get_info(self):
        return self.info

    @property
    def info(self):
        return {
            **self.get_history_metadata(),
            "longName": NAMES.get(
                self.symbol, f"Synthetic {self.symbol}" + (" ETF" if self.fund else "")
            ),
            "regularMarketPrice": float(self.history(start="2026-11-09").Close.iloc[-1]),
            "regularMarketTime": int(AS_OF.timestamp()) - 54000,
            "quoteType": "ETF" if self.fund else "EQUITY",
            "exchange": self.exchange,
            "financialCurrency": self.currency,
            "country": "United States",
            "sector": "Technology",
            "industry": "Semiconductors",
            "marketCap": 120_000_000_000,
            "totalRevenue": 50_000_000_000,
            "sharesOutstanding": 1_000_000_000,
            "freeCashflow": 10_000_000_000,
            "totalCash": 7_000_000_000,
            "totalDebt": 5_000_000_000,
            "revenueGrowth": 0.12,
            "trailingPE": 20,
            "forwardPE": 18,
            "beta": 1.2,
            "profitMargins": 0.2,
        }

    def option_chain(self, expiry):
        def contracts(side):
            return pd.DataFrame(
                [
                    {
                        "contractSymbol": f"{self.symbol}{expiry[2:].replace('-', '')}{side}{strike * 1000:08d}",
                        "strike": strike,
                        "lastPrice": 5,
                        "bid": 4,
                        "ask": 6,
                        "openInterest": 1800,
                        "volume": 100,
                        "impliedVolatility": 0.3,
                        "inTheMoney": False,
                        "contractSize": "REGULAR",
                        "currency": "USD",
                    }
                    for strike in range(80, 221, 10)
                ]
            )

        return SimpleNamespace(calls=contracts("C"), puts=contracts("P"), underlying=self.info)


def market(symbol, start, _cache):
    security = SyntheticTicker(symbol)
    info = security.info
    return symbol, {
        "symbol": symbol,
        "currency": security.currency,
        "name": info["longName"],
        "exchange": security.exchange,
        "quote": info["regularMarketPrice"],
        "daily": {
            day.date().isoformat(): price
            for day, price in security.history(start=start).Close.items()
        },
        "splits": {},
    }


def campaigns(profile, payload, events, markets):
    from tools.extend_broker_preview import close_and_reopen

    payload["fetched_at_utc"] = "2026-03-17T12:00:00Z"
    trades = [
        {
            "ticker": symbol,
            "closed_at": "2026-10-22T15:30:00Z",
            "reopened_at": "2026-10-23T15:30:00Z",
        }
        for symbol in (("AAPL", "NVDA") if profile == "invest" else ("MSFT",))
    ]
    payload, events = close_and_reopen(
        payload, events, trades, markets, batch="synthetic", profile=profile
    )
    payload["fetched_at_utc"] = AS_OF.isoformat()
    summary = payload["account_summary"]
    totals = summary["investments"]
    summary["totalValue"] = totals["currentValue"] + summary["cash"]["availableToTrade"]
    totals["unrealizedProfitLoss"] = totals["currentValue"] - totals["totalCost"]
    for position in payload["positions"]:
        wallet = position["walletImpact"]
        wallet["unrealizedProfitLoss"] = wallet["currentValue"] - wallet["totalCost"]
    return payload, events


def financials(_symbol):
    rows = {
        "IncomeStatement": {
            "Total Revenue": 50,
            "Cost Of Revenue": 20,
            "Gross Profit": 30,
            "Operating Expense": 15,
            "Operating Income": 15,
            "Pretax Income": 14,
            "Tax Provision": 4,
            "Net Income": 10,
            "Diluted EPS": 10,
            "Diluted Average Shares": 1,
            "Basic Average Shares": 1,
        },
        "BalanceSheet": {
            "Total Assets": 70,
            "Stockholders Equity": 25,
            "Total Debt": 5,
            "Cash And Cash Equivalents": 7,
            "Ordinary Shares Number": 1,
        },
        "Cashflow": {
            "Operating Cash Flow": 15,
            "Capital Expenditure": -5,
            "Free Cash Flow": 10,
            "Cash Dividends Paid": -1,
            "Repurchase Of Capital Stock": -2,
        },
    }
    result = {}
    for quarterly, end, freq in [(False, "2026-03-31", "YE-MAR"), (True, "2026-09-30", "QE-MAR")]:
        dates = pd.date_range(end=end, periods=8, freq=freq)
        for statement, fields in rows.items():
            key = "quarterly" + statement if quarterly else statement[0].lower() + statement[1:]
            result[key] = []
            for field, value in fields.items():
                unit = 1 if field == "Diluted EPS" else 1_000_000_000
                scale = (
                    4 if quarterly and statement != "BalanceSheet" and "Shares" not in field else 1
                )
                result[key].append(
                    {
                        "index": field,
                        **{
                            d.date().isoformat(): round(value * unit * (1 - i * 0.04) / scale, 2)
                            for i, d in enumerate(reversed(dates))
                        },
                    }
                )
    return result


def evidence(symbol, _statements):
    return {
        "asOf": AS_OF.isoformat(),
        "listedShareUnits": {f"US:{symbol}": "ordinary"},
        "segments": [
            {
                "id": f"{name}-{year}",
                "name": name,
                "member": name,
                "axis": "Products",
                "dimension": "business",
                "kind": "annual",
                "fiscalYear": year,
                "periodStart": f"{year - 1}-04-01",
                "periodEnd": f"{year}-03-31",
                "value": amount * 1e9,
                "currency": "USD",
                "source": "synthetic",
                "url": "https://example.com",
                "publishedAt": f"{year}-04-15",
                "version": VERSION,
            }
            for year in range(2022, 2027)
            for name, amount in (("Devices", 30), ("Services", 20))
        ],
        "dividends": [
            {
                "date": f"{year}-05-06",
                "amount": 0.25,
                "currency": "USD",
                "kind": "unspecified",
                "basis": "provider-adjusted-per-share",
            }
            for year in range(2015, 2027)
        ],
        "dividendCoverage": {
            "hasEarlierRecords": False,
            "start": "2015-05-06",
            "end": DAY,
            "basis": "provider-adjusted-per-share",
        },
    }


class ReferenceData:
    def fetch(self, ticker):
        from trading_max.analytics.lookthrough import FundHolding, FundSnapshot

        if ticker not in FUNDS:
            return None
        return FundSnapshot(
            ticker=ticker,
            fund_isin=FUNDS[ticker],
            issuer="Synthetic",
            as_of=DAY,
            fetched_at=AS_OF.isoformat(),
            holdings=[
                FundHolding(
                    ticker=stock,
                    name=NAMES[stock],
                    weight_pct=weight,
                    country="United States",
                    industry="Technology",
                )
                for stock, weight in [("AAPL", 55), ("NVDA", 45)]
            ],
        )

    def resolve(self, security):
        from trading_max.reference.enrichment import MarketSecurityProfile

        info = SyntheticTicker(security.ticker).info
        return MarketSecurityProfile(
            symbol=security.ticker,
            name=info["longName"],
            quote_type=info["quoteType"],
            exchange=info["exchange"],
            country=info["country"],
            sector=info["sector"],
            industry=info["industry"],
            as_of=DAY,
            source=VERSION,
        )


def configure(registry, state):
    from trading_max.reference.enrichment import SecurityMasterEnricher
    from trading_max.research.fundamentals import YFinanceResearchService

    registry.get("accounts.nav").history_loader = lambda symbol, start, end: SyntheticTicker(
        symbol
    ).history(start=start, end=end)
    registry.get("research.etf_depth").hmrc = SimpleNamespace(refresh=lambda now: None)
    reference = ReferenceData()
    master = registry.get("reference.security_master")
    master.enricher = SecurityMasterEnricher(state, provider=reference)
    master.fund_provider = reference
    registry.get("market.snapshot").service.adr_loader = lambda *args: None
    research = YFinanceResearchService(
        info_loader=lambda symbol: SyntheticTicker(symbol).info,
        calendar_loader=lambda symbol: {"Earnings Date": "2026-12-07"},
        analyst_loader=lambda symbol: {
            "priceTargets": {"mean": 180, "low": 135, "high": 210},
            "recommendations": [],
            "reportingCurrency": "USD",
            "asOf": AS_OF.isoformat(),
            "earningsHistory": [
                {"quarter": date, "epsActual": 2.1, "epsEstimate": 2, "surprisePercent": 0.05}
                for date in ("2026-03-31", "2026-06-30", "2026-09-30")
            ],
        },
        financials_loader=financials,
        evidence_loader=evidence,
    )
    for name in ("fundamentals", "financials", "earnings", "analyst"):
        registry.get("research." + name).service = research


@contextmanager
def providers(*, tick):
    import time_machine
    import yfinance

    with (
        time_machine.travel(AS_OF, tick=tick),
        patch.object(yfinance, "Ticker", SyntheticTicker),
        patch(
            "trading_max.application.lookthrough_stages.OfficialFundHoldingsProvider",
            return_value=ReferenceData(),
        ),
    ):
        yield


def build(state):
    state = state.resolve()
    if (
        state == build_broker_preview.ROOT
        or build_broker_preview.ROOT in state.parents
        or (state.exists() and any(state.iterdir()))
    ):
        raise ValueError("Use a new empty state directory outside the checkout")
    state.mkdir(parents=True, exist_ok=True)
    (state / VERSION).write_text(AS_OF.isoformat())
    os.environ["TRADING_MAX_STATE_ROOT"] = str(state)
    with offline_preview(), providers(tick=False):
        build_broker_preview.build(state, FIXTURE, resume=False, synthetic=sys.modules[__name__])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-root", type=Path, required=True)
    build(parser.parse_args().state_root)
