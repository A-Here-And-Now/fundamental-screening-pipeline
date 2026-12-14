"""Layer 5: the scored workbook.

Python writes only inputs (blue). Every metric, score, group score and color
is a live spreadsheet formula, using functions Excel, Google Sheets and
LibreOffice all support. Tabs: Index, one per industry, Excluded, Provenance,
Evidence, Legend.

Usage:  python -m fsp.workbook            (from data/out/full_run.pkl)
"""
from __future__ import annotations

import pickle
import re
from dataclasses import dataclass

import pandas as pd
from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter as L

from . import config, derive, metrics, prices
from .derive import Period, Value

PERIODS = ["TTM", "FY0", "FY-1", "FY-2", "FY-3", "FY-4"]
FY = PERIODS[1:]

# (name, higher is better, percent format)
METRICS = [("ROE", True, True), ("ROIC", True, True), ("Gross margin", True, True),
           ("P/E", False, False), ("EV/EBITDA", False, False), ("Debt/Equity", False, False),
           ("Current ratio", True, False), ("Interest coverage", True, False),
           ("FCF conversion", True, False)]
LATEST = [("Gross margin stability", False, True), ("3-year revenue growth", True, True),
          ("PEG", False, False), ("ROIC persistence", True, True)]
GROUPS = [("Quality", ["ROE", "ROIC", "Gross margin", "Gross margin stability", "3-year revenue growth"]),
          ("Value", ["P/E", "PEG", "EV/EBITDA"]),
          ("Health", ["Debt/Equity", "Current ratio", "Interest coverage"]),
          ("Earnings quality", ["FCF conversion"])]
PRICE_METRICS = {"P/E", "EV/EBITDA"}

INPUTS = ["revenue", "cost_of_revenue", "operating_income", "pretax_income", "income_tax", "net_income",
          "interest_expense", "d_and_a", "operating_cash_flow", "capex", "receivables", "rd_expense",
          "equity", "equity_prior", "equity_incl_nci", "equity_incl_nci_prior", "debt", "debt_prior",
          "cash", "cash_prior", "current_assets", "current_liabilities", "market_cap"]
INPUT_LABEL = {"operating_income": "operating income (used)", "market_cap": "market cap"}
HELPERS = ["avg equity", "invested capital", "ROIC tax rate"]
EVIDENCE = ["capex / revenue", "R&D / revenue", "days sales outstanding"]

BANDS = [(5 / 6, "63BE7B", "Green"), (4 / 6, "B5D77B", "Yellow-green"), (3 / 6, "FFE07A", "Yellow-orange"),
         (2 / 6, "F9B672", "Orange"), (1 / 6, "F28E6B", "Orange-red"), (0, "E8686B", "Red")]
ARIAL = "Arial"
BLUE = "0000FF"
ID_COLS = ["Ticker", "Company", "Size", "Market cap ($M)", "GICS sub-industry",
           "FY0 end", "FY0 months behind", "TTM end", "TTM months behind"]
MIN_SCORED = 3  # a column needs this many valid values before anyone is scored


# ---------------------------------------------------------------- company data

@dataclass
class Company:
    ticker: str
    company: str
    size: str
    sub_industry: str
    tab: str
    sector: str
    fy0_end: object
    ttm_end: object
    ttm_complete: bool
    flags: str
    vals: dict          # (period, input) -> value in $M (EPS in $/share)
    prov: dict          # (period, input) -> provenance row
    eps0: float | None
    eps3: float | None


