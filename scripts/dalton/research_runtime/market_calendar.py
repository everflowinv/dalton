"""Shared NYSE & CN A-share trading-day helpers for host research runtime.

Delegates NYSE stdlib holidays and CN A-share trading-day lookups to
``src.dalton.market_calendar``.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_market_calendar() -> Any:
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    from src.dalton import market_calendar as mod

    return mod


def us_nyse_holidays(year: int) -> set[date]:
    return _load_market_calendar().us_nyse_holidays(year)


def is_us_trading_day(d: date) -> bool:
    return bool(_load_market_calendar().is_trading_day_stdlib(d, "XNYS"))


def is_cn_trading_day(d: date) -> bool:
    return bool(_load_market_calendar().is_market_trading_day("cn", d))


def latest_us_trading_day(ref_date: date) -> date:
    """Return `ref_date` if it is an NYSE trading day, otherwise step back to the most recent NYSE trading day."""
    d = ref_date
    while not is_us_trading_day(d):
        d -= timedelta(days=1)
    return d


def latest_cn_trading_day(ref_date: date) -> date:
    """Return `ref_date` if it is an A-share trading day, otherwise step back to the most recent one."""
    cal = _load_market_calendar()
    if cal.is_market_trading_day("cn", ref_date):
        return ref_date
    prev = cal.previous_market_trading_day("cn", ref_date)
    if prev is None:
        raise ValueError(f"No CN trading day found on or before {ref_date.isoformat()}")
    return prev


def prev_cn_trading_day(ref_date: date, steps: int = 1) -> date:
    """Return `steps` A-share trading days before `latest_cn_trading_day(ref_date)`."""
    cal = _load_market_calendar()
    d = latest_cn_trading_day(ref_date)
    for _ in range(max(0, steps)):
        prev = cal.previous_market_trading_day("cn", d)
        if prev is None:
            raise ValueError(f"No CN trading day found before {d.isoformat()}")
        d = prev
    return d


__all__ = [
    "is_cn_trading_day",
    "is_us_trading_day",
    "latest_cn_trading_day",
    "latest_us_trading_day",
    "prev_cn_trading_day",
    "us_nyse_holidays",
]
