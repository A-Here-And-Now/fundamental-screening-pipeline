"""Layer 3: derivations.

Turns one company's flattened facts into input values for each period shown
(TTM, FY0 .. FY-4), each with provenance, plus the extra balance sheets the
two-point averages need. All selection rules live here:

* Annual flows: 10-K family facts spanning 357-371 days, ending on the fiscal
  year-end; the latest-filed fact wins (restatements replace originals).
* Balance sheet items: instant facts dated on the period end, latest filed.
* TTM flows: YTD(current) + FY0 - YTD(same period last year), all as filed.
* Per-share figures and share counts are put on today's share basis using
  splits that happened after the fact's filing date (a filing already reflects
  earlier splits, per SEC SAB Topic 4C).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import timedelta

import numpy as np
import pandas as pd
import yaml

from . import config

ANNUAL_FORMS = {"10-K", "10-K/A", "20-F", "40-F"}
QUARTER_FORMS = {"10-Q", "10-Q/A"}
ANNUAL_DAYS = (357, 371)
END_TOL = timedelta(days=4)
START_TOL = timedelta(days=7)
N_FY = 5  # fiscal years shown

CORE = ["net_income", "equity", "operating_income", "income_tax", "pretax_income", "debt",
        "cash", "current_assets", "current_liabilities", "interest_expense",
        "operating_cash_flow"]
# capex and interest expense each feed one metric (FCF conversion, interest
# coverage); when unreported, that metric is blank and flagged instead.
ANCHORS = ["revenue", "net_income", "operating_cash_flow"]

CONCEPTS = yaml.safe_load((config.CONFIG_DIR / "concepts.yaml").read_text())
UNIT = {"duration": "USD", "instant": "USD", "per_share": "USD/shares", "shares": "shares"}


@dataclass
class Value:
    value: float | None
    tag: str = ""
    accn: str = ""
    form: str = ""
    filed: pd.Timestamp | None = None
    start: pd.Timestamp | None = None
    end: pd.Timestamp | None = None
    note: str = ""


@dataclass
class Period:
    label: str                 # TTM, FY0, FY-1, ...
    start: pd.Timestamp | None
    end: pd.Timestamp
    prior_end: pd.Timestamp | None   # balance-sheet date one year earlier (for averages)
    values: dict[str, Value] = field(default_factory=dict)
    prior: dict[str, Value] = field(default_factory=dict)   # balance sheet at prior_end
    flags: list[str] = field(default_factory=list)


@dataclass
class CompanyResult:
    ticker: str
    cik: int
    periods: list[Period]
    fy_ends: list[pd.Timestamp]
    status: str = "OK"
    reasons: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- selection

_INDEX: dict[int, tuple[pd.DataFrame, dict]] = {}
_EMPTY: dict[int, pd.DataFrame] = {}


def _tag_rows(facts: pd.DataFrame, tag: str, unit: str) -> pd.DataFrame:
    """Facts for one tag and unit. Groups each company's facts once, so the
    many lookups per company stay fast."""
    key = id(facts)
    hit = _INDEX.get(key)
    if hit is None or hit[0] is not facts:
        _INDEX.clear()
        hit = (facts, {k: g for k, g in facts.groupby(["taxonomy", "tag", "unit"], sort=False)})
        _INDEX[key] = hit
        _EMPTY[0] = facts.iloc[0:0]
    tax, _, name = tag.rpartition(":")
    return hit[1].get((tax or "us-gaap", name, unit), _EMPTY[0])


def _latest(rows: pd.DataFrame, earliest: bool = False) -> pd.Series | None:
    if rows.empty:
        return None
    rows = rows.sort_values(["filed", "accn"])
    return rows.iloc[0] if earliest else rows.iloc[-1]


def _mk(row: pd.Series, tag: str, value=None, note="") -> Value:
    return Value(float(row["val"]) if value is None else value, tag, row["accn"], row["form"],
                 row["filed"], row["start"] if pd.notna(row["start"]) else None, row["end"], note)


def pick_duration(facts, name, end, start=None, forms=ANNUAL_FORMS, days=ANNUAL_DAYS,
                  earliest: bool = False) -> Value:
    """`earliest=True` takes the originally filed value instead of the latest."""
    spec = CONCEPTS[name]
    for tag in spec["tags"]:
        r = _tag_rows(facts, tag, UNIT[spec["kind"]])
        r = r[r["form"].isin(forms) & r["start"].notna() & ((r["end"] - end).abs() <= END_TOL)]
        if start is not None:
            r = r[(r["start"] - start).abs() <= START_TOL]
        if days is not None:
            r = r[r["days"].between(*days)]
        row = _latest(r, earliest)
        if row is not None:
            note = "net interest tag" if tag in spec.get("flag_if_tag", []) else ""
            return _mk(row, tag, note=note)
    parts = spec.get("sum_fallback")
    if parts:
        vals = []
        for tag in parts:
            r = _tag_rows(facts, tag, UNIT[spec["kind"]])
            r = r[r["form"].isin(forms) & r["start"].notna() & ((r["end"] - end).abs() <= END_TOL)]
            if start is not None:
                r = r[(r["start"] - start).abs() <= START_TOL]
            if days is not None:
                r = r[r["days"].between(*days)]
            row = _latest(r)
            if row is None:
                return Value(None)
            vals.append((tag, row))
        last = max(vals, key=lambda x: x[1]["filed"])[1]
        return _mk(last, "+".join(t for t, _ in vals), value=float(sum(r["val"] for _, r in vals)),
                   note="sum of parts; no total reported")
    return Value(None)


def pick_instant(facts, name, date) -> Value:
    spec = CONCEPTS[name]
    for tag in spec["tags"]:
        r = _tag_rows(facts, tag, UNIT[spec["kind"]])
        r = r[r["start"].isna() & ((r["end"] - date).abs() <= END_TOL)]
        row = _latest(r)
        if row is not None:
            return _mk(row, tag)
    return Value(None)


def _instant_tag(facts, tag, date) -> Value:
    r = _tag_rows(facts, tag, "USD")
    row = _latest(r[r["start"].isna() & ((r["end"] - date).abs() <= END_TOL)])
    return _mk(row, tag) if row is not None else Value(None)


DEBT_BUCKETS = ["debt_total_reported", "debt_long_term", "debt_current", "short_term_borrowings"]
FINANCE_LEASE_TAGS = ["FinanceLeaseLiability", "FinanceLeaseLiabilityNoncurrent", "FinanceLeaseLiabilityCurrent"]


def _last_debt_date(facts):
    """Latest balance-sheet date at which any debt tag is reported (or None)."""
    tags = [t for b in DEBT_BUCKETS for t in CONCEPTS[b]["tags"]] + FINANCE_LEASE_TAGS
    ends = [r.loc[r["start"].isna(), "end"].max() for r in (_tag_rows(facts, t, "USD") for t in tags) if not r.empty]
    ends = [e for e in ends if pd.notna(e)]
    return max(ends) if ends else None


def _balance_sheet_accn(facts, date) -> str | None:
    """Accession of the latest filing whose balance sheet is dated `date`."""
    r = _tag_rows(facts, "Assets", "USD")
    row = _latest(r[r["start"].isna() & ((r["end"] - date).abs() <= END_TOL)])
    return None if row is None else row["accn"]


_DEBT_WORDS = re.compile(r"Debt|Borrowing|NotesPayable|CommercialPaper|LineOfCredit|ConvertibleNotes|SeniorNotes")
_NOT_DEBT = re.compile(r"Securities|Investment|AvailableForSale|HeldToMaturity|Receivable")


def _filing_tags_debt(facts, accn) -> bool:
    """Whether a filing mentions debt anywhere: balances, borrowings,
    repayments or note terms. Some filers tag debt only by segment (which the
    SEC data drops) yet still report debt activity."""
    r = facts[facts["accn"] == accn]
    tags = r["tag"].unique()
    return any(_DEBT_WORDS.search(t) and not _NOT_DEBT.search(t) for t in tags)


def debt_total(facts, date, fy0_end=None) -> Value:
    """Interest-bearing debt at a date, assembled without double counting.

    Preference: a reported total (which includes the current portion) plus
    short-term borrowings; otherwise long-term (noncurrent) plus current debt.
    Each bucket contributes at most one tag. Finance leases are added when the
    chosen tags exclude them. A company that never tags debt anywhere has zero
    debt; one that tags debt at other dates but not this one is missing.
    """
    parts: list[Value] = []
    total = pick_instant(facts, "debt_total_reported", date)
    if total.value is not None:
        parts.append(total)
        if total.tag != "DebtLongtermAndShorttermCombinedAmount":
            stb = pick_instant(facts, "short_term_borrowings", date)
            if stb.value is not None:
                parts.append(stb)
    else:
        lt = pick_instant(facts, "debt_long_term", date)
        cur = pick_instant(facts, "debt_current", date)
        for v in (lt, cur):
            if v.value is not None:
                parts.append(v)
        # DebtCurrent already includes short-term borrowings; the narrower tags do not.
        if cur.tag != "DebtCurrent":
            stb = pick_instant(facts, "short_term_borrowings", date)
            if stb.value is not None:
                parts.append(stb)
    if not any("Lease" in p.tag for p in parts):
        fl = _instant_tag(facts, "FinanceLeaseLiability", date)
        if fl.value is not None:
            parts.append(fl)
        else:
            parts += [v for v in (_instant_tag(facts, t, date) for t in FINANCE_LEASE_TAGS[1:])
                      if v.value is not None]
    if not parts:
        last = _last_debt_date(facts)
        if last is None:
            return Value(0.0, note="no debt tags in any filing; treated as zero debt")
        # Debt last reported before both this date and the latest 10-K: repaid.
        if date > last + END_TOL and (fy0_end is None or fy0_end > last + END_TOL):
            return Value(0.0, note=f"no debt tagged since {last.date()}; treated as repaid (zero)")
        # The filing that reports this balance sheet mentions no debt at all:
        # the company had none then (it borrowed later).
        accn = _balance_sheet_accn(facts, date)
        if accn is not None and not _filing_tags_debt(facts, accn):
            return Value(0.0, note=f"filing {accn} reports no debt; treated as zero")
        return Value(None, note="debt tagged at other dates but not this one")
    base = max(parts, key=lambda p: p.filed or pd.Timestamp(0))
    return Value(float(sum(p.value for p in parts)), "+".join(p.tag for p in parts),
                 base.accn, base.form, base.filed, None, base.end)


# ---------------------------------------------------------------- calendar

def fiscal_year_ends(facts: pd.DataFrame) -> list[pd.Timestamp]:
    ends = []
    for name in ANCHORS:
        for tag in CONCEPTS[name]["tags"]:
            r = _tag_rows(facts, tag, "USD")
            r = r[r["form"].isin(ANNUAL_FORMS) & r["days"].between(*ANNUAL_DAYS)]
            ends += r["end"].tolist()
    merged: list[pd.Timestamp] = []
    for e in sorted(set(ends), reverse=True):
        if not merged or (merged[-1] - e) > timedelta(days=20):
            merged.append(e)
    return merged


def latest_quarter_end(facts, fy0_end) -> pd.Timestamp | None:
    best = None
    for name in ANCHORS:
        for tag in CONCEPTS[name]["tags"]:
            r = _tag_rows(facts, tag, "USD")
            r = r[r["form"].isin(QUARTER_FORMS) & r["start"].notna()
                  & ((r["start"] - (fy0_end + timedelta(days=1))).abs() <= START_TOL)
                  & (r["end"] > fy0_end)]
            if not r.empty and (best is None or r["end"].max() > best):
                best = r["end"].max()
    return best


# ---------------------------------------------------------------- splits

def split_factor_after(splits: pd.Series | None, filed) -> float:
    """Product of split ratios with an ex-date after `filed`."""
    if splits is None or splits.empty or filed is None:
        return 1.0
    idx = splits.index.tz_localize(None) if splits.index.tz is not None else splits.index
    after = splits[idx > pd.Timestamp(filed)]
    return float(np.prod(after.values)) if len(after) else 1.0


# ---------------------------------------------------------------- per period

DURATION_INPUTS = [k for k, v in CONCEPTS.items() if v["kind"] in ("duration", "per_share")]
INSTANT_INPUTS = ["total_assets", "total_liabilities", "liabilities_and_equity", "equity",
                  "equity_incl_nci", "temporary_equity", "cash", "current_assets",
                  "current_liabilities", "receivables"]  # equity_incl_nci is reassembled below
AVERAGED = ["equity", "equity_incl_nci", "cash", "debt"]


def _balance_sheet(facts, date, fy0_end=None) -> dict[str, Value]:
    out = {k: pick_instant(facts, k, date) for k in INSTANT_INPUTS}
    out["debt"] = debt_total(facts, date, fy0_end)
    # Total equity = parent equity + noncontrolling interest. The combined tag
    # is used only when parent equity is not tagged (some filers mis-tag it).
    eq, nci = out["equity"], pick_instant(facts, "minority_interest", date)
    if eq.value is not None and eq.tag == "StockholdersEquity":
        out["equity_incl_nci"] = Value(eq.value + (nci.value or 0.0),
                                       "StockholdersEquity" + ("+MinorityInterest" if nci.value is not None else ""),
                                       eq.accn, eq.form, eq.filed, None, eq.end)
    return out


def nearest_balance_date(facts, target, tol_days: int = 14):
    """The balance-sheet date closest to `target` (quarters can end on a
    different weekday each year)."""
    r = _tag_rows(facts, "Assets", "USD")
    r = r[r["start"].isna()]
    if r.empty:
        return target
    diffs = (r["end"] - target).abs()
    best = diffs.idxmin()
    return r.loc[best, "end"] if diffs[best] <= timedelta(days=tol_days) else target


def _shares_at(facts, period_end, accn_hint, splits) -> Value:
    """Shares outstanding at a period end, on today's share basis."""
    v = pick_instant(facts, "shares_outstanding", period_end)
    if v.value is None and accn_hint:
        r = _tag_rows(facts, "dei:EntityCommonStockSharesOutstanding", "shares")
        row = _latest(r[r["accn"] == accn_hint])
        if row is not None:
            v = _mk(row, "dei:EntityCommonStockSharesOutstanding", note="cover-page count")
    if v.value is None:
        r = _tag_rows(facts, "WeightedAverageNumberOfDilutedSharesOutstanding", "shares")
        r = r[(r["end"] - period_end).abs() <= END_TOL]
        row = _latest(r.sort_values("days"))
        if row is not None:
            v = _mk(row, "WeightedAverageNumberOfDilutedSharesOutstanding",
                    note="diluted weighted-average shares")
    if v.value is not None:
        f = split_factor_after(splits, v.filed)
        if f != 1.0:
            v.value *= f
            v.note = (v.note + f"; x{f:g} for later splits").strip("; ")
    return v


