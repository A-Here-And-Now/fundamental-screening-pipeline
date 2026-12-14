"""Golden-set run: the whole pipeline through the derivation layer on a few
companies, written to a review workbook for checking against the 10-Ks.

Usage:  python -m fsp.golden AAPL NVDA COST ...
"""
from __future__ import annotations

import sys
from datetime import date

import pandas as pd

from . import checks, config, cover, derive, facts as factstore, metrics, prices, sec
from .derive import Value
from .universe import build_universe, fetch_sec_tickers

GOLDEN = ["AAPL", "NVDA", "COST", "MCD", "ADBE", "LNT", "AAON", "MOH", "ADMA", "PTON", "JPM"]


def months_behind(d, today=None) -> float | None:
    if d is None or pd.isna(d):
        return None
    today = pd.Timestamp(today or date.today())
    return round((today - pd.Timestamp(d)).days / 30.44, 1)


def original_10k_accn(f: pd.DataFrame, end) -> str | None:
    r = f[f["form"].isin(derive.ANNUAL_FORMS) & ((f["end"] - end).abs() <= derive.END_TOL)]
    if r.empty:
        return None
    return r.sort_values("filed").iloc[0]["accn"]


def current_shares(f: pd.DataFrame, splits) -> Value:
    r = derive._tag_rows(f, "dei:EntityCommonStockSharesOutstanding", "shares")
    row = derive._latest(r)
    if row is None:
        # No single cover-page count: usually several share classes, reported
        # per class. Fall back to the latest diluted weighted-average total.
        w = derive._tag_rows(f, "WeightedAverageNumberOfDilutedSharesOutstanding", "shares")
        row = derive._latest(w[w["end"] == w["end"].max()]) if not w.empty else None
        if row is None:
            return Value(None)
        v = derive._mk(row, "WeightedAverageNumberOfDilutedSharesOutstanding",
                       note="no single cover-page count (likely several share classes); diluted weighted-average total")
        fct = derive.split_factor_after(splits, v.filed)
        v.value *= fct
        return v
    v = derive._mk(row, "dei:EntityCommonStockSharesOutstanding", note="latest cover-page count")
    fct = derive.split_factor_after(splits, v.filed)
    if fct != 1.0:
        v.value *= fct
        v.note += f"; x{fct:g} for later splits"
    return v


def share_classes(cik: int, res: derive.CompanyResult) -> dict | None:
    """Apply the share-class rule from the latest cover page. Fails the company
    when a material class has no listed ticker; otherwise returns the listed
    classes for market-cap computation."""
    try:
        accn = cover.latest_periodic_accn(cik)
        doc, filed = cover.primary_document(cik, accn)
        listed, unlisted, ignored = cover.market_classes(cover.parse_cover(doc))
    except Exception as e:  # unreadable cover page
        listed, unlisted, ignored, accn, filed = [], [], [], None, None
        res.flags.append(f"cover page unreadable: {type(e).__name__}")
    if not listed and not unlisted:
        res.status = "MULTI_CLASS"
        res.reasons.append("no single share count and cover-page share counts unreadable")
        return None
    if unlisted:
        res.status = "MULTI_CLASS"
        allc = listed + unlisted
        res.reasons.append("not every material share class has a listed ticker; classes: " + ", ".join(
            f"{c.member.split(':')[-1].replace('Member', '')} {c.shares / 1e6:,.1f}M shares"
            f"{' (' + c.symbol + ')' if c.symbol else ' (no ticker)'}" for c in allc))
        return None
    if ignored:
        res.flags.append("ignored share classes under 1% of shares: " + ", ".join(
            f"{c.member.split(':')[-1]} ({c.shares:,.0f} shares)" for c in ignored))
    known = sec.submissions(cik).get("tickers") or []
    for c in listed:
        c.symbol = cover.to_listed_ticker(c.symbol, known)
    if len(listed) > 1:
        res.flags.append("market cap summed over listed classes: " + ", ".join(c.symbol for c in listed))
    return {"listed": listed, "accn": accn, "filed": filed, "known": known}


