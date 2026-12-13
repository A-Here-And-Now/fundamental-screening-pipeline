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
    if h.empty or "Close" not in h:
        return pd.Series(dtype=float), pd.Series(dtype=float)
    close = h["Close"].copy()
    close.index = close.index.tz_localize(None)
    splits = t.splits.copy()
    if not splits.empty and splits.index.tz is not None:
        splits.index = splits.index.tz_localize(None)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(pickle.dumps((close, splits)))
    return close, splits


def close_on_or_before(close: pd.Series, date) -> tuple[float | None, pd.Timestamp | None]:
    if close is None or close.empty or date is None or pd.isna(date):
        return None, None
    s = close[close.index <= pd.Timestamp(date)]
    if s.empty:
        return None, None
    return float(s.iloc[-1]), s.index[-1]


def prefetch(yf_tickers: list[str], years: int = 7, chunk: int = 150) -> list[str]:
    """Download closes and splits for many tickers in batches into the cache.
    Returns tickers that came back empty."""
    todo = [t for t in yf_tickers
            if not ((config.RAW_DIR / "prices" / f"{t}.pkl").exists()
                    and time.time() - (config.RAW_DIR / "prices" / f"{t}.pkl").stat().st_mtime < 86400)]
    empty = []
    (config.RAW_DIR / "prices").mkdir(parents=True, exist_ok=True)
    for i in range(0, len(todo), chunk):
        batch = todo[i:i + chunk]
        df = yf.download(batch, period=f"{years}y", auto_adjust=False, actions=True,
                         group_by="ticker", threads=True, progress=False)
        for t in batch:
            try:
                sub = df[t] if len(batch) > 1 else df
                close = sub["Close"].dropna()
                if close.empty:
                    empty.append(t)
                    continue
                close.index = pd.DatetimeIndex(close.index).tz_localize(None)
                sp = sub["Stock Splits"].fillna(0)
                splits = sp[sp > 0]
                splits.index = pd.DatetimeIndex(splits.index).tz_localize(None)
                (config.RAW_DIR / "prices" / f"{t}.pkl").write_bytes(pickle.dumps((close, splits)))
            except KeyError:
                empty.append(t)
    return empty
