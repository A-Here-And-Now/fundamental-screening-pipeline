"""Reference computation of the base-schema metrics in Python.

The workbook computes these with spreadsheet formulas; this module produces
the same numbers so each run can cross-check the sheet, and so the golden set
can be reviewed before the workbook writer exists. Validity rules follow the
spec: an invalid metric is None with a reason, never a misleading number.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from . import prices as px
from .derive import CORE, CompanyResult, Period, Value, split_factor_after

TAX_RATE_MAX = 0.50


@dataclass
class M:
    value: float | None
    note: str = ""


def _v(d: dict[str, Value], k):
    v = d.get(k)
    return None if v is None else v.value


def _avg(p: Period, k):
    a, b = _v(p.values, k), _v(p.prior, k)
    return None if a is None or b is None else (a + b) / 2


def operating_income(p: Period) -> tuple[float | None, str]:
    oi = _v(p.values, "operating_income")
    if oi is not None:
        return oi, ""
    rev, ce = _v(p.values, "revenue"), _v(p.values, "costs_and_expenses")
    if rev is not None and ce is not None:
        return rev - ce, "operating income = revenue - total costs and expenses"
    pt, ie = _v(p.values, "pretax_income"), _v(p.values, "interest_expense")
    if pt is not None and ie is not None:
        return pt + ie, "operating income from pre-tax income + interest expense"
    return None, "operating income missing"


def tax_rate(p: Period) -> tuple[float | None, str]:
    pt, tx = _v(p.values, "pretax_income"), _v(p.values, "income_tax")
    if pt is None or tx is None:
        return None, "pre-tax income or tax missing"
    if pt <= 0:
        return 0.0, "pre-tax loss: 0% rate"
    t = tx / pt
    if 0 <= t <= TAX_RATE_MAX:
        return t, ""
    return None, f"effective tax rate {t:.0%} outside 0-50%: blank and flagged"


def missing_core(p: Period) -> list[str]:
    miss = []
    for k in CORE:
        if k == "operating_income":
            if operating_income(p)[0] is None:
                miss.append(k)
        elif k == "interest_expense":
            # Provisional (needs approval): a company with debt that no longer
            # reports interest expense keeps its other metrics; only interest
            # coverage goes blank and is flagged.
            continue
        elif _v(p.values, k) is None:
            miss.append(k)
    return miss


def period_metrics(p: Period, mcap: float | None) -> dict[str, M]:
    v = p.values
    ni, oi = _v(v, "net_income"), operating_income(p)[0]
    out: dict[str, M] = {}

    eq = _avg(p, "equity")
    out["ROE"] = M(ni / eq) if (ni is not None and eq and eq > 0) else M(None, "average equity <= 0 or missing")

    t, tnote = tax_rate(p)
    ic = None
    if all(_avg(p, k) is not None for k in ("debt", "equity_incl_nci", "cash")):
        ic = _avg(p, "debt") + _avg(p, "equity_incl_nci") - _avg(p, "cash")
    if oi is None or ic is None:
        out["ROIC"] = M(None, "inputs missing")
    elif ic <= 0:
        out["ROIC"] = M(None, "invested capital <= 0")
    elif t is None:
        out["ROIC"] = M(None, tnote)
    else:
        out["ROIC"] = M(oi * (1 - t) / ic, tnote)

    rev, cogs = _v(v, "revenue"), _v(v, "cost_of_revenue")
    out["Gross margin"] = M((rev - cogs) / rev) if (rev and rev > 0 and cogs is not None) else M(None, "revenue or cost of revenue missing")

    out["P/E"] = M(mcap / ni) if (mcap and ni and ni > 0) else M(None, "net income <= 0 or no market cap")

    debt, cash, da = _v(v, "debt"), _v(v, "cash"), _v(v, "d_and_a")
    ebitda = oi + da if (oi is not None and da is not None) else None
    if mcap and ebitda and ebitda > 0 and debt is not None and cash is not None:
        out["EV/EBITDA"] = M((mcap + debt - cash) / ebitda)
    else:
        out["EV/EBITDA"] = M(None, "EBITDA <= 0 or inputs missing")

    e = _v(v, "equity")
    out["Debt/Equity"] = M(debt / e) if (debt is not None and e and e > 0) else M(None, "equity <= 0 or missing")

    ca, cl = _v(v, "current_assets"), _v(v, "current_liabilities")
    out["Current ratio"] = M(ca / cl) if (ca is not None and cl and cl > 0) else M(None, "current liabilities missing")

    ie = _v(v, "interest_expense")
    if oi is None:
        out["Interest coverage"] = M(None, "operating income missing")
    elif ie is None and (debt or 0) > 0:
        out["Interest coverage"] = M(None, "interest expense not reported despite debt: blank and flagged")
    elif not ie:
        out["Interest coverage"] = M(float("inf"), "no debt")
    else:
        out["Interest coverage"] = M(oi / abs(ie))

    cfo, capex = _v(v, "operating_cash_flow"), _v(v, "capex")
    if capex is None:
        out["FCF conversion"] = M(None, "capex not reported: blank and flagged")
    elif cfo is not None and ni and ni > 0:
        out["FCF conversion"] = M((cfo - capex) / ni)
    else:
        out["FCF conversion"] = M(None, "net income <= 0 or inputs missing")
    return out


def cagr(a, b, years):
    if a is None or b is None or a <= 0 or b <= 0:
        return None
    return (b / a) ** (1 / years) - 1


def company_metrics(res: CompanyResult, close, splits, shares_fn, mcap_fn=None) -> tuple[dict, dict, dict]:
    """Per-period metrics, latest-only metrics, and per-period price context.
    `mcap_fn(period) -> (market cap, note)` overrides price x shares, for
    companies with several listed share classes."""
    per, ctx = {}, {}
    for p in res.periods:
        if p.label == "TTM":
            price, pdate = px.close_on_or_before(close, close.index.max()) if close is not None else (None, None)
        else:
            price, pdate = px.close_on_or_before(close, p.end) if close is not None else (None, None)
        sh = shares_fn(p)
        mcap = price * sh.value if (price and sh.value) else None
        note = sh.note
        if mcap_fn is not None:
            mcap, note = mcap_fn(p)
        ctx[p.label] = {"price": price, "price_date": pdate, "shares": sh.value,
                        "shares_tag": sh.tag, "shares_note": note, "market_cap": mcap}
        per[p.label] = period_metrics(p, mcap)

    fys = [p for p in res.periods if p.label.startswith("FY")]
    latest: dict[str, M] = {}
    gms = [per[p.label]["Gross margin"].value for p in fys]
    gms = [g for g in gms if g is not None]
    latest["Gross margin stability"] = M(float(np.std(gms, ddof=1))) if len(gms) >= 3 else M(None, "fewer than 3 gross margin years")

    def fy(label):
        return next((p for p in fys if p.label == label), None)

    f0, f3 = fy("FY0"), fy("FY-3")
    if f0 and f3:
        latest["3-year revenue growth"] = M(cagr(_v(f3.values, "revenue"), _v(f0.values, "revenue"), 3))
        e0, e3 = f0.values.get("eps_diluted"), f3.values.get("eps_diluted")
        adj = []
        for e in (e3, e0):
            adj.append(None if e is None or e.value is None else e.value / split_factor_after(splits, e.filed))
        g = cagr(adj[0], adj[1], 3)
        pe = per.get("TTM", {}).get("P/E")
        if pe and pe.value and g and g > 0:
            latest["PEG"] = M(pe.value / (g * 100), f"3-year diluted EPS growth {g:.1%}")
        else:
            latest["PEG"] = M(None, "P/E invalid, EPS start <= 0 or growth <= 0")
    else:
        latest["3-year revenue growth"] = M(None, "fewer than 4 fiscal years")
        latest["PEG"] = M(None, "fewer than 4 fiscal years")
    return per, latest, ctx
