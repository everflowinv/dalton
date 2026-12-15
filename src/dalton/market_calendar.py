"""Backend facade over the shared trading-day calendar and ``market_protocol.calendars``.

Delegates trading-day rules, supplemental holiday loading (``market_holidays.json``,
overridable via ``DALTON_MONITOR_HOLIDAYS_PATH``), range/week/month helpers, and NYSE
stdlib holidays to ``plugins/dalton/skills/dalton-conventions/scripts/trading_days.py``.
Keeps ``is_market_trading_day`` / ``previous_market_trading_day`` adapters for backend
callers passing upstream ``market_protocol.calendars`` instances.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

from src.dalton.report_skills import load_skill_module

_CONVENTIONS_SKILL_DIR = (
    Path(__file__).resolve().parents[2] / "plugins" / "dalton" / "skills" / "dalton-conventions"
)
_shared = load_skill_module("scripts/trading_days.py", skill_dir=_CONVENTIONS_SKILL_DIR)

MarketKind = _shared.MarketKind
CalendarLookupError = _shared.CalendarLookupError
EXTRA_HOLIDAYS_PATH: Path = _shared.EXTRA_HOLIDAYS_PATH
_get_exchange_calendar = _shared._get_exchange_calendar

load_extra_holidays = _shared.load_extra_holidays
is_extra_holiday = _shared.is_extra_holiday
calendar_name = _shared.calendar_name
market_for_calendar_id = _shared.market_for_calendar_id
inspect_trading_day = _shared.inspect_trading_day
is_trading_day = _shared.is_trading_day
is_trading_day_stdlib = _shared.is_trading_day_stdlib
previous_trading_day = _shared.previous_trading_day
trading_days_in_range = _shared.trading_days_in_range
trading_days_between = _shared.trading_days_between
completed_trading_weeks = _shared.completed_trading_weeks
last_trading_day_of_month = _shared.last_trading_day_of_month
us_nyse_holidays = _shared.us_nyse_holidays


def is_market_trading_day(
    market: MarketKind,
    day: date,
    *,
    calendar: Any | None = None,
    holidays_path: str | Path | None = None,
) -> bool:
    """Return True iff ``day`` is a trading day for ``market``.

    Supplemental closures in ``market_holidays.json`` take precedence;
    otherwise delegates to upstream ``market_protocol.calendars``.
    """
    cal_name = calendar_name(market)
    extra = load_extra_holidays(holidays_path).get(market) or {}
    if day.isoformat() in extra:
        return False
    if calendar is None:
        from market_protocol.calendars import get_calendar

        calendar = get_calendar(cal_name)
    return bool(calendar.is_trading_day(day))


def previous_market_trading_day(
    market: MarketKind,
    day: date,
    *,
    calendar: Any | None = None,
    holidays_path: str | Path | None = None,
    max_lookback_days: int = 30,
) -> date | None:
    """Return the latest trading day strictly before ``day``.

    Supplemental closures in ``market_holidays.json`` take precedence;
    otherwise delegates to upstream ``market_protocol.calendars``.
    """
    cal_name = calendar_name(market)
    if calendar is None:
        from market_protocol.calendars import get_calendar

        calendar = get_calendar(cal_name)
    cursor = day - timedelta(days=1)
    for _ in range(max_lookback_days):
        if is_market_trading_day(
            market,
            cursor,
            calendar=calendar,
            holidays_path=holidays_path,
        ):
            return cursor
        cursor -= timedelta(days=1)
    return None


__all__ = [
    "CalendarLookupError",
    "EXTRA_HOLIDAYS_PATH",
    "MarketKind",
    "calendar_name",
    "completed_trading_weeks",
    "inspect_trading_day",
    "is_extra_holiday",
    "is_market_trading_day",
    "is_trading_day",
    "is_trading_day_stdlib",
    "last_trading_day_of_month",
    "load_extra_holidays",
    "market_for_calendar_id",
    "previous_market_trading_day",
    "previous_trading_day",
    "trading_days_between",
    "trading_days_in_range",
    "us_nyse_holidays",
]