def multi_class_mcap(cik: int, f: pd.DataFrame, p, plan: dict):
    """Sum over listed classes of shares x that class's own price, with each
    class's shares from the cover page of the filing for that period."""
    if p.label == "TTM":
        classes, filed, date = plan["listed"], plan["filed"], None
    else:
        accn = original_10k_accn(f, p.end)
        try:
            doc, filed = cover.primary_document(cik, accn)
            listed, unlisted, _ = cover.market_classes(cover.parse_cover(doc))
        except Exception:
            return None, "cover page unreadable for this year"
        if unlisted or not listed:
            return None, "share classes not all listed this year"
        for c in listed:
            c.symbol = cover.to_listed_ticker(c.symbol, plan["known"])
        classes, date = listed, p.end
    total, parts = 0.0, []
    for c in classes:
        close, sp = prices.history(c.symbol)
        price, _ = prices.close_on_or_before(close, date or (close.index.max() if not close.empty else None))
        if price is None:
            return None, f"no price for {c.symbol}"
        n = c.shares * derive.split_factor_after(sp, filed)
        total += n * price
        parts.append(f"{c.symbol} {n / 1e6:,.1f}M x {price:,.2f}")
    return total, "sum over listed classes: " + "; ".join(parts)


def trim_failed_years(res: derive.CompanyResult, chk: list) -> None:
    """Show only the contiguous fiscal years from FY0 that pass every check;
    fail the company when fewer than three remain."""
    failed = [c for c in chk if c.status == "FAIL"]
    if not failed or res.status != "OK":
        return
    fys = [p for p in res.periods if p.label.startswith("FY")]
    labels = [p.label for p in fys]
    first = min(labels.index(c.period) for c in failed if c.period in labels)
    if first < 3:
        res.status = "FAILED_CHECK"
        res.reasons += [f"{c.period} {c.name}: {c.detail}" for c in failed]
        return
    for c in failed:
        res.flags.append(f"{c.period} onward not shown: failed {c.name} ({c.detail})")
    keep = set(labels[:first])
    res.periods = [p for p in res.periods if p.label == "TTM" or p.label in keep]
    chk[:] = [c for c in chk if c.period == "TTM" or c.period in keep]


def apply_status(res: derive.CompanyResult, f: pd.DataFrame | None = None) -> None:
    """Keep the contiguous fiscal years with complete core inputs; fail the
    company below three. Records which years were dropped and why."""
    fys = [p for p in res.periods if p.label.startswith("FY")]
    keep = []
    for p in fys:
        miss = metrics.missing_core(p)
        if miss and p.label == "FY0" and f is not None and {"current_assets", "current_liabilities"} & set(miss) \
                and derive._tag_rows(f, "AssetsCurrent", "USD").empty:
            # Never splits its balance sheet into current and long-term: a
            # different business model (brokers, asset managers, homebuilders,
            # finance arms), held until its industry schema exists.
            res.status = "UNCLASSIFIED_BS"
            res.reasons.append("balance sheet not split into current and long-term; "
                               "schema pending for this business type")
        if miss:
            res.flags.append(f"{p.label} ({p.end.date()}) not shown: missing {', '.join(miss)}")
            break
        keep.append(p)
    ttm = next((p for p in res.periods if p.label == "TTM"), None)
    if ttm is not None:
        miss = metrics.missing_core(ttm)
        if miss:
            res.flags.append(f"TTM blank: missing {', '.join(miss)}")
    res.periods = ([ttm] if ttm is not None else []) + keep
    if res.status == "OK" and len(keep) < 3:
        res.status = "MISSING_CORE" if len(fys) >= 3 else "SHORT_HISTORY"
        res.reasons.append(f"{len(keep)} complete fiscal years (3 needed)")


def run(tickers: list[str], uni: pd.DataFrame | None = None, progress: bool = False) -> dict:
    if uni is None:
        uni = build_universe(fetch_sec_tickers()).companies
    out = {"summary": [], "inputs": [], "metrics": [], "latest": [], "checks": [], "prices": []}
    for n, t in enumerate(tickers, 1):
        if progress and n % 100 == 0:
            print(f"  {n}/{len(tickers)}", flush=True)
        try:
            _one(t, uni, out)
        except Exception as e:  # one bad company must not stop the run
            row = uni[uni["ticker"] == t]
            out["summary"].append({"ticker": t, "company": row["company"].iloc[0] if len(row) else None,
                                   "status": "ERROR", "reasons": f"{type(e).__name__}: {e}"})
    return out


