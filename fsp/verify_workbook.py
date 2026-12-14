"""Cross-check a recalculated workbook against the Python reference values.

Every metric formula result must match the same metric computed in Python
(fsp.metrics), and every score must lie in [0, 1]. Run after recalculating the
workbook (LibreOffice, Excel or Google Sheets export).

Usage:  python -m fsp.verify_workbook <recalculated.xlsx>
"""
from __future__ import annotations

import math
import pickle
import sys

import openpyxl

from . import config, workbook as wbm


def verify(path) -> dict:
    data = pickle.loads((config.OUT_DIR / "full_run.pkl").read_bytes())
    comps = wbm._companies(data["out"], data["universe"])
    by_tab: dict[str, list] = {}
    for c in comps:
        by_tab.setdefault(c.tab, []).append(c)
    used = {"Index", "Excluded", "Provenance", "Evidence", "Legend"}
    sector_of = {t: cs[0].sector for t, cs in by_tab.items()}
    names = {t: wbm._sheet_name(t, used) for t in sorted(by_tab, key=lambda t: (sector_of[t], t))}
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    checked = mismatches = bad_scores = scored = 0
    examples = []
    for t, cs in by_tab.items():
        cs = sorted(cs, key=lambda c: c.ticker)
        lay = wbm.Layout(len(cs))
        rows = list(wb[names[t]].iter_rows(min_row=2, max_row=lay.n + 1, values_only=True))
        for c, row in zip(cs, rows):
            assert row[0] == c.ticker, (t, row[0], c.ticker)
            ref = wbm.reference(c)
            mc = row[3]
            want_mc = c.vals.get(("TTM", "market_cap"))
            if (want_mc is None) != (mc in (None, "")) or (want_mc is not None and abs(mc - want_mc) > 1e-6 * want_mc):
                mismatches += 1
                examples.append((t, c.ticker, "market cap", mc, want_mc))
            for key, col in lay.metric.items():
                got = row[col - 1]
                if key[0] == "ROIC persistence":
                    continue  # needs the whole tab; checked for range below
                want = ref.get(key)
                checked += 1
                if not _same(got, want):
                    mismatches += 1
                    if len(examples) < 15:
                        examples.append((t, c.ticker, key, got, want))
                s = row[col - 1 + lay.score_offset]
                if s not in (None, ""):
                    scored += 1
                    if not (isinstance(s, (int, float)) and 0 <= s <= 1):
                        bad_scores += 1
            p = row[lay.metric[("ROIC persistence", "")] - 1]
            if p not in (None, "") and not (0 <= p <= 1):
                bad_scores += 1
    return {"metric cells checked": checked, "mismatches": mismatches, "scores": scored,
            "scores out of range": bad_scores, "examples": examples}


def _same(got, want) -> bool:
    blank = got in (None, "")
    if want is None:
        return blank
    if want == math.inf:
        return got == "no debt"
    if blank or isinstance(got, str):
        return False
    return abs(got - want) <= 1e-9 + 1e-7 * abs(want)


if __name__ == "__main__":
    r = verify(sys.argv[1])
    for k, v in r.items():
        if k != "examples":
            print(f"{k}: {v:,}")
    for e in r["examples"]:
        print("  ", e)
