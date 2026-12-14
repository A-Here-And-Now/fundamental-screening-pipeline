"""Universe and industry classification.

One snapshot of the S&P 500, MidCap 400 and SmallCap 600 from Wikipedia's
constituent tables, with GICS sector and sub-industry. Sub-industries are
mapped to industry and industry group through the GICS hierarchy table, also
from Wikipedia. Share classes are de-duplicated by SEC CIK.
"""
from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass

import pandas as pd
import requests
import yaml

from . import config

WIKI = {
    "Large": "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
    "Mid": "https://en.wikipedia.org/wiki/List_of_S%26P_400_companies",
    "Small": "https://en.wikipedia.org/wiki/List_of_S%26P_600_companies",
}
GICS_URL = "https://en.wikipedia.org/wiki/Global_Industry_Classification_Standard"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
MIN_TAB_SIZE = 8


def _wiki_tables(url: str) -> list[pd.DataFrame]:
    html = requests.get(url, headers={"User-Agent": config.GENERIC_UA}, timeout=60).text
    return pd.read_html(io.StringIO(html))


def _norm(s: str) -> str:
    s = re.sub(r"\[\w+\]", "", str(s))  # drop footnote markers like [5]
    return " ".join(s.replace("–", "-").replace("—", "-").split()).lower()


def load_constituents() -> pd.DataFrame:
    """All rows from the three tables, before de-duplication."""
    frames = []
    for size, url in WIKI.items():
        t = _wiki_tables(url)[0]
        t = t.rename(columns={"Symbol": "ticker", "Security": "company",
                              "GICS Sector": "sector", "GICS Sub-Industry": "sub_industry"})
        if "CIK" not in t.columns:
            t["CIK"] = pd.NA
        t = t[["ticker", "company", "sector", "sub_industry", "CIK"]].copy()
        t["size"] = size
        frames.append(t)
    df = pd.concat(frames, ignore_index=True)
    df["ticker"] = df["ticker"].astype(str).str.strip()
    for c in ("company", "sector", "sub_industry"):
        df[c] = df[c].astype(str).str.replace(r"\[\w+\]", "", regex=True).str.strip()
    df["cik"] = pd.to_numeric(df.pop("CIK"), errors="coerce").astype("Int64")
    # Yahoo spells share classes with a dash (BRK.B -> BRK-B).
    df["yf_ticker"] = df["ticker"].str.replace(".", "-", regex=False)
    return df


def load_gics_hierarchy() -> pd.DataFrame:
    t = _wiki_tables(GICS_URL)[0]
    h = pd.DataFrame({
        "sector": t["Sector.1"], "industry_group": t["Industry Group.1"],
        "industry": t["Industry.1"], "sub_industry": t["Sub-Industry.1"],
    }).dropna(subset=["sub_industry"])
    h["key"] = h["sub_industry"].map(_norm)
    return h.drop_duplicates("key")


def fill_ciks(df: pd.DataFrame, sec_tickers: dict | None) -> pd.DataFrame:
    """Fill missing CIKs (the S&P 400 table has none) from the SEC ticker file."""
    if sec_tickers is None:
        return df
    by_ticker = {v["ticker"].upper(): int(v["cik_str"]) for v in sec_tickers.values()}
    missing = df["cik"].isna()
    for alt in (df["ticker"], df["yf_ticker"], df["ticker"].str.replace(".", "", regex=False)):
        fill = alt.str.upper().map(by_ticker)
        df.loc[missing, "cik"] = fill[missing]
        missing = df["cik"].isna()
    return df


def fetch_sec_tickers() -> dict:
    cache = config.RAW_DIR / "company_tickers.json"
    if cache.exists():
        return json.loads(cache.read_text())
    r = requests.get(SEC_TICKERS_URL, headers={"User-Agent": config.sec_user_agent()}, timeout=60)
    r.raise_for_status()
    cache.write_text(r.text)
    return r.json()


@dataclass
class Universe:
    companies: pd.DataFrame      # one row per company, with status and tab
    unmatched_sub_industries: list[str]


def build_universe(sec_tickers: dict | None = None) -> Universe:
    raw = load_constituents()
    raw = fill_ciks(raw, sec_tickers)

    # A ticker listed in two indexes (Wikipedia lag during a move) keeps the
    # larger index's row. Then de-duplicate share classes by CIK, keeping the
    # first-listed class and remembering the rest.
    raw = raw.drop_duplicates("ticker", keep="first").reset_index(drop=True)
    raw["other_classes"] = ""
    with_cik = raw[raw["cik"].notna()]
    for cik, grp in with_cik.groupby("cik"):
        if len(grp) > 1:
            raw.loc[grp.index[0], "other_classes"] = ",".join(grp["ticker"].iloc[1:])
    dup = raw["cik"].notna() & raw.duplicated("cik", keep="first")
    df = raw[~dup].reset_index(drop=True)

    hier = load_gics_hierarchy()
    df["key"] = df["sub_industry"].map(_norm)
    df = df.merge(hier[["key", "industry", "industry_group"]], on="key", how="left").drop(columns="key")
    unmatched = sorted(df.loc[df["industry"].isna(), "sub_industry"].unique().tolist())

    ex = yaml.safe_load((config.CONFIG_DIR / "exclusions.yaml").read_text())
    status = pd.Series("ACTIVE", index=df.index)
    reason = pd.Series("", index=df.index)

    def mark(mask, code, why):
        sel = mask & (status == "ACTIVE")
        status[sel] = code
        reason[sel] = why

    mark(df["sector"].isin(ex.get("sectors") or []), "EXCLUDED", "excluded sector")
    mark(df["industry"].isin(ex.get("industries") or []), "EXCLUDED", "excluded industry")
    mark(df["ticker"].isin(ex.get("tickers") or []), "EXCLUDED", "excluded company")
    pending = df["sub_industry"].isin(ex.get("schema_pending_sub_industries") or [])
    for frag in ex.get("schema_pending_sub_industry_contains") or []:
        pending |= df["sub_industry"].str.contains(frag, regex=False)
    mark(pending, "SCHEMA_PENDING", "metric schema for this business type not designed yet")
    manual = ex.get("manual") or {}
    mark(df["ticker"].isin(list(manual)), "MANUAL", "")
    for t, why in manual.items():
        reason[df["ticker"] == t] = why
    mark(df["cik"].isna(), "NO_CIK", "no SEC CIK found for ticker")
    df["status"], df["status_reason"] = status, reason

    df["tab"] = assign_tabs(df[df["status"] == "ACTIVE"])
    return Universe(df, unmatched)


def assign_tabs(active: pd.DataFrame) -> pd.Series:
    """One tab per GICS industry. Industries under MIN_TAB_SIZE pool into one
    tab per industry group; a pool still under the minimum joins the group's
    largest industry tab."""
    tab = pd.Series(pd.NA, index=active.index, dtype="object")
    for group, g in active.groupby("industry_group", dropna=False):
        counts = g["industry"].value_counts()
        big = counts[counts >= MIN_TAB_SIZE].index.tolist()
        small = counts[counts < MIN_TAB_SIZE].index.tolist()
        for ind in big:
            tab[g.index[g["industry"] == ind]] = ind
        pool = g.index[g["industry"].isin(small)]
        if len(pool) == 0:
            continue
        if len(pool) >= MIN_TAB_SIZE or not big:
            tab[pool] = f"{group} (combined)" if len(small) > 1 or big else small[0]
        else:
            tab[pool] = counts.index[0]  # largest industry in the group
    return tab.reindex(active.index)
