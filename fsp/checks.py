"""Validation checks, each resting on an accounting identity or a definition.

A failure means the pipeline picked the wrong number, not that the company is
unusual. Each check returns PASS, FAIL or NOT_CHECKABLE (inputs not reported).
Tolerances are starting values, reviewed in the golden-set run.
"""
from __future__ import annotations

from dataclasses import dataclass

from .derive import ANNUAL_DAYS, CompanyResult, Period

BALANCE_TOL = 0.005      # 0.5% of total assets
CASHFLOW_TOL = 0.005     # 0.5% of the largest cash-flow section
MIN_ABS_TOL = 1_000_000  # never stricter than $1M


@dataclass
class Check:
    period: str
    name: str
    status: str
    detail: str


def _v(p: Period, k):
    v = p.values.get(k)
    return None if v is None else v.value


def balance_sheet(p: Period) -> Check:
    a, l = _v(p, "total_assets"), _v(p, "total_liabilities")
    eq = _v(p, "equity_incl_nci")
    if l is None and a is not None:
        # No total-liabilities line: confirm only that the assets total we
        # picked matches the balance sheet's liabilities-and-equity total.
        le = _v(p, "liabilities_and_equity")
        if le is None:
            return Check(p.label, "balance_sheet", "NOT_CHECKABLE", "no liabilities totals reported")
        ok = abs(a - le) <= max(abs(a) * BALANCE_TOL, MIN_ABS_TOL)
        return Check(p.label, "balance_sheet", "PARTIAL_PASS" if ok else "FAIL",
                     f"no total-liabilities line; assets {a:,.0f} vs liabilities-and-equity {le:,.0f}")
    if a is None or eq is None:
        return Check(p.label, "balance_sheet", "NOT_CHECKABLE", "missing assets or equity")
    temp = _v(p, "temporary_equity") or 0.0
    diff = a - (l + eq + temp)
    tol = max(abs(a) * BALANCE_TOL, MIN_ABS_TOL)
    return Check(p.label, "balance_sheet", "PASS" if abs(diff) <= tol else "FAIL",
                 f"assets {a:,.0f} vs liabilities+equity {l + eq + temp:,.0f} (diff {diff:,.0f})")


def cash_flow(p: Period) -> Check:
    cfo, cfi, cff = (_v(p, k) for k in ("operating_cash_flow", "investing_cash_flow", "financing_cash_flow"))
    chg = p.values.get("change_in_cash")
    if None in (cfo, cfi, cff) or chg is None or chg.value is None:
        return Check(p.label, "cash_flow", "NOT_CHECKABLE", "a cash-flow total is not reported")
    fx = _v(p, "fx_effect") or 0.0
    includes_fx = "IncludingExchangeRateEffect" in chg.tag or chg.tag == "CashAndCashEquivalentsPeriodIncreaseDecrease"
    total = cfo + cfi + cff + (fx if includes_fx else 0.0)
    diff = total - chg.value
    if includes_fx and abs(diff) > MIN_ABS_TOL and abs(diff + fx) <= MIN_ABS_TOL:
        diff += fx  # tag reported change before FX despite its name
    tol = max(max(abs(cfo), abs(cfi), abs(cff)) * CASHFLOW_TOL, MIN_ABS_TOL)
    return Check(p.label, "cash_flow", "PASS" if abs(diff) <= tol else "FAIL",
                 f"sections {total:,.0f} vs change in cash {chg.value:,.0f} (diff {diff:,.0f})")


def period_length(res: CompanyResult) -> list[Check]:
    out = []
    for p in res.periods:
        if p.label == "TTM":
            continue
        durs = {(v.end - v.start).days + 1 for v in p.values.values()
                if v.value is not None and v.start is not None}
        bad = [d for d in durs if not ANNUAL_DAYS[0] <= d <= ANNUAL_DAYS[1]]
        out.append(Check(p.label, "period_length", "FAIL" if bad else "PASS",
                         f"annual spans {sorted(durs)} days" if durs else "no annual facts"))
    return out


def run(res: CompanyResult) -> list[Check]:
    out = period_length(res)
    for p in res.periods:
        if p.label != "TTM":
            out.append(balance_sheet(p))
            out.append(cash_flow(p))
    return out
