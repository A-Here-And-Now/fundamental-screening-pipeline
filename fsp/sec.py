"""Layer 1 source adapter for SEC EDGAR.

Per-company JSON from data.sec.gov, cached on disk. For a full-universe run the
nightly companyfacts.zip bulk file is faster; `companyfacts_from_zip` reads
from it when present at data/raw/companyfacts.zip.
"""
from __future__ import annotations

import json
import threading
import time
import zipfile
from pathlib import Path

import requests

from . import config

FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
BULK_FACTS_URL = "https://www.sec.gov/Archives/edgar/daily-index/xbrl/companyfacts.zip"

_lock = threading.Lock()
_last = [0.0]


def _get(url: str) -> requests.Response:
    with _lock:  # simple global throttle under the SEC's 10 requests/second
        wait = 1.0 / config.SEC_MAX_REQUESTS_PER_SECOND - (time.monotonic() - _last[0])
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.monotonic()
    for attempt in range(4):
        r = requests.get(url, headers={"User-Agent": config.sec_user_agent()}, timeout=60)
        if r.status_code in (429, 503) or (r.status_code == 403 and "Rate" in r.text[:2000]):
            time.sleep(2 ** attempt)
            continue
        return r
    return r


def _cached_json(url: str, path: Path, max_age_days: float) -> dict | None:
    if path.exists() and (time.time() - path.stat().st_mtime) < max_age_days * 86400:
        return json.loads(path.read_text())
    r = _get(url)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(r.text)
    return r.json()


def companyfacts(cik: int, max_age_days: float = 1.0) -> dict | None:
    zipped = companyfacts_from_zip(cik)
    if zipped is not None:
        return zipped
    return _cached_json(FACTS_URL.format(cik=cik),
                        config.RAW_DIR / "companyfacts" / f"CIK{cik:010d}.json", max_age_days)


def submissions(cik: int, max_age_days: float = 1.0) -> dict | None:
    return _cached_json(SUBMISSIONS_URL.format(cik=cik),
                        config.RAW_DIR / "submissions" / f"CIK{cik:010d}.json", max_age_days)


def companyfacts_from_zip(cik: int) -> dict | None:
    path = config.RAW_DIR / "companyfacts.zip"
    if not path.exists():
        return None
    with zipfile.ZipFile(path) as z:
        name = f"CIK{cik:010d}.json"
        if name not in z.namelist():
            return None
        return json.loads(z.read(name))


def filing_index_url(cik: int, accession: str) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{accession}-index.htm"
