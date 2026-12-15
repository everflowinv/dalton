"""Shared ticker market detection helper for Dalton skill scripts.

Skill scripts import it with::

    sys.path.append(str(Path(__file__).resolve().parents[2] / "dalton-conventions" / "scripts"))
    from ticker_market import detect_market
"""

from __future__ import annotations

import re


def detect_market(ticker: str) -> str:
    """Return market code (``US``, ``HK``, ``CN``, ``JP``, ``SG``, ``KR``, ``TW``, ``UK``) from ticker."""
    t = str(ticker or "").strip().upper()
    if t.endswith(".HK"):
        return "HK"
    if t.endswith((".SS", ".SZ", ".SH", ".BJ")) or re.fullmatch(r"(SH|SZ|BJ)\d{6}", t):
        return "CN"
    if t.endswith(".T"):
        return "JP"
    if t.endswith(".SI"):
        return "SG"
    if t.endswith((".KS", ".KQ")):
        return "KR"
    if t.endswith((".TW", ".TWO")):
        return "TW"
    if t.endswith(".L"):
        return "UK"
    if re.fullmatch(r"\d{1,6}", t):
        return "HK" if len(t) <= 5 else "CN"
    return "US"
