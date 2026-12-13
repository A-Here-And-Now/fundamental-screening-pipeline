"""Unit tests for the selection and derivation rules, on synthetic facts."""
import pandas as pd
import pytest

from fsp import checks, derive, metrics
from fsp.derive import Period, Value


def fact(tag, val, start, end, form="10-K", filed="2025-02-01", accn="A1", unit="USD", tax="us-gaap"):
    s = pd.Timestamp(start) if start else pd.NaT
    e = pd.Timestamp(end)
    return dict(cik=1, taxonomy=tax, tag=tag, unit=unit, start=s, end=e, val=val, accn=accn, fy=None,
                fp=None, form=form, filed=pd.Timestamp(filed), frame=None,
                days=(e - s).days + 1 if start else None)


def frame(rows):
    return pd.DataFrame(rows)


def test_latest_filed_annual_fact_wins():
    f = frame([fact("Revenues", 100, "2024-01-01", "2024-12-31", filed="2025-02-01", accn="orig"),
               fact("Revenues", 105, "2024-01-01", "2024-12-31", filed="2026-02-01", accn="restated")])
    v = derive.pick_duration(f, "revenue", pd.Timestamp("2024-12-31"))
    assert v.value == 105 and v.accn == "restated"


def test_quarter_facts_never_used_as_annual():
    f = frame([fact("Revenues", 25, "2024-10-01", "2024-12-31")])
    assert derive.pick_duration(f, "revenue", pd.Timestamp("2024-12-31")).value is None


def test_fallback_tag_used_when_first_missing():
    f = frame([fact("RevenueFromContractWithCustomerExcludingAssessedTax", 90, "2024-01-01", "2024-12-31")])
    v = derive.pick_duration(f, "revenue", pd.Timestamp("2024-12-31"))
    assert v.value == 90 and v.tag.startswith("RevenueFromContract")


def test_pretax_sum_of_parts():
    f = frame([fact("IncomeLossFromContinuingOperationsBeforeIncomeTaxesDomestic", 60, "2024-01-01", "2024-12-31"),
               fact("IncomeLossFromContinuingOperationsBeforeIncomeTaxesForeign", 40, "2024-01-01", "2024-12-31")])
    assert derive.pick_duration(f, "pretax_income", pd.Timestamp("2024-12-31")).value == 100


def test_debt_does_not_double_count_debt_current():
    d = "2024-12-31"
    f = frame([fact("LongTermDebtNoncurrent", 800, None, d), fact("DebtCurrent", 150, None, d),
               fact("ShortTermBorrowings", 50, None, d)])  # already inside DebtCurrent
    assert derive.debt_total(f, pd.Timestamp(d)).value == 950


def test_no_debt_tags_is_zero_and_noted():
    v = derive.debt_total(frame([fact("Assets", 1, None, "2024-12-31")]), pd.Timestamp("2024-12-31"))
    assert v.value == 0 and "zero debt" in v.note


def test_split_factor_only_counts_splits_after_filing():
    splits = pd.Series([4.0, 10.0], index=pd.to_datetime(["2021-07-20", "2024-06-10"]))
    assert derive.split_factor_after(splits, pd.Timestamp("2023-03-01")) == 10.0
    assert derive.split_factor_after(splits, pd.Timestamp("2020-03-01")) == 40.0
    assert derive.split_factor_after(splits, pd.Timestamp("2025-03-01")) == 1.0


def period(values, prior=None):
    p = Period("FY0", None, pd.Timestamp("2024-12-31"), pd.Timestamp("2023-12-31"))
    p.values = {k: Value(v) for k, v in values.items()}
    p.prior = {k: Value(v) for k, v in (prior or {}).items()}
    return p


def test_tax_rate_rules():
    assert metrics.tax_rate(period({"pretax_income": -10, "income_tax": 1}))[0] == 0.0
    assert metrics.tax_rate(period({"pretax_income": 100, "income_tax": 21}))[0] == pytest.approx(0.21)
    assert metrics.tax_rate(period({"pretax_income": 100, "income_tax": 80}))[0] is None


def test_negative_equity_blanks_roe_and_de():
    p = period({"net_income": 10, "equity": -5, "debt": 50}, {"equity": -7})
    m = metrics.period_metrics(p, None)
    assert m["ROE"].value is None and m["Debt/Equity"].value is None


def test_zero_interest_without_debt_is_top_score_but_missing_with_debt_is_blank():
    m = metrics.period_metrics(period({"operating_income": 10, "debt": 0}), None)
    assert m["Interest coverage"].value == float("inf")
    m = metrics.period_metrics(period({"operating_income": 10, "debt": 5}), None)
    assert m["Interest coverage"].value is None


def test_balance_sheet_check():
    p = period({"total_assets": 1000e6, "total_liabilities": 600e6, "equity_incl_nci": 400e6})
    assert checks.balance_sheet(p).status == "PASS"
    p = period({"total_assets": 1000e6, "total_liabilities": 600e6, "equity_incl_nci": 300e6})
    assert checks.balance_sheet(p).status == "FAIL"
