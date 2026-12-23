"""Price-window and expectation reads shared by the weekly report skills.

Rows are ``[{"d": "YYYY-MM-DD", "c": close}, ...]`` sorted by date. Yahoo only
serves today's estimates, so a run for an older week returns none of them.
"""

from __future__ import annotations

import math
import statistics
from datetime import date, timedelta
from typing import Any

MIN_PEERS = 4
LIVE_ESTIMATE_DAYS = 7


def traded_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop the zero-volume placeholder bars a suspended stock still gets.

    A series that never reports volume (currencies, some indices) is kept whole.
    """
    if not any(row.get("v") for row in rows):
        return rows
    return [row for row in rows if row.get("v") != 0]


def window_return(rows: list[dict[str, Any]], end: str, days: int) -> float | None:
    """Percent change over ``days`` calendar days to ``end``.

    The base is the last close on or before the start. None when nothing traded
    inside the window (suspended, delisted, stale cache) or no base exists.
    """
    start = (date.fromisoformat(end) - timedelta(days=days)).isoformat()
    base = last = None
    for row in rows:
        if row["d"] > end:
            break
        if row["d"] <= start:
            base = row
        else:
            last = row
    if base is None or last is None or not base["c"]:
        return None
    return (last["c"] / base["c"] - 1) * 100


def peer_median(values: list[float | None]) -> float | None:
    """Median of the values present, or None below ``MIN_PEERS``."""
    kept = [v for v in values if v is not None and math.isfinite(v)]
    return statistics.median(kept) if len(kept) >= MIN_PEERS else None


def estimates_are_live(as_of: str, today: str) -> bool:
    """Whether today's Yahoo estimates may stand in for ``as_of``."""
    age = (date.fromisoformat(today) - date.fromisoformat(as_of)).days
    return 0 <= age <= LIVE_ESTIMATE_DAYS


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def eps_revision_90d(yf_ticker: Any) -> dict[str, Any] | None:
    """Next fiscal year EPS consensus now against 90 days ago.

    ``pct`` is None when either value is zero or negative; ``display`` then
    states both values, because a percentage of a loss reads backwards.
    """
    try:
        row = yf_ticker.eps_trend.loc["+1y"]
    except Exception:  # noqa: BLE001 - yfinance raises many types when a table is missing
        return None
    now, ago = _finite(row.get("current")), _finite(row.get("90daysAgo"))
    if now is None or ago is None:
        return None
    if ago > 0 and now > 0:
        pct = round((now / ago - 1) * 100, 1)
        display = f"{pct:+.1f}%"
    else:
        pct = None
        word = "上修" if now > ago else "下修" if now < ago else "未变"
        display = f"{ago:.2f} → {now:.2f}（{word}）"
    return {"now": now, "ago_90d": ago, "pct": pct, "display": display}


def forward_pe(yf_ticker: Any) -> float | None:
    """Yahoo forward P/E, or None when missing or not positive."""
    try:
        value = _finite((yf_ticker.info or {}).get("forwardPE"))
    except Exception:  # noqa: BLE001 - network and parse errors both mean "not available"
        return None
    return round(value, 1) if value is not None and value > 0 else None