def _one(t: str, uni: pd.DataFrame, out: dict) -> None:
    row = uni[uni["ticker"] == t]
    if row.empty:
        out["summary"].append({"ticker": t, "status": "NOT_IN_UNIVERSE"})
        return
    u = row.iloc[0]
    base = {"ticker": t, "company": u["company"], "size": u["size"], "sector": u["sector"],
            "sub_industry": u["sub_industry"], "tab": u.get("tab")}
    if u["status"] != "ACTIVE":
        out["summary"].append({**base, "status": u["status"], "reasons": u["status_reason"]})
        return
    cik = int(u["cik"])
    cf = sec.companyfacts(cik)
    if not cf:
        out["summary"].append({**base, "status": "NO_FACTS", "reasons": "no XBRL company facts at the SEC"})
        return
    f = factstore.flatten(cik, cf)
    close, splits = prices.history(u["yf_ticker"])
    res = derive.build_company(t, cik, f, splits)
    apply_status(res, f)
    share_plan = None
    if res.status == "OK" and derive._tag_rows(f, "dei:EntityCommonStockSharesOutstanding", "shares").empty:
        share_plan = share_classes(cik, res)
    # A later filing's comparative copy can be wrong (e.g. flipped signs); if a
    # year's cash flows fail the tie-out, retry with the originally filed values.
    for p in res.periods:
        if p.label.startswith("FY") and checks.cash_flow(p).status == "FAIL":
            orig = derive.original_cash_flows(f, p)
            trial = derive.Period(p.label, p.start, p.end, p.prior_end, {**p.values, **orig}, p.prior)
            if checks.cash_flow(trial).status == "PASS":
                p.values.update(orig)
    chk = checks.run(res) if res.periods else []
    trim_failed_years(res, chk)

    def shares_fn(p):
        if p.label == "TTM":
            if share_plan and len(share_plan["listed"]) == 1:
                c = share_plan["listed"][0]
                return Value(c.shares * derive.split_factor_after(splits, share_plan["filed"]),
                             "dei:EntityCommonStockSharesOutstanding (cover page, by class)",
                             share_plan["accn"], "", share_plan["filed"], note="cover-page count of the listed class")
            return current_shares(f, splits)
        return derive._shares_at(f, p.end, original_10k_accn(f, p.end), splits)

    mcap_fn = None
    if share_plan and len(share_plan["listed"]) > 1:
        def mcap_fn(p):
            return multi_class_mcap(cik, f, p, share_plan)

    per, latest, ctx = (metrics.company_metrics(res, close, splits, shares_fn, mcap_fn)
                        if res.periods else ({}, {}, {}))
    ttm = next((p for p in res.periods if p.label == "TTM"), None)
    fy0 = next((p for p in res.periods if p.label == "FY0"), None)
    out["summary"].append({
        **base, "status": res.status, "reasons": "; ".join(res.reasons),
        "FY0 end": fy0.end.date() if fy0 else None,
        "FY0 months behind": months_behind(fy0.end) if fy0 else None,
        "TTM end": ttm.end.date() if ttm else None,
        "TTM months behind": months_behind(ttm.end) if ttm else None,
        "fiscal years shown": sum(p.label.startswith("FY") for p in res.periods),
        "checks pass/partial/fail/not checkable": "/".join(
            str(sum(c.status == s for c in chk)) for s in ("PASS", "PARTIAL_PASS", "FAIL", "NOT_CHECKABLE")),
        "flags": "; ".join(res.flags + [fl for p in res.periods for fl in p.flags]),
    })
    for p in res.periods:
        for side, vals, d in (("", p.values, p.end), ("prior ", p.prior, p.prior_end)):
            for name, v in vals.items():
                if side and name not in derive.AVERAGED:
                    continue
                out["inputs"].append({
                    "ticker": t, "period": p.label, "balance at": side.strip() or "period end",
                    "period end": d.date() if d is not None else None, "input": name,
                    "value ($M)": None if v.value is None else v.value / 1e6 if name not in ("eps_diluted",) else v.value,
                    "tag": v.tag, "form": v.form, "filed": v.filed.date() if v.filed is not None else None,
                    "accession": v.accn,
                    "filing": sec.filing_index_url(cik, v.accn) if v.accn else None, "note": v.note})
        for mname, m in per.get(p.label, {}).items():
            out["metrics"].append({"ticker": t, "metric": mname, "period": p.label,
                                   "value": m.value, "note": m.note})
        c = ctx.get(p.label, {})
        out["prices"].append({"ticker": t, "period": p.label, **{k: c.get(k) for k in
                              ("price", "price_date", "shares", "shares_tag", "shares_note", "market_cap")}})
    for mname, m in latest.items():
        out["latest"].append({"ticker": t, "metric": mname, "value": m.value, "note": m.note})
    out["checks"] += [{"ticker": t, "period": c.period, "check": c.name, "status": c.status,
                       "detail": c.detail} for c in chk]


PERIODS = ["TTM"] + [f"FY{-i if i else 0}" for i in range(derive.N_FY)]
METRIC_ORDER = ["ROE", "ROIC", "Gross margin", "P/E", "EV/EBITDA", "Debt/Equity", "Current ratio",
                "Interest coverage", "FCF conversion"]
