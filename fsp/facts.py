"""Layer 2: the normalized fact store.

Flattens SEC companyfacts JSON into one row per reported fact, keeping the
provenance every value carries: tag, unit, period, form, filing date and
accession number. Stored per company as Parquet-free CSV-friendly DataFrames
and, for a run, in one SQLite table (data/facts.sqlite).
"""
from __future__ import annotations

import sqlite3

import pandas as pd

from . import config

FORMS = {"10-K", "10-K/A", "10-Q", "10-Q/A", "10-KT", "10-KT/A", "20-F", "40-F"}


def flatten(cik: int, cf: dict) -> pd.DataFrame:
    rows = []
    for taxonomy, concepts in (cf.get("facts") or {}).items():
        for tag, body in concepts.items():
            for unit, facts in (body.get("units") or {}).items():
                for f in facts:
                    if f.get("form") not in FORMS:
                        continue
                    rows.append((cik, taxonomy, tag, unit, f.get("start"), f["end"], f["val"],
                                 f.get("accn"), f.get("fy"), f.get("fp"), f.get("form"),
                                 f.get("filed"), f.get("frame")))
    df = pd.DataFrame(rows, columns=["cik", "taxonomy", "tag", "unit", "start", "end", "val",
                                     "accn", "fy", "fp", "form", "filed", "frame"])
    for c in ("start", "end", "filed"):
        df[c] = pd.to_datetime(df[c], errors="coerce")
    df["days"] = (df["end"] - df["start"]).dt.days + 1
    return df


def store(facts: pd.DataFrame, path=None) -> None:
    path = path or (config.DATA_DIR / "facts.sqlite")
    with sqlite3.connect(path) as con:
        facts.to_sql("facts", con, if_exists="append", index=False)