def _pretax_from_parts(values: dict[str, Value]) -> None:
    """Pre-tax income = net income + income tax, when no pre-tax line is tagged."""
    if values.get("pretax_income", Value(None)).value is not None:
        return
    ni, tx = values.get("net_income", Value(None)), values.get("income_tax", Value(None))
    if ni.value is not None and tx.value is not None:
        values["pretax_income"] = Value(ni.value + tx.value, f"{ni.tag}+{tx.tag}", ni.accn, ni.form,
                                        ni.filed, ni.start, ni.end,
                                        note="net income + income tax; no pre-tax line reported")


def build_company(ticker: str, cik: int, facts: pd.DataFrame, splits=None) -> CompanyResult:
    fy_ends = fiscal_year_ends(facts)
    res = CompanyResult(ticker, cik, [], fy_ends)
    if len(fy_ends) < 3:
        res.status, res.reasons = "SHORT_HISTORY", [f"{len(fy_ends)} fiscal years found"]
        return res

    # Fiscal years shown: FY0 .. FY-4, plus one more year-end for averages.
    shown = fy_ends[: N_FY + 1]
    for a, b in zip(shown[:-1], shown[1:]):
        gap = (a - b).days
        if not (ANNUAL_DAYS[0] - 1 <= gap <= ANNUAL_DAYS[1] + 1):
            res.flags.append(f"fiscal year-end moved: {b.date()} to {a.date()} ({gap} days)")
            shown = shown[: shown.index(a) + 1]
            res.status, res.reasons = "FY_CHANGE", [res.flags[-1]]
            break

    fys: list[Period] = []
    for i, end in enumerate(shown[:N_FY]):
        prior_end = shown[i + 1] if i + 1 < len(shown) else None
        p = Period(f"FY{-i if i else 0}", None, end, prior_end)
        for name in DURATION_INPUTS:
            p.values[name] = pick_duration(facts, name, end)
        _pretax_from_parts(p.values)
        p.start = next((v.start for v in p.values.values() if v.start is not None), None)
        p.values.update(_balance_sheet(facts, end, shown[0]))
        if prior_end is not None:
            p.prior = _balance_sheet(facts, prior_end, shown[0])
        fys.append(p)

    ttm = _build_ttm(facts, fys)
    res.periods = [ttm] + fys if ttm else fys
    return res