def _companies(out: dict, uni: pd.DataFrame) -> list[Company]:
    inputs = pd.DataFrame(out["inputs"])
    prices_df = pd.DataFrame(out["prices"])
    yf = dict(zip(uni["ticker"], uni["yf_ticker"]))
    res = []
    for s in out["summary"]:
        if s.get("status") != "OK":
            continue
        t = s["ticker"]
        rows = inputs[inputs["ticker"] == t]
        vals, prov = {}, {}
        for _, r in rows.iterrows():
            name = r["input"] + ("_prior" if r["balance at"] == "prior" else "")
            if pd.notna(r["value ($M)"]):
                vals[(r["period"], name)] = float(r["value ($M)"])
            prov[(r["period"], name)] = r
        for p in PERIODS:
            oi, note = _operating_income_used(vals, p)
            if oi is not None:
                vals[(p, "operating_income")] = oi
                if note:
                    prov[(p, "operating_income")] = {"note": note, "tag": "derived", "period": p,
                                                     "input": "operating_income"}
        for _, r in prices_df[prices_df["ticker"] == t].iterrows():
            if pd.notna(r["market_cap"]):
                vals[(r["period"], "market_cap")] = float(r["market_cap"]) / 1e6
                prov[(r["period"], "market_cap")] = {"note": r.get("shares_note") or "", "tag": "price x shares",
                                                     "period": r["period"], "input": "market_cap"}
        splits = None
        try:
            _, splits = prices.history(yf.get(t, t))
        except Exception:
            pass
        eps = {}
        for per in ("FY0", "FY-3"):
            r = rows[(rows["period"] == per) & (rows["input"] == "eps_diluted") & (rows["balance at"] == "period end")]
            if not r.empty and pd.notna(r["value ($M)"].iloc[0]):
                filed = pd.Timestamp(r["filed"].iloc[0]) if pd.notna(r["filed"].iloc[0]) else None
                eps[per] = float(r["value ($M)"].iloc[0]) / derive.split_factor_after(splits, filed)
        flags = str(s.get("flags") or "")
        res.append(Company(t, s.get("company"), s.get("size"), s.get("sub_industry"), s.get("tab"),
                           s.get("sector"), s.get("FY0 end"), s.get("TTM end"),
                           "TTM blank" not in flags, flags, vals, prov, eps.get("FY0"), eps.get("FY-3")))
    return res


def _operating_income_used(vals, p):
    g = lambda k: vals.get((p, k))  # noqa: E731
    if g("operating_income") is not None:
        return g("operating_income"), ""
    if g("revenue") is not None and g("costs_and_expenses") is not None:
        return g("revenue") - g("costs_and_expenses"), "revenue - total costs and expenses"
    if g("pretax_income") is not None and g("interest_expense") is not None:
        return g("pretax_income") + g("interest_expense"), "pre-tax income + interest expense"
    return None, ""


# ---------------------------------------------------------------- reference values

def reference(c: Company) -> dict:
    """The same metrics computed in Python, to cross-check the formulas."""
    out = {}
    for p in PERIODS:
        if p == "TTM" and not c.ttm_complete:
            continue
        per = Period(p, None, pd.Timestamp("2000-01-01"), None)
        for k in INPUTS:
            v = c.vals.get((p, k))
            if k.endswith("_prior"):
                per.prior[k[:-6]] = Value(v)
            elif k != "market_cap":
                per.values[k] = Value(v)
        m = metrics.period_metrics(per, c.vals.get((p, "market_cap")))
        for name, _, _ in METRICS:
            out[(name, p)] = m[name].value
    gms = [out.get(("Gross margin", p)) for p in FY]
    gms = [g for g in gms if g is not None]
    out[("Gross margin stability", "")] = float(pd.Series(gms).std()) if len(gms) >= 3 else None
    r0, r3 = c.vals.get(("FY0", "revenue")), c.vals.get(("FY-3", "revenue"))
    out[("3-year revenue growth", "")] = metrics.cagr(r3, r0, 3)
    pe = out.get(("P/E", "TTM")) if c.ttm_complete else out.get(("P/E", "FY0"))
    g = metrics.cagr(c.eps3, c.eps0, 3)
    out[("PEG", "")] = pe / (g * 100) if (pe and g and g > 0) else None
    return out


# ---------------------------------------------------------------- layout

@dataclass
class Layout:
    n: int  # data rows

    def __post_init__(self):
        c = len(ID_COLS) + 1
        self.metric = {}
        for name, _, _ in METRICS:
            for p in PERIODS:
                self.metric[(name, p)] = c
                c += 1
        for name, _, _ in LATEST:
            self.metric[(name, "")] = c
            c += 1
        self.metric_first, self.metric_last = len(ID_COLS) + 1, c - 1
        self.group = {}
        for g, _ in GROUPS:
            self.group[g] = c
            c += 2
        self.moat, self.flags = c, c + 1
        c += 2
        self.ttm_flag = c
        c += 1
        self.inp = {}
        self.inp_groups = []
        for p in PERIODS:
            start = c
            for k in INPUTS:
                self.inp[(p, k)] = c
                c += 1
            self.inp_groups.append((start, c - 1))
        self.eps0, self.eps3 = c, c + 1
        c += 2
        self.helper = {}
        for p in PERIODS:
            for h in HELPERS:
                self.helper[(p, h)] = c
                c += 1
        self.evidence = {}
        for e in EVIDENCE:
            self.evidence[e] = c
            c += 1
        self.score_offset = c - self.metric_first
        self.last = c + (self.metric_last - self.metric_first)

    def col_range(self, col):
        return f"{L(col)}$2:{L(col)}${self.n + 1}"


