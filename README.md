# Fundamental screening pipeline

Scores S&P Composite 1500 companies against their GICS industry peers on
fundamental metrics built from SEC filings, as a first-pass screen for deeper
research. The full design lives in the v1 spec doc.

## Status

Milestone 1: the data layers (sources, fact store, derivations) and the three
validation checks, run on a 10-company golden set. Scoring and the workbook
writer come next.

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
| `fsp/metrics.py` | Reference metric computation (the workbook will use formulas) |
| `config/concepts.yaml` | Concept map: ordered fallback tags per input |
| `config/exclusions.yaml` | Exclusions, schema-pending sectors, manual drops |