def _build_ttm(facts, fys: list[Period]) -> Period | None:
    fy0 = fys[0]
    q = latest_quarter_end(facts, fy0.end)
    if q is None:  # latest filing is the 10-K: TTM equals FY0
        p = Period("TTM", fy0.start, fy0.end, fy0.prior_end, dict(fy0.values), dict(fy0.prior))
        p.flags.append("TTM equals FY0 (no later 10-Q)")
        return p
    if len(fys) < 2:
        return None
    cur_start = fy0.end + timedelta(days=1)
    prior_start = fys[1].end + timedelta(days=1)
    p = Period("TTM", None, q, None)
    for name in DURATION_INPUTS:
        if CONCEPTS[name]["kind"] == "per_share":
            continue  # per-share figures are not additive; TTM EPS is not used
        ytd = pick_duration(facts, name, q, start=cur_start, forms=QUARTER_FORMS, days=None)
        if ytd.value is None:
            p.values[name] = Value(None, note="no current-year YTD fact")
            continue
        ytd_days = (ytd.end - ytd.start).days + 1
        prior_end = q - (fy0.end - fys[1].end)
        prv = pick_duration(facts, name, prior_end, start=prior_start,
                            forms=QUARTER_FORMS | ANNUAL_FORMS, days=(ytd_days - 10, ytd_days + 10))
        fy = fy0.values.get(name, Value(None))
        if prv.value is None or fy.value is None:
            p.values[name] = Value(None, note="prior-year YTD or FY0 missing")
            continue
        p.values[name] = Value(ytd.value + fy.value - prv.value, f"{ytd.tag} (TTM)", ytd.accn,
                               ytd.form, ytd.filed, None, q,
                               note=f"YTD {ytd.value:,.0f} + FY0 {fy.value:,.0f} - prior YTD {prv.value:,.0f}")
    _pretax_from_parts(p.values)
    p.start = q - timedelta(days=364)
    p.values.update(_balance_sheet(facts, q, fy0.end))
    p.prior_end = nearest_balance_date(facts, q - (fy0.end - fys[1].end))
    p.prior = _balance_sheet(facts, p.prior_end, fy0.end)
    return p


CASH_FLOW_INPUTS = ["operating_cash_flow", "investing_cash_flow", "financing_cash_flow", "fx_effect",
                    "change_in_cash", "discontinued_cash_flow", "capex"]


def original_cash_flows(facts, period: Period) -> dict[str, Value]:
    """The cash-flow inputs as originally filed (used when a later filing's
    comparative copy fails the tie-out)."""
    out = {}
    for name in CASH_FLOW_INPUTS:
        v = pick_duration(facts, name, period.end, earliest=True)
        if v.value is not None:
            v.note = (v.note + "; as originally filed (later copy failed tie-out)").strip("; ")
        out[name] = v
    return out