ABBREV = [(" (combined)", " (comb.)"), ("Semiconductor Equipment", "Semi Equip"), ("Equipment", "Equip"),
          ("Instruments", "Instr"), ("Components", "Comp"), ("Services", "Svcs"), ("Management", "Mgmt"),
          ("Development", "Dev"), ("Distribution", "Dist"), ("Distributors", "Distrib."), ("Technology", "Tech"),
          ("Discretionary", "Discr."), ("Consumer", "Cons"), ("Telecommunication", "Telecom"),
          ("Luxury Goods", "Luxury"), ("Companies", "Cos."), ("Peripherals", "Periph."), ("Hardware", "Hdwr"),
          ("Commercial", "Comm."), (" (comb.)", "")]


def _sheet_name(tab: str, used: set) -> str:
    """Spreadsheet tab names hold at most 31 characters: abbreviate common
    words, then cut at a word boundary. The Index tab shows every full name."""
    name = re.sub(r"[\[\]:*?/\\]", "", tab)
    for a, b in ABBREV:
        if len(name) <= 31:
            break
        name = name.replace(a, b)
    if len(name) > 31:
        name = name[:31].rsplit(" ", 1)[0].rstrip(" &,")
    base, i = name, 2
    while name in used:
        name = f"{base[:28]} {i}"
        i += 1
    used.add(name)
    return name


# ---------------------------------------------------------------- formulas

def _metric_formulas(lay: Layout, r: int, p: str) -> dict[str, str]:
    i = lambda k: f"{L(lay.inp[(p, k)])}{r}"  # noqa: E731
    h = lambda k: f"{L(lay.helper[(p, k)])}{r}"  # noqa: E731
    num = lambda *ks: ",".join(f"ISNUMBER({i(k)})" for k in ks)  # noqa: E731
    f = {}
    f["avg equity"] = f'=IF(AND({num("equity", "equity_prior")}),({i("equity")}+{i("equity_prior")})/2,"")'
    f["invested capital"] = (f'=IF(AND({num("debt", "debt_prior", "equity_incl_nci", "equity_incl_nci_prior", "cash", "cash_prior")}),'
                             f'({i("debt")}+{i("debt_prior")})/2+({i("equity_incl_nci")}+{i("equity_incl_nci_prior")})/2'
                             f'-({i("cash")}+{i("cash_prior")})/2,"")')
    f["ROIC tax rate"] = (f'=IF(AND({num("pretax_income", "income_tax")}),IF({i("pretax_income")}<=0,0,'
                          f'IF(AND({i("income_tax")}/{i("pretax_income")}>=0,{i("income_tax")}/{i("pretax_income")}<={metrics.TAX_RATE_MAX}),'
                          f'{i("income_tax")}/{i("pretax_income")},"")),"")')
    f["ROE"] = f'=IF(AND(ISNUMBER({i("net_income")}),ISNUMBER({h("avg equity")})),IF({h("avg equity")}>0,{i("net_income")}/{h("avg equity")},""),"")'
    f["ROIC"] = (f'=IF(AND(ISNUMBER({i("operating_income")}),ISNUMBER({h("invested capital")}),ISNUMBER({h("ROIC tax rate")})),'
                 f'IF({h("invested capital")}>0,{i("operating_income")}*(1-{h("ROIC tax rate")})/{h("invested capital")},""),"")')
    f["Gross margin"] = f'=IF(AND({num("revenue", "cost_of_revenue")}),IF({i("revenue")}>0,({i("revenue")}-{i("cost_of_revenue")})/{i("revenue")},""),"")'
    f["P/E"] = f'=IF(AND({num("market_cap", "net_income")}),IF(AND({i("market_cap")}>0,{i("net_income")}>0),{i("market_cap")}/{i("net_income")},""),"")'
    f["EV/EBITDA"] = (f'=IF(AND({num("market_cap", "debt", "cash", "operating_income", "d_and_a")}),'
                      f'IF(AND({i("market_cap")}>0,{i("operating_income")}+{i("d_and_a")}>0),'
                      f'({i("market_cap")}+{i("debt")}-{i("cash")})/({i("operating_income")}+{i("d_and_a")}),""),"")')
    f["Debt/Equity"] = f'=IF(AND({num("debt", "equity")}),IF({i("equity")}>0,{i("debt")}/{i("equity")},""),"")'
    f["Current ratio"] = f'=IF(AND({num("current_assets", "current_liabilities")}),IF({i("current_liabilities")}>0,{i("current_assets")}/{i("current_liabilities")},""),"")'
    f["Interest coverage"] = (f'=IF(NOT(ISNUMBER({i("operating_income")})),"",IF(AND(NOT(ISNUMBER({i("interest_expense")})),N({i("debt")})>0),"",'
                              f'IF(N({i("interest_expense")})=0,"no debt",{i("operating_income")}/ABS({i("interest_expense")}))))')
    f["FCF conversion"] = (f'=IF(NOT(ISNUMBER({i("capex")})),"",IF(AND({num("operating_cash_flow", "net_income")}),'
                           f'IF({i("net_income")}>0,({i("operating_cash_flow")}-{i("capex")})/{i("net_income")},""),""))')
    return f


