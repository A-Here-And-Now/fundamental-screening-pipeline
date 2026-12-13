"""Spot check: is each extracted value actually printed in the filing?

For each company, takes the FY0 and FY-1 inputs that come from a single
reported line, opens the FY0 10-K's main document from EDGAR, and searches
its text for the number at the scales filings use (units, thousands,
millions, with or without one decimal). Composite inputs (sums of several
tags, TTM arithmetic) are skipped: their parts are checked instead where
they are single lines.

Usage:  python -m fsp.spotcheck AAPL NVDA ...
"""
from __future__ import annotations

import html
import re
import sys

import pandas as pd

from . import config, sec
from .golden import GOLDEN

SINGLE_LINE = ["revenue", "cost_of_revenue", "operating_income", "pretax_income", "income_tax",
               "net_income", "interest_expense", "d_and_a", "operating_cash_flow", "capex",
               "investing_cash_flow", "financing_cash_flow", "total_assets", "total_liabilities",
               "equity", "cash", "current_assets", "current_liabilities", "receivables",
               "rd_expense", "eps_diluted"]


def _doc_text(cik: int, accn: str) -> str:
    subs = sec.submissions(cik)
    recent = subs["filings"]["recent"]
    files = dict(zip(recent["accessionNumber"], recent["primaryDocument"]))
    for extra in subs["filings"].get("files", []):
        older = sec._cached_json(f"https://data.sec.gov/submissions/{extra['name']}",
                                 config.RAW_DIR / "submissions" / extra["name"], 30)
        files.update(dict(zip(older["accessionNumber"], older["primaryDocument"])))
    doc = files[accn]
    url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accn.replace('-', '')}/{doc}"
    path = config.RAW_DIR / "docs" / f"{accn}.htm"
    if not path.exists():
        r = sec._get(url)
        r.raise_for_status()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(r.content)
    raw = path.read_text(errors="ignore")
    text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(text).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text)


def candidates(v: float, per_share: bool) -> list[str]:
    v = abs(v)
    if per_share:
        return [f"{v:,.2f}"]
    out = []
    for scale in (1e6, 1e3, 1):
        x = v / scale
        for fmt in ("{:,.0f}", "{:,.1f}"):
            s = fmt.format(x)
            if abs(float(s.replace(",", "")) * scale - v) < 0.5 and s not in out:
                out.append(s)
    return out


def check(tickers: list[str], inputs: pd.DataFrame, summary: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for t in tickers:
        srow = summary[summary["ticker"] == t]
        sub = inputs[(inputs["ticker"] == t) & inputs["period"].isin(["FY0", "FY-1"])
                     & (inputs["balance at"] == "period end") & inputs["input"].isin(SINGLE_LINE)
                     & inputs["value ($M)"].notna()]
        sub = sub[~sub["tag"].fillna("").str.contains(r"\+")]
        if sub.empty or srow.empty:
            continue
        fy0 = sub[sub["period"] == "FY0"]
        # The FY0 10-K is the earliest-filed annual accession among FY0 values.
        accn = fy0.sort_values("filed")["accession"].iloc[0] if not fy0.empty else sub["accession"].iloc[0]
        cik = int(re.search(r"/data/(\d+)/", str(sub["filing"].iloc[0]) if "filing" in sub else "").group(1)) \
            if "filing" in sub and sub["filing"].notna().any() else None
        if cik is None:
            continue
        try:
            text = _doc_text(cik, accn)
        except Exception as e:  # document missing or unreadable
            rows.append({"ticker": t, "input": "(document)", "result": f"could not read 10-K: {e}"})
            continue
        for _, r in sub.iterrows():
            per_share = r["input"] == "eps_diluted"
            v = r["value ($M)"] if per_share else r["value ($M)"] * 1e6
            cands = candidates(round(v, 2) if per_share else round(v), per_share)
            found = next((c for c in cands if re.search(r"(?<![\d.,])" + re.escape(c) + r"(?![\d,]|\.\d)", text)), None)
            rows.append({"ticker": t, "period": r["period"], "input": r["input"], "tag": r["tag"],
                         "value": v, "printed as": found or "", "result": "FOUND" if found else "NOT FOUND",
                         "10-K accession": accn})
    return pd.DataFrame(rows)


if __name__ == "__main__":
    config.SEC_MAX_REQUESTS_PER_SECOND = 1  # share the SEC rate limit with other runs
    tickers = sys.argv[1:] or GOLDEN
    wb = config.OUT_DIR / "golden_set_review.xlsx"
    inputs = pd.read_excel(wb, sheet_name="Inputs")
    summary = pd.read_excel(wb, sheet_name="Summary")
    # The workbook stores hyperlinks with display text; rebuild filing URLs from CIKs.
    from .universe import build_universe, fetch_sec_tickers  # noqa: E402
    uni = build_universe(fetch_sec_tickers()).companies.set_index("ticker")
    inputs["filing"] = [f"https://www.sec.gov/Archives/edgar/data/{int(uni.loc[t, 'cik'])}/"
                        for t in inputs["ticker"]]
    res = check(tickers, inputs, summary)
    res.to_csv(config.OUT_DIR / "spot_check.csv", index=False)
    print(res.groupby(["ticker", "result"]).size().unstack(fill_value=0).to_string())
    print(res[res["result"] != "FOUND"].to_string())
