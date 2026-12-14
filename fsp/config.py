"""Paths and settings shared by every layer.

The SEC asks automated clients to identify themselves with a name and email
in the User-Agent header. That contact is personal, so it never lives in the
code: it is read from the SEC_USER_AGENT environment variable, or from an
env file (default ~/.fsp.env, override with FSP_ENV_FILE) holding a line like
    SEC_USER_AGENT="Your Name you@example.com"
"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
DATA_DIR = Path(os.environ.get("FSP_DATA_DIR", ROOT / "data"))
RAW_DIR = DATA_DIR / "raw"
OUT_DIR = DATA_DIR / "out"

# Generic client name for sites that do not ask for a contact (Wikipedia, Yahoo).
GENERIC_UA = "fundamental-screening-pipeline research script"

# SEC fair-access limit is 10 requests/second; stay safely under it.
SEC_MAX_REQUESTS_PER_SECOND = 8


def _env_file_candidates() -> list[Path]:
    if os.environ.get("FSP_ENV_FILE"):
        return [Path(os.environ["FSP_ENV_FILE"])]
    cands = [Path.home() / ".fsp.env", ROOT / ".fsp.env"]
    uploads = Path("/mnt/user-data/uploads")
    if uploads.exists():
        cands += sorted(uploads.rglob("*fsp.env"))
    return cands


def _read_env_file() -> dict[str, str]:
    values: dict[str, str] = {}
    path = next((p for p in _env_file_candidates() if p.exists()), None)
    if path is None:
        return values
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


def sec_user_agent() -> str:
    ua = os.environ.get("SEC_USER_AGENT") or _read_env_file().get("SEC_USER_AGENT")
    if not ua:
        raise RuntimeError(
            "SEC_USER_AGENT is not set. Set it in your environment or in ~/.fsp.env "
            'as SEC_USER_AGENT="Your Name you@example.com" (the SEC requires a contact).'
        )
    return ua


for _d in (RAW_DIR, OUT_DIR):
    _d.mkdir(parents=True, exist_ok=True)