def _latest_formulas(lay: Layout, r: int) -> dict[str, str]:
    m = lambda name, p: f"{L(lay.metric[(name, p)])}{r}"  # noqa: E731
    gm = f'{m("Gross margin", "FY0")}:{m("Gross margin", "FY-4")}'
    rev0, rev3 = f'{L(lay.inp[("FY0", "revenue")])}{r}', f'{L(lay.inp[("FY-3", "revenue")])}{r}'
    e0, e3 = f"{L(lay.eps0)}{r}", f"{L(lay.eps3)}{r}"
    pe = f'IF({L(lay.ttm_flag)}{r},{m("P/E", "TTM")},{m("P/E", "FY0")})'
    g = f"(({e0}/{e3})^(1/3)-1)"
    beats = "+".join(
        f'IF(ISNUMBER({m("ROIC", p)}),IF({m("ROIC", p)}>MEDIAN({lay.col_range(lay.metric[("ROIC", p)])}),1,0),0)'
        for p in FY)
    roics = f'{m("ROIC", "FY0")}:{m("ROIC", "FY-4")}'
    return {
        "Gross margin stability": f'=IF(COUNT({gm})>=3,STDEV({gm}),"")',
        "3-year revenue growth": f'=IF(AND(ISNUMBER({rev0}),ISNUMBER({rev3})),IF(AND({rev0}>0,{rev3}>0),({rev0}/{rev3})^(1/3)-1,""),"")',
        "PEG": (f'=IF(AND(ISNUMBER({pe}),ISNUMBER({e0}),ISNUMBER({e3})),'
                f'IF(AND({e0}>0,{e3}>0),IF({g}>0,{pe}/({g}*100),""),""),"")'),
        "ROIC persistence": f'=IF(COUNT({roics})>=3,({beats})/COUNT({roics}),"")',
    }


def _score_formula(lay: Layout, col: int, r: int, higher: bool) -> str:
    cell, rng = f"{L(col)}{r}", lay.col_range(col)
    rank = f"PERCENTRANK({rng},{cell},4)"
    rank = rank if higher else f"1-{rank}"
    nodebt = f'IF({cell}="no debt",1,"")' if higher else '""'
    return f'=IF(ISNUMBER({cell}),IF(COUNT({rng})>={MIN_SCORED},{rank},""),{nodebt})'


