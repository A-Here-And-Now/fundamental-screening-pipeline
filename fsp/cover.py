"""Share classes from a filing's cover page (inline XBRL).

The SEC's company-facts data drops facts that carry a share-class dimension,
so a company reporting shares per class has no single share count there. The
cover page of each 10-K and 10-Q tags, per class, the shares outstanding
(dei:EntityCommonStockSharesOutstanding) and the trading symbol of each listed
class (dei:TradingSymbol). This module reads both, so the share-class rule can
be applied exactly: every listed class is priced at its own price; a class
with shares but no ticker makes market cap uncomputable.
"""
from __future__ import annotations

import html as htmllib
import re
from dataclasses import dataclass

import pandas as pd

from . import config, sec

CLASS_AXIS = "StatementClassOfStockAxis"


@dataclass
class ShareClass:
    member: str
    shares: float
    symbol: str | None


def primary_document(cik: int, accn: str) -> tuple[str, pd.Timestamp | None]:
    """Raw HTML of a filing's main document (cached), and its filing date."""
    subs = sec.submissions(cik)
    recent = subs["filings"]["recent"]
    idx = {a: i for i, a in enumerate(recent["accessionNumber"])}
    if accn in idx:
        i = idx[accn]
        doc, filed = recent["primaryDocument"][i], recent["filingDate"][i]
    else:
        doc, filed = None, None
        for extra in subs["filings"].get("files", []):
            older = sec._cached_json(f"https://data.sec.gov/submissions/{extra['name']}",
                                     config.RAW_DIR / "submissions" / extra["name"], 30)
            if accn in older["accessionNumber"]:
                i = older["accessionNumber"].index(accn)
                doc, filed = older["primaryDocument"][i], older["filingDate"][i]
                break
        if doc is None:
            raise KeyError(f"{accn} not in submissions for CIK {cik}")
    path = config.RAW_DIR / "docs" / f"{accn}.htm"
    if not path.exists():
        url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accn.replace('-', '')}/{doc}"
        r = sec._get(url)
        r.raise_for_status()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(r.content)
    return path.read_text(errors="ignore"), pd.Timestamp(filed) if filed else None


def latest_periodic_accn(cik: int) -> str | None:
    recent = sec.submissions(cik)["filings"]["recent"]
    for form, accn in zip(recent["form"], recent["accessionNumber"]):
        if form in ("10-K", "10-Q", "10-K/A", "10-Q/A"):
            return accn
    return None


def _attr(tag: str, name: str) -> str | None:
    m = re.search(rf'\b{name}="([^"]*)"', tag)
    return m.group(1) if m else None


def parse_cover(doc: str) -> list[ShareClass]:
    contexts: dict[str, str | None] = {}
    for cid, body in re.findall(r'<xbrli:context id="([^"]+)">(.*?)</xbrli:context>', doc, re.S):
        dims = re.findall(r'dimension="([^"]+)">([^<]+)<', body)
        cls = [m for d, m in dims if d.endswith(CLASS_AXIS)]
        other = [d for d, _ in dims if not d.endswith(CLASS_AXIS)]
        if other:
            continue  # e.g. a legal-entity axis: not the registrant's own class count
        contexts[cid] = cls[0].strip() if cls else None

    shares: dict[str | None, float] = {}
    for m in re.finditer(r'(<ix:nonFraction[^>]*name="dei:EntityCommonStockSharesOutstanding"[^>]*>)(.*?)</ix:nonFraction>',
                         doc, re.S):
        tag, raw = m.group(1), re.sub(r"<[^>]+>", "", m.group(2))
        cid = _attr(tag, "contextRef")
        if cid not in contexts:
            continue
        digits = re.sub(r"[^\d.]", "", htmllib.unescape(raw))
        if not digits:
            continue
        if "comma-decimal" in (_attr(tag, "format") or ""):
            digits = digits.replace(".", "")
        val = float(digits) * 10 ** int(_attr(tag, "scale") or 0)
        shares[contexts[cid]] = shares.get(contexts[cid], 0.0) + val

    symbols: dict[str | None, str] = {}
    for m in re.finditer(r'(<ix:nonNumeric[^>]*name="dei:TradingSymbol"[^>]*>)(.*?)</ix:nonNumeric>', doc, re.S):
        cid = _attr(m.group(1), "contextRef")
        sym = htmllib.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip().upper()
        if cid in contexts and sym and sym.lower() not in ("none", "n/a"):
            symbols.setdefault(contexts[cid], sym)

    return resolve(shares, symbols)


MATERIAL_SHARE = 0.01  # classes under 1% of total shares are ignored (and flagged)


def resolve(shares: dict, symbols: dict) -> list[ShareClass]:
    live = {k: v for k, v in shares.items() if v > 0}
    if None in live and len(live) > 1:
        live.pop(None)  # an undimensioned total alongside per-class counts
    total = sum(live.values())
    out = []
    material = {k: v for k, v in live.items() if v >= MATERIAL_SHARE * total}
    for member, n in live.items():
        sym = symbols.get(member)
        if sym is None and member in material and len(material) == 1:
            # One material class: a ticker tagged without a class, or the only
            # ticker on the cover, belongs to it.
            if None in symbols:
                sym = symbols[None]
            elif len(symbols) == 1:
                sym = next(iter(symbols.values()))
        c = ShareClass(member or "(single class)", n, sym)
        c.immaterial = member not in material
        out.append(c)
    return out


def market_classes(classes: list[ShareClass]) -> tuple[list[ShareClass], list[ShareClass], list[ShareClass]]:
    """(listed material classes, unlisted material classes, ignored immaterial classes)."""
    material = [c for c in classes if not getattr(c, "immaterial", False)]
    ignored = [c for c in classes if getattr(c, "immaterial", False)]
    return [c for c in material if c.symbol], [c for c in material if not c.symbol], ignored


def to_listed_ticker(sym: str, known: list[str]) -> str:
    """Map a cover-page symbol (e.g. BFB, MKC.V) to the exchange ticker the
    SEC lists for the company (BF-B, MKC-V), in Yahoo's dash style."""
    key = re.sub(r"[^A-Z0-9]", "", sym.upper())
    for k in known:
        if re.sub(r"[^A-Z0-9]", "", k.upper()) == key:
            return yahoo_symbol(k)
    return yahoo_symbol(sym)


def yahoo_symbol(sym: str) -> str:
    return re.sub(r"[.\s/]", "-", sym)
