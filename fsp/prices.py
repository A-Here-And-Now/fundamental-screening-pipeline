"""Layer 1 source adapter for prices (yfinance, free and unofficial).

`Close` from yfinance with auto_adjust=False is adjusted for splits only, not
dividends, which is the basis the spec calls for. Results are cached per run.
"""
from __future__ import annotations

import pickle
import time

import pandas as pd
import yfinance as yf

from . import config


def history(yf_ticker: str, years: int = 7) -> tuple[pd.Series, pd.Series]:
    """(split-adjusted daily closes, split history) for one ticker."""
    cache = config.RAW_DIR / "prices" / f"{yf_ticker}.pkl"
    if cache.exists() and time.time() - cache.stat().st_mtime < 86400:
        return pickle.loads(cache.read_bytes())
    t = yf.Ticker(yf_ticker)
    h = t.history(period=f"{years}y", auto_adjust=False, actions=True)
    close = h["Close"].copy()
    close.index = close.index.tz_localize(None)
    splits = t.splits.copy()
    if not splits.empty and splits.index.tz is not None:
        splits.index = splits.index.tz_localize(None)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(pickle.dumps((close, splits)))
    return close, splits


def close_on_or_before(close: pd.Series, date) -> tuple[float | None, pd.Timestamp | None]:
    s = close[close.index <= pd.Timestamp(date)]
    if s.empty:
        return None, None
    return float(s.iloc[-1]), s.index[-1]