LATEST_ORDER = ["Gross margin stability", "3-year revenue growth", "PEG"]
PERCENT = {"ROE", "ROIC", "Gross margin", "Gross margin stability", "3-year revenue growth"}


def metrics_wide(out: dict) -> tuple[pd.DataFrame, dict]:
    """One row per company; one column per metric and period. Returns the
    table and a {(row, column): note} map for cell comments."""
    per = {(m["ticker"], m["metric"], m["period"]): m for m in out["metrics"]}
    lat = {(m["ticker"], m["metric"]): m for m in out["latest"]}
    rows, notes = [], {}
    for i, sm in enumerate(out["summary"]):
        t = sm["ticker"]
        row = {"ticker": t, "company": sm.get("company"), "size": sm.get("size"),
               "tab": sm.get("tab"), "status": sm.get("status")}
        for metric in METRIC_ORDER:
            for p in PERIODS:
                col = f"{metric} {p}"
                m = per.get((t, metric, p))
                row[col] = None if m is None else m["value"]
                if m is not None and m.get("note"):
                    notes[(i, col)] = m["note"]
        for metric in LATEST_ORDER:
            col = f"{metric} (latest)"
            m = lat.get((t, metric))
            row[col] = None if m is None else m["value"]
            if m is not None and m.get("note"):
                notes[(i, col)] = m["note"]
        rows.append(row)
    return pd.DataFrame(rows), notes


def base_metric(col: str) -> str:
    return col[: -len(" (latest)")] if col.endswith(" (latest)") else col.rsplit(" ", 1)[0]


def _round(v, percent):
    if v is None or isinstance(v, str) or pd.isna(v):
        return v
    if v == float("inf"):
        return "no debt"
    return round(float(v), 4 if percent else 2)


def write_workbook(out: dict, path, extra: dict | None = None, include_inputs: bool = True) -> None:
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font
    from openpyxl.utils import get_column_letter

    wide, notes = metrics_wide(out)
    for col in wide.columns[5:]:
        pct = base_metric(col) in PERCENT
        wide[col] = wide[col].map(lambda v, pct=pct: _round(v, pct))

    prices_df = pd.DataFrame(out["prices"])
    if not prices_df.empty:
        prices_df["shares (M)"] = prices_df.pop("shares") / 1e6
        prices_df["market cap ($M)"] = prices_df.pop("market_cap") / 1e6
    sheets = {**(extra or {}), "Summary": pd.DataFrame(out["summary"]), "Metrics (unscored)": wide}
    if include_inputs:
        sheets["Inputs"] = pd.DataFrame(out["inputs"])
    sheets["Checks"] = pd.DataFrame(out["checks"])
    sheets["Prices and shares"] = prices_df
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        for name, df in sheets.items():
            df.to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            cols = list(df.columns)
            for row in ws.iter_rows():
                for cell in row:
                    cell.font = Font(name="Arial", size=10, bold=cell.row == 1)
                    if isinstance(cell.value, float):
                        cell.number_format = "#,##0.00"
            for i, col in enumerate(cols, 1):
                width = max([len(str(col))] + [len(str(x)) for x in df[col].head(200)]) + 2
                ws.column_dimensions[get_column_letter(i)].width = min(width, 60)
            ws.freeze_panes = "B2" if name != "Metrics (unscored)" else "F2"
            if name == "Metrics (unscored)":
                ws.row_dimensions[1].height = 42
                for i, col in enumerate(cols, 1):
                    ws.cell(1, i).alignment = Alignment(wrap_text=True, vertical="top")
                    if i > 5:
                        ws.column_dimensions[get_column_letter(i)].width = 11
                        if base_metric(col) in PERCENT:
                            for r in range(2, ws.max_row + 1):
                                if isinstance(ws.cell(r, i).value, float):
                                    ws.cell(r, i).number_format = "0.00%"
                for (ri, col), note in notes.items():
                    c = ws.cell(ri + 2, cols.index(col) + 1)
                    c.comment = Comment(note, "pipeline")
            if "filing" in cols:
                ci = cols.index("filing") + 1
                for r in range(2, ws.max_row + 1):
                    c = ws.cell(r, ci)
                    if c.value:
                        c.hyperlink, c.value = c.value, "open filing"
                        c.font = Font(name="Arial", size=10, color="0563C1", underline="single")


if __name__ == "__main__":
    tickers = sys.argv[1:] or GOLDEN
    result = run(tickers)
    path = config.OUT_DIR / "golden_set_review.xlsx"
    write_workbook(result, path)
    print(pd.DataFrame(result["summary"]).to_string())
    print("wrote", path)
