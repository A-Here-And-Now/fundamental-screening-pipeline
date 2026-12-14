# Fundamental screening pipeline

Scores S&P Composite 1500 companies against their GICS industry peers on
fundamental metrics built from SEC filings, as a first-pass screen for deeper
research. The full design lives in the v1 spec doc.

## Status

- Milestone 1: data layers (sources, fact store, derivations), validation
  checks, golden set and full-universe drop report.
- Milestone 2: the scored workbook. Python writes only inputs; every metric,
  score, group score and heatmap color is a live spreadsheet formula.

## Setup

```
pip install -r requirements.txt
```

The SEC asks automated clients to identify themselves. Put your contact in
`~/.fsp.env` (never in the code):

```
SEC_USER_AGENT="Your Name you@example.com"
```

## Run

```
python -m fsp.run                    # full universe -> data/out/Fundamental screen.xlsx + drop report
python -m fsp.workbook               # rebuild the workbook from the last run, no refetch
python -m fsp.verify_workbook FILE   # check a recalculated workbook against Python values
python -m fsp.golden                 # golden set -> data/out/golden_set_review.xlsx
python -m fsp.golden AAPL MSFT KO    # any tickers in the universe
python -m pytest tests
```

## Layout

| Path | Layer |
| --- | --- |
| `fsp/universe.py` | Universe snapshot from Wikipedia, GICS hierarchy, tabs, exclusions |
| `fsp/sec.py`, `fsp/prices.py` | Layer 1: source adapters (EDGAR, yfinance), cached under `data/raw` |
| `fsp/facts.py` | Layer 2: normalized fact store with provenance |
| `fsp/derive.py` | Layer 3: fiscal years, TTM, debt assembly, split adjustment |
| `fsp/checks.py` | Validation checks (balance sheet, period length, cash flow) |
| `fsp/metrics.py` | Reference metric computation, used to verify the workbook's formulas |
| `fsp/workbook.py` | Layer 5: the scored workbook (Index, industry tabs, Excluded, Provenance, Evidence, Legend) |
| `fsp/cover.py` | Per-class share counts and tickers from filing cover pages |
| `config/concepts.yaml` | Concept map: ordered fallback tags per input |
| `config/exclusions.yaml` | Exclusions, schema-pending sectors, manual drops |
