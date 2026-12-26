#!/usr/bin/env python3
"""Canonical market trading-day calendar and CLI shared across backend, host scripts, and skills.

Single source of truth for:
- reading co-located ``market_holidays.json`` (overridable via explicit ``path`` or
  ``DALTON_MONITOR_HOLIDAYS_PATH``),
- resolving CN / HK / US exchange trading days via ``exchange_calendars`` with supplemental
  holiday overrides taking precedence,
- derived calendar operations (previous day, date ranges, completed weeks, month-end, T+/-N
  trading-day offsets),
- stdlib holiday fallback (exact NYSE schedule + fixed Gregorian subset for HK/CN), and
- the trading-day offset CLI used by Dalton skills.

Depends only on the Python standard library and optional ``exchange_calendars``.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any, Literal
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

MarketKind = Literal["cn", "hk", "us"]

EXTRA_HOLIDAYS_PATH = Path(__file__).resolve().parent / "market_holidays.json"
_EXTRA_HOLIDAYS_CACHE: dict[str, tuple[int, dict[str, dict[str, str]]]] = {}

_CALENDAR_ID_TO_MARKET: dict[str, MarketKind] = {
    "XSHG": "cn",
    "XSHE": "cn",
    "BJSE": "cn",
    "XHKG": "hk",
    "XNYS": "us",
    "XNAS": "us",
}

_EXCHANGE_ALIASES: dict[str, MarketKind] = {
    **_CALENDAR_ID_TO_MARKET,
    "NYSE": "us",
    "NASDAQ": "us",
    "US": "us",
    "HKEX": "hk",
    "HK": "hk",
    "SSE": "cn",
    "SZSE": "cn",
    "CN": "cn",
}

DEFAULT_MARKET_TZ: dict[MarketKind, str] = {
    "us": "America/New_York",
    "hk": "Asia/Hong_Kong",
    "cn": "Asia/Shanghai",
}

DEFAULT_EXCHANGE_TZ: dict[str, str] = {
    mic: DEFAULT_MARKET_TZ[mk] for mic, mk in _CALENDAR_ID_TO_MARKET.items()
}


class CalendarLookupError(RuntimeError):
    """Raised when exchange calendar lookup fails instead of silently falling back."""


def _load_json_safe(path: Path, default: Any = None) -> Any:
    try:
        if not path.is_file():
            return default
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def load_extra_holidays(path: str | Path | None = None) -> dict[str, dict[str, str]]:
    """Load configurable per-market temporary closure overrides from JSON.

    Resolution priority: explicit ``path`` -> ``DALTON_MONITOR_HOLIDAYS_PATH`` ->
    co-located ``market_holidays.json``.
    Each market entry accepts either a list of ``YYYY-MM-DD`` date strings or a
    mapping of ``{"YYYY-MM-DD": "reason"}``.
    """
    env_override = os.environ.get("DALTON_MONITOR_HOLIDAYS_PATH", "").strip()
    target = (
        Path(path).expanduser()
        if path is not None and str(path).strip()
        else (Path(env_override).expanduser() if env_override else EXTRA_HOLIDAYS_PATH)
    )
    key = str(target)
    try:
        st = target.stat()
    except OSError:
        _EXTRA_HOLIDAYS_CACHE.pop(key, None)
        return {"cn": {}, "hk": {}, "us": {}}

    cached = _EXTRA_HOLIDAYS_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns:
        return cached[1]

    raw = _load_json_safe(target, {})
    parsed: dict[str, dict[str, str]] = {"cn": {}, "hk": {}, "us": {}}
    if isinstance(raw, dict):
        for mk in ("cn", "hk", "us"):
            val = raw.get(mk)
            if isinstance(val, list):
                for item in val:
                    ds = str(item).strip()[:10]
                    if ds:
                        parsed[mk][ds] = ""
            elif isinstance(val, dict):
                for d_k, reason_v in val.items():
                    ds = str(d_k).strip()[:10]
                    if ds:
                        parsed[mk][ds] = str(reason_v or "").strip()
    _EXTRA_HOLIDAYS_CACHE[key] = (st.st_mtime_ns, parsed)
    return parsed


def calendar_name(market: MarketKind) -> str:
    """Return canonical ``exchange_calendars`` ID for ``market``."""
    if market == "cn":
        return "XSHG"
    if market == "hk":
        return "XHKG"
    if market == "us":
        return "XNYS"
    raise ValueError(f"Unsupported market: {market!r}")


def market_for_calendar_id(calendar_id: str | None) -> MarketKind | None:
    """Map an exchange MIC or calendar ID to ``'cn' | 'hk' | 'us'``, or ``None``."""
    key = str(calendar_id or "").strip().upper()
    return _CALENDAR_ID_TO_MARKET.get(key)


def resolve_exchange(exchange: str) -> tuple[MarketKind | None, str]:
    """Normalize an exchange code or alias to ``(market_or_none, calendar_id)``."""
    key = str(exchange or "").strip().upper()
    mk = _EXCHANGE_ALIASES.get(key)
    if mk is not None:
        return mk, calendar_name(mk)
    return None, key


def default_timezone_for_exchange(exchange: str) -> str:
    """Return the default IANA timezone for an exchange code or alias."""
    mk, _cal = resolve_exchange(exchange)
    if mk is not None:
        return DEFAULT_MARKET_TZ[mk]
    return DEFAULT_EXCHANGE_TZ.get(str(exchange or "").strip().upper(), "America/New_York")


def is_extra_holiday(
    market: MarketKind,
    day: date | str,
    *,
    path: str | Path | None = None,
) -> bool:
    """Return True iff ``day`` is listed as a supplemental holiday for ``market``."""
    calendar_name(market)
    day_str = day.isoformat() if isinstance(day, date) else str(day).strip()[:10]
    extra = load_extra_holidays(path).get(market) or {}
    return day_str in extra


def _easter_sunday(year: int) -> date:
    """Compute Easter Sunday for a given Gregorian year (Anonymous Gregorian algorithm)."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """Return the n-th (1-based) occurrence of weekday (0=Mon..6=Sun) in (year, month)."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    """Return the last occurrence of weekday (0=Mon..6=Sun) in (year, month)."""
    next_first = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last_day = next_first - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def _observed(d: date, allow_prior_year: bool = False) -> date | None:
    """NYSE weekend observance rule: Saturday -> Friday, Sunday -> Monday."""
    if d.weekday() == 5:
        obs = d - timedelta(days=1)
        if obs.year < d.year and not allow_prior_year:
            return None
        return obs
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def us_nyse_holidays(year: int) -> set[date]:
    """Return the exact set of NYSE full-day holidays for ``year`` using stdlib."""
    holidays: set[date] = set()
    nyd = _observed(date(year, 1, 1), allow_prior_year=False)
    if nyd:
        holidays.add(nyd)
    if year >= 1998:
        holidays.add(_nth_weekday(year, 1, 0, 3))
    holidays.add(_nth_weekday(year, 2, 0, 3))
    holidays.add(_easter_sunday(year) - timedelta(days=2))
    holidays.add(_last_weekday(year, 5, 0))
    if year >= 2022:
        jt = _observed(date(year, 6, 19))
        if jt:
            holidays.add(jt)
    ind = _observed(date(year, 7, 4))
    if ind:
        holidays.add(ind)
    holidays.add(_nth_weekday(year, 9, 0, 1))
    holidays.add(_nth_weekday(year, 11, 3, 4))
    xmas = _observed(date(year, 12, 25))
    if xmas:
        holidays.add(xmas)
    return holidays


def hk_fixed_holidays(year: int) -> set[date]:
    """Return a subset of Gregorian fixed HKEX holidays for ``year`` (stdlib fallback only)."""
    easter = _easter_sunday(year)
    return {
        date(year, 1, 1),
        easter - timedelta(days=2),
        easter + timedelta(days=1),
        date(year, 5, 1),
        date(year, 7, 1),
        date(year, 10, 1),
        date(year, 12, 25),
        date(year, 12, 26),
    }


def cn_fixed_holidays(year: int) -> set[date]:
    """Return a subset of Gregorian fixed A-share holidays for ``year`` (stdlib fallback only)."""
    return {
        date(year, 1, 1),
        date(year, 5, 1),
        date(year, 10, 1),
        date(year, 10, 2),
        date(year, 10, 3),
    }


def is_trading_day_stdlib(d: date, exchange: str = "XNYS") -> bool:
    """Check whether ``d`` is a trading day using stdlib holiday tables only."""
    if d.weekday() >= 5:
        return False
    mk, _cal = resolve_exchange(exchange)
    if mk == "us":
        return d not in us_nyse_holidays(d.year)
    if mk == "hk":
        return d not in hk_fixed_holidays(d.year)
    if mk == "cn":
        return d not in cn_fixed_holidays(d.year)
    return True


def _is_calendar_out_of_bounds(exc: Exception) -> bool:
    if type(exc).__name__ == "DateOutOfBounds":
        return True
    try:
        from exchange_calendars.errors import DateOutOfBounds

        return isinstance(exc, DateOutOfBounds)
    except Exception:
        return False


@lru_cache(maxsize=6)
def _get_exchange_calendar(cal_name: str):
    import exchange_calendars as xcals

    return xcals.get_calendar(cal_name)


def inspect_trading_day(
    market: MarketKind,
    day: date,
    *,
    get_exchange_calendar: Callable[[str], Any] | None = None,
    holidays_path: str | Path | None = None,
    allow_stdlib_fallback: bool = False,
    stdlib_on_oob: bool = False,
) -> tuple[bool, str, str | None]:
    """Return ``(is_trading, session_source, session_note)`` merging extra holidays & OOB fallback.

    - Supplemental closures in ``market_holidays.json`` override exchange calendars.
    - On ``DateOutOfBounds``: uses stdlib holidays when ``stdlib_on_oob=True`` (skill CLI),
      otherwise falls back to ``day.weekday() < 5`` with ``session_source="weekday_fallback"``
      (backend and monitor feeds).
    - On missing ``exchange_calendars`` (``ImportError``): falls back to stdlib only when
      ``allow_stdlib_fallback=True``.
    - All other calendar lookup failures raise ``CalendarLookupError``.
    """
    cal_name = calendar_name(market)
    day_str = day.isoformat()
    extra = load_extra_holidays(holidays_path).get(market) or {}
    if day_str in extra:
        note = extra[day_str] or f"休市补充表标注 {day_str} 休市"
        return False, "holiday_override", note
    cal_getter = get_exchange_calendar or _get_exchange_calendar
    try:
        cal = cal_getter(cal_name)
        return bool(cal.is_session(day_str)), "calendar", None
    except ImportError as exc:
        if allow_stdlib_fallback:
            src = "stdlib_nyse" if market == "us" else "stdlib_weekday"
            return is_trading_day_stdlib(day, cal_name), src, None
        logger.error("交易所日历 %s 查询交易日 %s 失败: %s", cal_name, day_str, exc)
        raise CalendarLookupError(f"交易所日历 {cal_name} 查询 {day_str} 失败: {exc}") from exc
    except Exception as exc:
        if _is_calendar_out_of_bounds(exc):
            if stdlib_on_oob:
                src = "stdlib_nyse" if market == "us" else "stdlib_weekday"
                note = f"交易日历 {cal_name} 未覆盖 {day_str}，按内置节假日表兜底"
                return is_trading_day_stdlib(day, cal_name), src, note
            note = f"交易日历 {cal_name} 未覆盖 {day_str}，按工作日兜底"
            logger.warning("%s (%s)", note, exc)
            return day.weekday() < 5, "weekday_fallback", note
        logger.error("交易所日历 %s 查询交易日 %s 失败: %s", cal_name, day_str, exc)
        raise CalendarLookupError(f"交易所日历 {cal_name} 查询 {day_str} 失败: {exc}") from exc


def is_trading_day(
    market: MarketKind,
    day: date,
    *,
    get_exchange_calendar: Callable[[str], Any] | None = None,
    holidays_path: str | Path | None = None,
    allow_stdlib_fallback: bool = False,
    stdlib_on_oob: bool = False,
) -> bool:
    """Return True if ``day`` is an exchange trading session."""
    is_td, _src, _note = inspect_trading_day(
        market,
        day,
        get_exchange_calendar=get_exchange_calendar,
        holidays_path=holidays_path,
        allow_stdlib_fallback=allow_stdlib_fallback,
        stdlib_on_oob=stdlib_on_oob,
    )
    return is_td


def previous_trading_day(
    market: MarketKind,
    day: date,
    *,
    max_lookback_days: int = 30,
    get_exchange_calendar: Callable[[str], Any] | None = None,
    holidays_path: str | Path | None = None,
    allow_stdlib_fallback: bool = False,
    stdlib_on_oob: bool = False,
) -> date:
    """Return the latest exchange trading day strictly before ``day``."""
    cursor = day - timedelta(days=1)
    for _ in range(max_lookback_days):
        if is_trading_day(
            market,
            cursor,
            get_exchange_calendar=get_exchange_calendar,
            holidays_path=holidays_path,
            allow_stdlib_fallback=allow_stdlib_fallback,
            stdlib_on_oob=stdlib_on_oob,
        ):
            return cursor
        cursor -= timedelta(days=1)
    return cursor


def trading_days_in_range(
    market: MarketKind,
    start_day: date | str,
    end_day: date | str,
    *,
    get_exchange_calendar: Callable[[str], Any] | None = None,
    holidays_path: str | Path | None = None,
) -> list[str]:
    """Return ISO dates of exchange trading sessions strictly after ``start_day`` up to and including ``end_day``.

    Without ``exchange_calendars`` installed, US dates come from the stdlib NYSE holiday schedule
    (regular holidays); CN/HK raise ``CalendarLookupError`` because their stdlib tables are partial.
    """
    d0 = date.fromisoformat(start_day) if isinstance(start_day, str) else start_day
    d1 = date.fromisoformat(end_day) if isinstance(end_day, str) else end_day
    if d1 <= d0:
        return []
    cal_name = calendar_name(market)
    start_next = (d0 + timedelta(days=1)).isoformat()
    end_str = d1.isoformat()
    extra = load_extra_holidays(holidays_path).get(market) or {}
    cal_getter = get_exchange_calendar or _get_exchange_calendar
    try:
        cal = cal_getter(cal_name)
        sessions = cal.sessions_in_range(start_next, end_str)
        out = [ts.strftime("%Y-%m-%d") for ts in sessions]
        if extra:
            out = [ds for ds in out if ds not in extra]
        return out
    except Exception as exc:
        if isinstance(exc, ImportError) and market == "us":
            return [
                cand.isoformat()
                for cand in (d0 + timedelta(days=n) for n in range(1, (d1 - d0).days + 1))
                if cand.isoformat() not in extra and is_trading_day_stdlib(cand, cal_name)
            ]
        if _is_calendar_out_of_bounds(exc):
            logger.warning(
                "交易所日历 %s 枚举交易日区间 (%s, %s] 越界，按工作日与休市补充表兜底: %s",
                cal_name,
                d0.isoformat(),
                end_str,
                exc,
            )
            cal = cal_getter(cal_name)
            cal_first = cal.first_session.date()
            cal_last = cal.last_session.date()
            range_start = d0 + timedelta(days=1)
            out_days: list[str] = []
            if range_start < cal_first:
                pre_end = min(d1, cal_first - timedelta(days=1))
                for offset in range((pre_end - range_start).days + 1):
                    cand = range_start + timedelta(days=offset)
                    if is_trading_day(
                        market,
                        cand,
                        get_exchange_calendar=cal_getter,
                        holidays_path=holidays_path,
                    ):
                        out_days.append(cand.isoformat())
            in_start = max(range_start, cal_first)
            in_end = min(d1, cal_last)
            if in_start <= in_end:
                in_sessions = cal.sessions_in_range(in_start.isoformat(), in_end.isoformat())
                for ts in in_sessions:
                    ds = ts.strftime("%Y-%m-%d")
                    if ds not in extra:
                        out_days.append(ds)
            if d1 > cal_last:
                suf_start = max(range_start, cal_last + timedelta(days=1))
                for offset in range((d1 - suf_start).days + 1):
                    cand = suf_start + timedelta(days=offset)
                    if is_trading_day(
                        market,
                        cand,
                        get_exchange_calendar=cal_getter,
                        holidays_path=holidays_path,
                    ):
                        out_days.append(cand.isoformat())
            return out_days
        logger.error(
            "交易所日历 %s 枚举交易日区间 (%s, %s] 失败: %s",
            cal_name,
            d0.isoformat(),
            end_str,
            exc,
        )
        raise CalendarLookupError(
            f"交易所日历 {cal_name} 枚举交易日区间 ({d0.isoformat()}, {end_str}] 失败: {exc}"
        ) from exc


def trading_days_between(
    market: MarketKind,
    start_day: date | str,
    end_day: date | str,
    *,
    get_exchange_calendar: Callable[[str], Any] | None = None,
    holidays_path: str | Path | None = None,
) -> int:
    """Count exchange trading sessions strictly after ``start_day`` up to and including ``end_day``."""
    return len(
        trading_days_in_range(
            market,
            start_day,
            end_day,
            get_exchange_calendar=get_exchange_calendar,
            holidays_path=holidays_path,
        )
    )


def completed_trading_weeks(
    market: MarketKind,
    start_day: date | str,
    as_of_day: date | str,
    *,
    get_exchange_calendar: Callable[[str], Any] | None = None,
    holidays_path: str | Path | None = None,
) -> list[str]:
    """Return final trading day (ISO) of every completed ISO trading week in ``[start_day, as_of_day]``."""
    d_start = date.fromisoformat(start_day) if isinstance(start_day, str) else start_day
    d_end = date.fromisoformat(as_of_day) if isinstance(as_of_day, str) else as_of_day
    if d_end < d_start:
        return []
    week_sunday = d_end + timedelta(days=6 - d_end.weekday())
    sessions = trading_days_in_range(
        market,
        d_start - timedelta(days=1),
        week_sunday,
        get_exchange_calendar=get_exchange_calendar,
        holidays_path=holidays_path,
    )
    by_iso_week: dict[tuple[int, int], str] = {}
    for ds in sessions:
        dt = date.fromisoformat(ds)
        iso_wk = (dt.isocalendar().year, dt.isocalendar().week)
        prev = by_iso_week.get(iso_wk)
        if prev is None or ds > prev:
            by_iso_week[iso_wk] = ds
    start_str = d_start.isoformat()
    end_str = d_end.isoformat()
    return sorted(ds for ds in by_iso_week.values() if start_str <= ds <= end_str)


def last_trading_day_of_month(
    market: MarketKind,
    year: int,
    month: int,
    *,
    get_exchange_calendar: Callable[[str], Any] | None = None,
    holidays_path: str | Path | None = None,
) -> date:
    """Return the final scheduled exchange session date in ``(year, month)``."""
    next_month = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    cursor = next_month - timedelta(days=1)
    while cursor.month == month:
        if is_trading_day(
            market,
            cursor,
            get_exchange_calendar=get_exchange_calendar,
            holidays_path=holidays_path,
        ):
            return cursor
        cursor -= timedelta(days=1)
    raise ValueError(f"No trading day found in {year:04d}-{month:02d} for {market}")


def compute_trading_day(
    anchor: date,
    offset: int,
    exchange: str = "XNYS",
    *,
    get_exchange_calendar: Callable[[str], Any] | None = None,
    holidays_path: str | Path | None = None,
) -> tuple[date, str]:
    """Compute ``anchor +/- offset`` trading days. Returns ``(result_date, backend_name)``.

    - Supplemental closures in ``market_holidays.json`` take precedence.
    - CN/HK/US: when ``exchange_calendars`` is out of bounds or not installed, falls back to
      stdlib holiday tables (keeping NYSE holiday accuracy past the published horizon).
    - Other exchanges: when the library is not installed or the date is out of bounds,
      counts weekdays.
    - Invalid exchange codes (with the library installed) and other calendar lookup errors
      raise ``CalendarLookupError``.
    """
    market, cal_name = resolve_exchange(exchange)
    cal_getter = get_exchange_calendar or _get_exchange_calendar

    def _check_day(d: date) -> tuple[bool, str]:
        if market is not None:
            is_td, src, _note = inspect_trading_day(
                market,
                d,
                get_exchange_calendar=cal_getter,
                holidays_path=holidays_path,
                allow_stdlib_fallback=True,
                stdlib_on_oob=True,
            )
            backend = "exchange_calendars" if src == "calendar" else src
            return is_td, backend
        if not cal_name:
            raise CalendarLookupError(f"Invalid exchange: {exchange!r}")
        day_str = d.isoformat()
        try:
            cal = cal_getter(cal_name)
        except ImportError:
            return is_trading_day_stdlib(d, cal_name), "stdlib_weekday"
        except Exception as exc:
            raise CalendarLookupError(f"交易所日历 {cal_name} 加载失败: {exc}") from exc
        try:
            return bool(cal.is_session(day_str)), "exchange_calendars"
        except Exception as exc:
            if _is_calendar_out_of_bounds(exc):
                return is_trading_day_stdlib(d, cal_name), "stdlib_weekday"
            raise CalendarLookupError(f"交易所日历 {cal_name} 查询 {day_str} 失败: {exc}") from exc

    if offset == 0:
        cur = anchor
        while True:
            is_td, backend = _check_day(cur)
            if is_td:
                return cur, backend
            cur += timedelta(days=1)

    step = -1 if offset < 0 else 1
    remaining = abs(offset)
    cur = anchor
    backend = "exchange_calendars"
    while remaining > 0:
        cur += timedelta(days=step)
        is_td, backend = _check_day(cur)
        if is_td:
            remaining -= 1
    return cur, backend


def format_iso_at(d: date, hhmm: str, tz_name: str) -> str:
    """Combine date and HH:MM in ``tz_name`` to produce an ISO-8601 timestamp with DST-accurate UTC offset."""
    parts = hhmm.strip().split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"Invalid --at time format '{hhmm}', expected HH:MM or HH:MM:SS")
    hour = int(parts[0])
    minute = int(parts[1])
    second = int(parts[2]) if len(parts) == 3 else 0
    tz = ZoneInfo(tz_name)
    dt = datetime.combine(d, time(hour, minute, second), tzinfo=tz)
    return dt.isoformat(timespec="seconds")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Compute T-N or T+N trading days for Dalton earnings automations (PS.7)."
    )
    p.add_argument("--date", required=True, help="Anchor date in YYYY-MM-DD format (e.g. earnings release date)")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--minus", type=int, help="Number of trading days before --date (e.g. 3 for tm3)")
    group.add_argument("--plus", type=int, help="Number of trading days after --date (e.g. 1 for tp1)")
    group.add_argument("--offset", type=int, help="Signed trading-day offset (e.g. -3 or +1)")
    p.add_argument("--exchange", default="XNYS", help="Exchange MIC code (default: XNYS)")
    p.add_argument("--at", default=None, help="Optional local time HH:MM to emit full timezone-aware ISO timestamp")
    p.add_argument("--timezone", default=None, help="Optional IANA timezone (default: inferred from exchange)")
    p.add_argument("--json", action="store_true", help="Output structured JSON")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        anchor = date.fromisoformat(args.date)
    except ValueError as exc:
        err = {"ok": False, "error": f"Invalid --date '{args.date}': {exc}", "hint": "Use YYYY-MM-DD"}
        if args.json:
            print(json.dumps(err, ensure_ascii=False))
        else:
            print(f"Error: {err['error']}", file=sys.stderr)
        return 1

    if args.minus is not None:
        if args.minus < 0:
            print("Error: --minus must be non-negative", file=sys.stderr)
            return 1
        offset = -args.minus
    elif args.plus is not None:
        if args.plus < 0:
            print("Error: --plus must be non-negative", file=sys.stderr)
            return 1
        offset = args.plus
    else:
        offset = args.offset

    exchange = args.exchange.upper()
    tz_name = args.timezone or default_timezone_for_exchange(exchange)

    try:
        result_date, backend = compute_trading_day(anchor, offset, exchange=exchange)
        iso_dt = format_iso_at(result_date, args.at, tz_name) if args.at else None
    except Exception as exc:
        err = {"ok": False, "error": str(exc)}
        if args.json:
            print(json.dumps(err, ensure_ascii=False))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        payload = {
            "ok": True,
            "anchor_date": anchor.isoformat(),
            "offset": offset,
            "exchange": exchange,
            "trading_date": result_date.isoformat(),
            "timezone": tz_name,
            "next_run_at": iso_dt,
            "calendar_backend": backend,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if iso_dt:
            print(iso_dt)
        else:
            print(result_date.isoformat())
    return 0


if __name__ == "__main__":
    sys.exit(main())
