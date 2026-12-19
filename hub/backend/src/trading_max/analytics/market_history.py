"""Yahoo daily closes and corporate actions for NAV and FX."""

from datetime import date, timedelta

import pandas as pd
import yfinance as yf


def daily_history(symbol: str, start: date, end: date) -> pd.DataFrame:
    raw = yf.download(
        symbol,
        start=start.isoformat(),
        end=(end + timedelta(days=1)).isoformat(),
        auto_adjust=False,
        actions=True,
        progress=False,
        threads=False,
    )
    if isinstance(raw.columns, pd.MultiIndex):
        if symbol in raw.columns.get_level_values(0):
            raw = raw[symbol]
        elif symbol in raw.columns.get_level_values(1):
            raw = raw.xs(symbol, axis=1, level=1)
    return raw
