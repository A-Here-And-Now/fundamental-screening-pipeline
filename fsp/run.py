"""Full-universe run through the derivation layer, with a drop report.

Usage:  python -m fsp.run
Writes data/out/full_run_review.xlsx and data/out/full_run_inputs.csv.
Every company that drops is listed with its reason code; counts per reason
and per fallback come first, so drops can be reviewed before a run is accepted.
"""
from __future__ import annotations

import pickle
import re
import time
from collections import Counter

import pandas as pd

from . import config, golden, prices, workbook
from .universe import assign_tabs, build_universe, fetch_sec_tickers

# Flags and notes worth counting, as (label, regex over flags/notes).
FALLBACKS = [
    ("operating income from pre-tax + interest", r"operating income from pre-tax"),
    ("pre-tax income from parts or net income + tax", r"sum of parts|net income \+ income tax"),
    ("net interest tag used", r"net interest tag"),
    ("no debt tags in any filing (zero debt)", r"no debt tags in any filing"),
    ("debt repaid: none tagged since an earlier date (zero)", r"treated as repaid"),
    ("operating income = revenue - total costs", r"revenue - total costs"),
    ("immaterial share classes ignored (<1% of shares)", r"ignored share classes"),
    ("market cap summed over listed share classes", r"market cap summed"),
    ("older fiscal years hidden after a failed check", r"onward not shown: failed"),
    ("interest expense not reported despite debt", r"interest expense not reported"),
    ("capex not reported (FCF conversion blank)", r"capex not reported"),
    ("debt zero: that year's filing reports none", r"reports no debt; treated as zero"),
    ("ROIC blank: tax rate outside 0-50%", r"outside 0-50%"),
    ("fiscal years dropped for missing core inputs", r"not shown: missing"),
    ("TTM blank (missing core input)", r"TTM blank"),
    ("TTM equals FY0 (no later 10-Q)", r"TTM equals FY0"),
]


def drop_report(out: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    summ = pd.DataFrame(out["summary"])
    by_status = summ.groupby("status").agg(companies=("ticker", "size"),
                                           examples=("ticker", lambda s: ", ".join(s.head(12))))
    by_status = by_status.sort_values("companies", ascending=False).reset_index()
    texts: dict[str, list[str]] = {}
    for r in out["summary"]:
        texts.setdefault(r["ticker"], []).append(str(r.get("flags") or ""))
    for m in out["metrics"]:
        texts.setdefault(m["ticker"], []).append(str(m.get("note") or ""))
    for i in out["inputs"]:
        texts.setdefault(i["ticker"], []).append(str(i.get("note") or ""))
    rows = []
    for label, pat in FALLBACKS:
        hit = [t for t, ts in texts.items() if any(re.search(pat, x) for x in ts)]
        rows.append({"fallback or flag": label, "companies": len(hit), "examples": ", ".join(hit[:12])})
    return by_status, pd.DataFrame(rows)


def resize_tabs(out: dict, uni: pd.DataFrame) -> None:
    """Size tab roll-ups on the companies that pass, so no tab falls under the
    minimum because of drops."""
    ok = {r["ticker"] for r in out["summary"] if r.get("status") == "OK"}
    sub = uni[uni["ticker"].isin(ok)]
    tabs = dict(zip(sub["ticker"], assign_tabs(sub)))
    for r in out["summary"]:
        if r["ticker"] in tabs:
            r["tab"] = tabs[r["ticker"]]


def main():
    t0 = time.time()
    uni = build_universe(fetch_sec_tickers()).companies
    active = uni[uni["status"] == "ACTIVE"]
    print(f"universe {len(uni)}, active {len(active)}; prefetching prices", flush=True)
    empty = prices.prefetch(active["yf_ticker"].tolist())
    print(f"prices done ({len(empty)} empty: {empty[:10]}) in {time.time() - t0:.0f}s", flush=True)
    out = golden.run(uni["ticker"].tolist(), uni, progress=True)
    resize_tabs(out, uni)
    by_status, fallbacks = drop_report(out)
    path = config.OUT_DIR / "full_run_review.xlsx"
    golden.write_workbook(out, path, extra={"Drop report": by_status, "Fallback counts": fallbacks},
                          include_inputs=False)
    pd.DataFrame(out["inputs"]).to_csv(config.OUT_DIR / "full_run_inputs.csv", index=False)
    # The whole result, for the workbook writer to rebuild from without a rerun.
    (config.OUT_DIR / "full_run.pkl").write_bytes(pickle.dumps({"out": out, "universe": uni}))
    book = config.OUT_DIR / "Fundamental screen.xlsx"
    workbook.write(out, uni, book)
    print(f"wrote {book}")
    print(by_status.to_string())
    print(fallbacks.to_string())
    print(f"wrote {path} in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