def _group_formulas(lay: Layout, r: int, members: list[str]) -> tuple[str, str]:
    refs = []
    for name in members:
        if (name, "") in lay.metric:
            refs.append(f"{L(lay.metric[(name, '')] + lay.score_offset)}{r}")
        else:
            t = f"{L(lay.metric[(name, 'TTM')] + lay.score_offset)}{r}"
            f0 = f"{L(lay.metric[(name, 'FY0')] + lay.score_offset)}{r}"
            refs.append(f"IF({L(lay.ttm_flag)}{r},{t},{f0})")
    n = len(members)
    need = -(-n // 2)  # at least half
    # COUNT/AVERAGE over IF() results need N() to skip "" without an array formula.
    nums = [f'IF(ISNUMBER({x}),1,0)' for x in refs]
    vals = [f'IF(ISNUMBER({x}),{x},0)' for x in refs]
    count = "(" + "+".join(nums) + ")"
    score = f'=IF({count}>={need},({"+".join(vals)})/{count},"")'
    basis = f'IF({L(lay.ttm_flag)}{r},"TTM","FY0")'
    valid = f'={count}&"/{n} ("&{basis}&")"'
    return score, valid


# ---------------------------------------------------------------- writer

def write(out: dict, uni: pd.DataFrame, path) -> dict:
    comps = _companies(out, uni)
    by_tab: dict[str, list[Company]] = {}
    for c in comps:
        by_tab.setdefault(c.tab, []).append(c)
    sector_of = {t: cs[0].sector for t, cs in by_tab.items()}
    tabs = sorted(by_tab, key=lambda t: (sector_of[t], t))

    wb = Workbook()
    index_ws = wb.active
    index_ws.title = "Index"
    used = {"Index", "Excluded", "Provenance", "Evidence", "Legend"}
    names = {t: _sheet_name(t, used) for t in tabs}
    refs = {}
    for t in tabs:
        cs = sorted(by_tab[t], key=lambda c: c.ticker)
        lay = Layout(len(cs))
        ws = wb.create_sheet(names[t])
        _write_tab(ws, lay, cs)
        refs[t] = (names[t], lay, cs)
    _write_index(index_ws, tabs, refs, sector_of)
    _write_excluded(wb.create_sheet("Excluded"), out)
    _write_provenance(wb.create_sheet("Provenance"), out)
    _write_evidence(wb.create_sheet("Evidence"))
    _write_legend(wb.create_sheet("Legend"))
    wb.save(path)
    return refs


def _font(ws, cell, **kw):
    ws[cell].font = Font(name=ARIAL, size=10, **kw)


def _write_tab(ws, lay: Layout, cs: list[Company]):
    hdr = {i + 1: h for i, h in enumerate(ID_COLS)}
    for (name, p), col in lay.metric.items():
        hdr[col] = f"{name} {p}".strip() if p else f"{name} (latest)"
        if name in PRICE_METRICS and p.startswith("FY"):
            hdr[col] += " (price at FY end)"
        hdr[col + lay.score_offset] = f"score: {hdr[col]}"
    for g, col in lay.group.items():
        hdr[col], hdr[col + 1] = f"{g} score", f"{g} valid metrics"
    hdr[lay.moat], hdr[lay.flags], hdr[lay.ttm_flag] = "Moat rating", "Flags", "TTM complete"
    for (p, k), col in lay.inp.items():
        unit = "" if k == "market_cap" else ""
        hdr[col] = f"{p} {INPUT_LABEL.get(k, k.replace('_', ' '))} ($M){unit}"
    hdr[lay.eps0], hdr[lay.eps3] = "FY0 diluted EPS (today's shares)", "FY-3 diluted EPS (today's shares)"
    for (p, h), col in lay.helper.items():
        hdr[col] = f"{p} {h}"
    for e, col in lay.evidence.items():
        hdr[col] = f"TTM {e}"
    for col, text in hdr.items():
        c = ws.cell(1, col, text)
        c.font = Font(name=ARIAL, size=10, bold=True)
        c.alignment = Alignment(wrap_text=True, vertical="top")

    pct = {n for n, _, is_pct in METRICS + LATEST if is_pct}
    higher = {n: h for n, h, _ in METRICS + LATEST}
    for idx, c in enumerate(cs):
        r = idx + 2
        mc = f"{L(lay.inp[('TTM', 'market_cap')])}{r}"
        row = [c.ticker, c.company, c.size, f'=IF(ISNUMBER({mc}),{mc},"")', c.sub_industry,
               _date(c.fy0_end), f'=IF(ISNUMBER(F{r}),ROUND((TODAY()-F{r})/30.44,1),"")',
               _date(c.ttm_end), f'=IF(ISNUMBER(H{r}),ROUND((TODAY()-H{r})/30.44,1),"")']
        for j, v in enumerate(row, 1):
            ws.cell(r, j, v).font = Font(name=ARIAL, size=10)
        ws.cell(r, 6).number_format = ws.cell(r, 8).number_format = "yyyy-mm-dd"
        ws.cell(r, 4).number_format = "#,##0"
        # inputs
        for (p, k), col in lay.inp.items():
            if p == "TTM" and not c.ttm_complete and k != "market_cap":
                v = None  # an incomplete TTM period stays blank; market cap is current regardless
            else:
                v = c.vals.get((p, k))
            cell = ws.cell(r, col, v)
            cell.font = Font(name=ARIAL, size=10, color=BLUE)
            cell.number_format = "#,##0.00"
            pr = c.prov.get((p, k))
            note = (pr.get("note") if isinstance(pr, dict) else pr["note"]) if pr is not None else None
            if isinstance(note, str) and note and v is not None:
                cell.comment = Comment(note, "pipeline")
        for col, v in ((lay.eps0, c.eps0), (lay.eps3, c.eps3)):
            cell = ws.cell(r, col, v)
            cell.font, cell.number_format = Font(name=ARIAL, size=10, color=BLUE), "0.00"
        flag = ws.cell(r, lay.ttm_flag, bool(c.ttm_complete))
        flag.font = Font(name=ARIAL, size=10, color=BLUE)
        # helpers and metrics
        for p in PERIODS:
            f = _metric_formulas(lay, r, p)
            for h in HELPERS:
                ws.cell(r, lay.helper[(p, h)], f[h])
            for name, _, _ in METRICS:
                cell = ws.cell(r, lay.metric[(name, p)], f[name])
                cell.number_format = "0.00%" if name in pct else "0.00"
        for name, fml in _latest_formulas(lay, r).items():
            cell = ws.cell(r, lay.metric[(name, "")], fml)
            cell.number_format = "0.00%" if name in pct else "0.00"
        for e, col in lay.evidence.items():
            rev = f"{L(lay.inp[('TTM', 'revenue')])}{r}"
            num = {"capex / revenue": f"{L(lay.inp[('TTM', 'capex')])}{r}",
                   "R&D / revenue": f"{L(lay.inp[('TTM', 'rd_expense')])}{r}",
                   "days sales outstanding": f"{L(lay.inp[('TTM', 'receivables')])}{r}"}[e]
            mult = "*365" if e == "days sales outstanding" else ""
            ws.cell(r, col, f'=IF(AND(ISNUMBER({num}),ISNUMBER({rev})),IF({rev}>0,{num}/{rev}{mult},""),"")')
        # scores
        for (name, p), col in lay.metric.items():
            sc = ws.cell(r, col + lay.score_offset, _score_formula(lay, col, r, higher[name]))
            sc.number_format = "0.00"
        for g, members in GROUPS:
            score, valid = _group_formulas(lay, r, members)
            ws.cell(r, lay.group[g], score).number_format = "0%"
            ws.cell(r, lay.group[g] + 1, valid)
        ws.cell(r, lay.flags, c.flags or None)
        for col in range(lay.metric_first, lay.last + 1):
            cell = ws.cell(r, col)
            if cell.font is None or cell.font.name != ARIAL or cell.font.color is None:
                cell.font = Font(name=ARIAL, size=10)

    # layout: widths, freeze, hidden helper and score columns, input groups
    ws.freeze_panes = ws.cell(2, len(ID_COLS) + 1)
    ws.row_dimensions[1].height = 54
    widths = {1: 8, 2: 28, 3: 7, 4: 12, 5: 26, 6: 11, 7: 9, 8: 11, 9: 9}
    for col, w in widths.items():
        ws.column_dimensions[L(col)].width = w
    for col in range(lay.metric_first, lay.metric_last + 1):
        ws.column_dimensions[L(col)].width = 10
    for g, col in lay.group.items():
        ws.column_dimensions[L(col)].width = 9
        ws.column_dimensions[L(col + 1)].width = 11
    ws.column_dimensions[L(lay.moat)].width = 10
    ws.column_dimensions[L(lay.flags)].width = 40
    for start, end in lay.inp_groups:
        ws.column_dimensions.group(L(start), L(end), outline_level=1, hidden=True)
    hidden_from = lay.ttm_flag
    for col in [hidden_from, lay.eps0, lay.eps3] + list(lay.helper.values()) + list(lay.evidence.values()) \
            + list(range(lay.metric_first + lay.score_offset, lay.last + 1)):
        ws.column_dimensions[L(col)].hidden = True
    ws.column_dimensions[L(lay.eps0)].hidden = False
    ws.column_dimensions[L(lay.eps3)].hidden = False

    # heatmap: one set of six rules over the metric block, keyed to the score block
    if lay.n:
        top = f"{L(lay.metric_first + lay.score_offset)}2"
        rng = f"{L(lay.metric_first)}2:{L(lay.metric_last)}{lay.n + 1}"
        _band_rules(ws, rng, top)
        for g, col in lay.group.items():
            _band_rules(ws, f"{L(col)}2:{L(col)}{lay.n + 1}", f"{L(col)}2")


def _band_rules(ws, rng: str, top: str):
    upper = None
    for lo, color, _ in BANDS:
        cond = f"AND(ISNUMBER({top}),{top}>={lo:.6f}" + (f",{top}<{upper:.6f})" if upper is not None else ")")
        ws.conditional_formatting.add(rng, FormulaRule(formula=[cond], fill=PatternFill("solid", fgColor=color,
                                                                                        bgColor=color)))
        upper = lo


def _date(d):
    if d is None or (isinstance(d, float) and pd.isna(d)):
        return None
    return pd.Timestamp(d).to_pydatetime()


def _write_index(ws, tabs, refs, sector_of):
    cols = ["Sector", "Tab", "Industry (full name)", "Companies", "Median ROIC (TTM)", "Median ROIC, 5 fiscal years",
            "ROIC spread (interquartile, 5 fiscal years)", "Median gross margin (TTM)",
            "Median gross margin stability", "Median capex / revenue (TTM)", "Median R&D / revenue (TTM)",
            "Median days sales outstanding (TTM)",
            "Rivalry", "New entrants", "Supplier power", "Buyer power", "Substitutes", "Five-forces run date"]
    for j, h in enumerate(cols, 1):
        c = ws.cell(1, j, h)
        c.font, c.alignment = Font(name=ARIAL, size=10, bold=True), Alignment(wrap_text=True, vertical="top")
    for i, t in enumerate(tabs, 2):
        name, lay, cs = refs[t]
        q = f"'{name}'!"
        rng = lambda col: f"{q}{L(col)}2:{L(col)}{lay.n + 1}"  # noqa: E731
        roic5 = f"{q}{L(lay.metric[('ROIC', 'FY0')])}2:{L(lay.metric[('ROIC', 'FY-4')])}{lay.n + 1}"
        med = lambda r: f'=IFERROR(MEDIAN({r}),"")'  # noqa: E731
        row = [sector_of[t], name, t, f"=COUNTA({rng(1)})", med(rng(lay.metric[('ROIC', 'TTM')])), med(roic5),
               f'=IFERROR(QUARTILE({roic5},3)-QUARTILE({roic5},1),"")',
               med(rng(lay.metric[('Gross margin', 'TTM')])), med(rng(lay.metric[('Gross margin stability', '')])),
               med(rng(lay.evidence["capex / revenue"])), med(rng(lay.evidence["R&D / revenue"])),
               med(rng(lay.evidence["days sales outstanding"]))] + ["pending"] * 5 + [None]
        for j, v in enumerate(row, 1):
            c = ws.cell(i, j, v)
            c.font = Font(name=ARIAL, size=10, color="808080" if v == "pending" else None)
            c.number_format = "0.0" if j == 12 else ("0.00%" if 5 <= j <= 11 else "General")
    ws.freeze_panes = "C2"
    for j, w in enumerate([22, 30, 40, 10] + [12] * 8 + [11] * 5 + [12], 1):
        ws.column_dimensions[L(j)].width = w
    ws.row_dimensions[1].height = 54


def _write_excluded(ws, out):
    cols = ["Ticker", "Company", "Size", "Sector", "GICS sub-industry", "Tab it would be on", "Status", "Reason"]
    rows = [s for s in out["summary"] if s.get("status") != "OK"]
    _simple_table(ws, cols, [[s.get("ticker"), s.get("company"), s.get("size"), s.get("sector"),
                              s.get("sub_industry"), s.get("tab"), s.get("status"), s.get("reasons")] for s in rows],
                  [8, 30, 7, 22, 30, 30, 16, 80])


def _write_provenance(ws, out):
    ok = {s["ticker"] for s in out["summary"] if s.get("status") == "OK"}
    cols = ["Ticker", "Period", "Balance at", "Period end", "Input", "Value ($M)", "Tag", "Form", "Filed",
            "Accession", "Filing link", "Note"]
    rows = []
    for r in out["inputs"]:
        if r["ticker"] not in ok:
            continue
        rows.append([r["ticker"], r["period"], r["balance at"], r["period end"], r["input"], r["value ($M)"],
                     r["tag"], r["form"], r["filed"], r["accession"], r["filing"], r["note"] or None])
    _simple_table(ws, cols, rows, [8, 7, 10, 11, 22, 14, 50, 7, 11, 22, 40, 50], number_cols={6: "#,##0.00"})


def _write_evidence(ws):
    cols = ["Subject", "Mode", "Item", "Rating", "Reasoning", "Quote", "Filing accession", "Section",
            "Quote verified", "Run date"]
    _simple_table(ws, cols, [], [24, 10, 16, 12, 50, 60, 22, 10, 10, 11])
    ws.cell(2, 1, "Filled by the five-forces and moat skill; empty until it runs.").font = Font(
        name=ARIAL, size=10, italic=True, color="808080")


def _write_legend(ws):
    lines = [("How to read this workbook", True),
             ("Each metric cell is colored by its percentile among valid values in the same column on the same tab: "
              "green means top of this tab, not good in absolute terms.", False),
             ("Blank cells are invalid or missing values; hover over an input for its source note. Invalid values "
              "are left out of the ranking pool.", False),
             ("A column is scored only once it has at least 3 valid values.", False), ("", False),
             ("Color bands (score)", True)]
    r = 1
    for text, bold in lines:
        ws.cell(r, 1, text).font = Font(name=ARIAL, size=10, bold=bold)
        r += 1
    upper = 1.0
    for lo, color, name in BANDS:
        ws.cell(r, 1, name).fill = PatternFill("solid", fgColor=color)
        ws.cell(r, 1).font = Font(name=ARIAL, size=10)
        ws.cell(r, 2, f"{lo:.0%} to {upper:.0%}").font = Font(name=ARIAL, size=10)
        upper, r = lo, r + 1
    r += 1
    ws.cell(r, 1, "Metrics").font = Font(name=ARIAL, size=10, bold=True)
    r += 1
    rules = [("ROE", "higher", "net income / average equity; blank when average equity <= 0"),
             ("ROIC", "higher", "operating income x (1 - tax rate) / average invested capital; pre-tax loss uses 0% tax; blank when the rate is outside 0-50% or invested capital <= 0"),
             ("Gross margin", "higher", "(revenue - cost of revenue) / revenue"),
             ("P/E", "lower", "market cap / net income; blank when net income <= 0. Fiscal-year columns use the price at that fiscal year-end"),
             ("EV/EBITDA", "lower", "(market cap + debt - cash) / (operating income + D&A); blank when EBITDA <= 0"),
             ("Debt/Equity", "lower", "interest-bearing debt / equity; blank when equity <= 0"),
             ("Current ratio", "higher", "current assets / current liabilities"),
             ("Interest coverage", "higher", "operating income / interest expense; no debt = top score; blank when interest is not reported despite debt"),
             ("FCF conversion", "higher", "(operating cash flow - capex) / net income; blank when net income <= 0 or capex not reported"),
             ("Gross margin stability", "lower", "standard deviation of gross margin over the fiscal years shown (3+ needed)"),
             ("3-year revenue growth", "higher", "compound annual growth, FY-3 to FY0"),
             ("PEG", "lower", "P/E / 3-year diluted EPS growth (%), labeled trailing PEG; blank when growth <= 0"),
             ("ROIC persistence", "higher", "share of fiscal years with ROIC above that year's tab median (3+ years needed)")]
    for name, d, text in rules:
        for j, v in enumerate((name, f"{d} is better", text), 1):
            ws.cell(r, j, v).font = Font(name=ARIAL, size=10)
        r += 1
    r += 1
    ws.cell(r, 1, "Group scores").font = Font(name=ARIAL, size=10, bold=True)
    r += 1
    for g, members in GROUPS:
        ws.cell(r, 1, g).font = Font(name=ARIAL, size=10)
        ws.cell(r, 3, "average of the latest scores of: " + ", ".join(members) +
                "; blank when fewer than half are valid. Uses TTM, or FY0 when TTM is incomplete.").font = Font(name=ARIAL, size=10)
        r += 1
    r += 1
    ws.cell(r, 1, "Inputs").font = Font(name=ARIAL, size=10, bold=True)
    ws.cell(r + 1, 1, "Blue text = values written by the pipeline from SEC filings and prices; black = formulas. "
                      "Input columns are grouped by period and collapsed; expand them with the + above the columns.").font = Font(name=ARIAL, size=10)
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width, ws.column_dimensions["C"].width = 24, 16, 110


def _simple_table(ws, cols, rows, widths, number_cols=None):
    for j, h in enumerate(cols, 1):
        ws.cell(1, j, h).font = Font(name=ARIAL, size=10, bold=True)
    for i, row in enumerate(rows, 2):
        for j, v in enumerate(row, 1):
            if isinstance(v, float) and pd.isna(v):
                v = None
            c = ws.cell(i, j, v)
            c.font = Font(name=ARIAL, size=10)
            if number_cols and j in number_cols:
                c.number_format = number_cols[j]
    for j, w in enumerate(widths, 1):
        ws.column_dimensions[L(j)].width = w
    ws.freeze_panes = "B2"


if __name__ == "__main__":
    data = pickle.loads((config.OUT_DIR / "full_run.pkl").read_bytes())
    path = config.OUT_DIR / "Fundamental screen.xlsx"
    write(data["out"], data["universe"], path)
    print("wrote", path)
