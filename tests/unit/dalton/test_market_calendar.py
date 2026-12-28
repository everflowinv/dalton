"""Unit tests for unified CN/HK trading-day calendar and supplemental holiday overrides."""

from __future__ import annotations

from datetime import date, datetime, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import create_autospec
from zoneinfo import ZoneInfo

import pytest

from market_protocol.calendars import get_calendar
from scripts.dalton.monitor_feeds import common as feeds_common
from src.dalton import market_calendar
from src.dalton.autonomy import price_trigger
from src.dalton.watchlist import indicators
from src.server.models.automation import MarketType

CN_TZ = ZoneInfo("Asia/Shanghai")
HK_TZ = ZoneInfo("Asia/Hong_Kong")
US_TZ = ZoneInfo("America/New_York")


def test_2027_new_year_and_spring_festival_cn_and_hk_trading_days() -> None:
    """2027-01-01 CN closed, 2027-01-04 CN open, 2027-02-08..02-12 CN closed (Spring Festival), 2027-02-15 CN open,
    HK matching upstream XHKG calendar across the same dates."""
    # New Year's Day 2027-01-01 (Friday) and first trading day 2027-01-04 (Monday)
    assert market_calendar.is_market_trading_day("cn", date(2027, 1, 1)) is False
    assert market_calendar.is_market_trading_day("cn", date(2027, 1, 4)) is True
    assert market_calendar.is_market_trading_day("hk", date(2027, 1, 1)) is False
    assert market_calendar.is_market_trading_day("hk", date(2027, 1, 4)) is True

    # Spring Festival week 2027-02-08 (Mon) .. 2027-02-12 (Fri)
    cn_expected = {
        date(2027, 2, 8): False,
        date(2027, 2, 9): False,
        date(2027, 2, 10): False,
        date(2027, 2, 11): False,
        date(2027, 2, 12): False,
        date(2027, 2, 15): True,
    }
    hk_cal = get_calendar("XHKG")
    for d, expected_cn in cn_expected.items():
        assert market_calendar.is_market_trading_day("cn", d) is expected_cn, d.isoformat()
        expected_hk = hk_cal.is_trading_day(d)
        assert market_calendar.is_market_trading_day("hk", d) is expected_hk, d.isoformat()

    # HK specific check: Feb 8-9 closed, Feb 10-12 open
    assert market_calendar.is_market_trading_day("hk", date(2027, 2, 8)) is False
    assert market_calendar.is_market_trading_day("hk", date(2027, 2, 9)) is False
    assert market_calendar.is_market_trading_day("hk", date(2027, 2, 10)) is True
    assert market_calendar.is_market_trading_day("hk", date(2027, 2, 11)) is True
    assert market_calendar.is_market_trading_day("hk", date(2027, 2, 12)) is True

    # Previous trading day skips supplemental closures
    assert market_calendar.previous_market_trading_day("cn", date(2027, 1, 4)) == date(2026, 12, 31)
    assert market_calendar.previous_market_trading_day("cn", date(2027, 2, 12)) == date(2027, 2, 4)
    assert market_calendar.previous_market_trading_day("hk", date(2027, 2, 10)) == date(2027, 2, 5)
    assert market_calendar.previous_market_trading_day("hk", date(2023, 9, 4)) == date(2023, 8, 31)


def test_price_trigger_cn_hk_2027_holidays_and_us_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """price_trigger uses supplemental holidays for CN/HK while leaving US unchanged."""
    # 1) 2027-01-01 10:00 local: CN & HK both closed (no regular session)
    cn_ny = datetime(2027, 1, 1, 10, 0, tzinfo=CN_TZ)
    hk_ny = datetime(2027, 1, 1, 10, 0, tzinfo=HK_TZ)
    assert price_trigger.trading_session_date("600001.SS", MarketType.STOCK, cn_ny) is None
    assert price_trigger.trading_session_date("000001.SZ", MarketType.STOCK, cn_ny) is None
    assert price_trigger._hk_cn_session_info("600001.SS", MarketType.STOCK, cn_ny) is None
    assert price_trigger.trading_session_date("0001.HK", MarketType.STOCK, hk_ny) is None
    assert price_trigger._hk_cn_session_info("0001.HK", MarketType.STOCK, hk_ny) is None

    # 2) 2027-01-04 10:00 local: CN & HK open, previous session is 2026-12-31 (not 2027-01-01!)
    cn_jan4 = datetime(2027, 1, 4, 10, 0, tzinfo=CN_TZ)
    hk_jan4 = datetime(2027, 1, 4, 10, 0, tzinfo=HK_TZ)
    assert price_trigger.trading_session_date("600001.SS", MarketType.STOCK, cn_jan4) == "2027-01-04"
    cn_info_jan4 = price_trigger._hk_cn_session_info("600001.SS", MarketType.STOCK, cn_jan4)
    assert cn_info_jan4 is not None
    assert cn_info_jan4[0] == "2027-01-04"
    assert cn_info_jan4[1] == "2026-12-31"

    assert price_trigger.trading_session_date("0001.HK", MarketType.STOCK, hk_jan4) == "2027-01-04"
    hk_info_jan4 = price_trigger._hk_cn_session_info("0001.HK", MarketType.STOCK, hk_jan4)
    assert hk_info_jan4 is not None
    assert hk_info_jan4[0] == "2027-01-04"
    assert hk_info_jan4[1] == "2026-12-31"

    # 3) Spring Festival week 2027-02-08 .. 2027-02-12
    for day_num in (8, 9, 10, 11, 12):
        dt_cn = datetime(2027, 2, day_num, 10, 0, tzinfo=CN_TZ)
        assert price_trigger.trading_session_date("600001.SS", MarketType.STOCK, dt_cn) is None
        assert price_trigger._hk_cn_session_info("600001.SS", MarketType.STOCK, dt_cn) is None

    cn_feb15 = datetime(2027, 2, 15, 10, 0, tzinfo=CN_TZ)
    assert price_trigger.trading_session_date("600001.SS", MarketType.STOCK, cn_feb15) == "2027-02-15"
    cn_info_feb15 = price_trigger._hk_cn_session_info("600001.SS", MarketType.STOCK, cn_feb15)
    assert cn_info_feb15 is not None
    assert cn_info_feb15[0] == "2027-02-15"
    assert cn_info_feb15[1] == "2027-02-04"

    for day_num in (8, 9):
        dt_hk = datetime(2027, 2, day_num, 10, 0, tzinfo=HK_TZ)
        assert price_trigger.trading_session_date("0001.HK", MarketType.STOCK, dt_hk) is None
        assert price_trigger._hk_cn_session_info("0001.HK", MarketType.STOCK, dt_hk) is None

    for day_num, expected_prev in ((10, "2027-02-05"), (11, "2027-02-10"), (12, "2027-02-11")):
        dt_hk = datetime(2027, 2, day_num, 10, 0, tzinfo=HK_TZ)
        expected_today = f"2027-02-{day_num:02d}"
        assert price_trigger.trading_session_date("0001.HK", MarketType.STOCK, dt_hk) == expected_today
        hk_info = price_trigger._hk_cn_session_info("0001.HK", MarketType.STOCK, dt_hk)
        assert hk_info is not None
        assert hk_info[0] == expected_today
        assert hk_info[1] == expected_prev

    # 4) HK temporary closure override (Typhoon Saola 2023-09-01)
    hk_typhoon = datetime(2023, 9, 1, 10, 0, tzinfo=HK_TZ)
    assert price_trigger.trading_session_date("0001.HK", MarketType.STOCK, hk_typhoon) is None
    assert price_trigger._hk_cn_session_info("0001.HK", MarketType.STOCK, hk_typhoon) is None

    # 5) US behavior stays strictly on upstream calendar, unaffected by supplemental US overrides
    custom_holidays = tmp_path / "custom_holidays.json"
    custom_holidays.write_text(
        json.dumps({"cn": {}, "hk": {}, "us": {"2027-01-04": "synthetic override"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("DALTON_MONITOR_HOLIDAYS_PATH", str(custom_holidays))
    us_jan4 = datetime(2027, 1, 4, 11, 0, tzinfo=US_TZ)
    assert price_trigger.trading_session_date("SPY", MarketType.STOCK, us_jan4) == "2027-01-04"
    us_ny = datetime(2027, 1, 1, 11, 0, tzinfo=US_TZ)
    assert price_trigger.trading_session_date("SPY", MarketType.STOCK, us_ny) is None


def test_indicators_cn_hk_2027_holidays_and_us_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """indicators._is_exchange_trading_day uses supplemental holidays for CN/HK, leaves US unchanged."""
    for sym in ("600001.SS", "600001.SH", "000001.SZ", "920001.BJ"):
        assert indicators._is_exchange_trading_day(date(2027, 1, 1), sym) is False
        assert indicators._is_exchange_trading_day(date(2027, 1, 4), sym) is True
        assert indicators._is_exchange_trading_day(date(2027, 2, 8), sym) is False
        assert indicators._is_exchange_trading_day(date(2027, 2, 9), sym) is False
        assert indicators._is_exchange_trading_day(date(2027, 2, 10), sym) is False
        assert indicators._is_exchange_trading_day(date(2027, 2, 11), sym) is False
        assert indicators._is_exchange_trading_day(date(2027, 2, 12), sym) is False
        assert indicators._is_exchange_trading_day(date(2027, 2, 15), sym) is True

    # HK: 2027-01-01 closed, 2027-01-04 open, Feb 8-9 closed, Feb 10-12 open, Typhoon Saola closed
    assert indicators._is_exchange_trading_day(date(2027, 1, 1), "0001.HK") is False
    assert indicators._is_exchange_trading_day(date(2027, 1, 4), "0001.HK") is True
    assert indicators._is_exchange_trading_day(date(2027, 2, 8), "0001.HK") is False
    assert indicators._is_exchange_trading_day(date(2027, 2, 9), "0001.HK") is False
    assert indicators._is_exchange_trading_day(date(2027, 2, 10), "0001.HK") is True
    assert indicators._is_exchange_trading_day(date(2027, 2, 11), "0001.HK") is True
    assert indicators._is_exchange_trading_day(date(2027, 2, 12), "0001.HK") is True
    assert indicators._is_exchange_trading_day(date(2023, 9, 1), "0001.HK") is False

    # compute_symbol_metrics must not append a phantom bar on CN 2027-01-01
    cn_bars = [
        {"date": "2026-12-30", "close": 100.0, "high": 101.0, "low": 99.0, "volume": 1000},
        {"date": "2026-12-31", "close": 110.0, "high": 111.0, "low": 109.0, "volume": 1000},
    ]
    out_ny = indicators.compute_symbol_metrics(
        cn_bars,
        symbol="600001.SS",
        latest_price=110.0,
        quote_timestamp="2027-01-01T02:00:00Z",  # 2027-01-01 10:00 CST (holiday)
        now_utc=datetime(2027, 1, 1, 2, 0, tzinfo=timezone.utc),
    )
    # Without a phantom 2027-01-01 bar, 1D change remains (110 - 100)/100 = +10.0%
    assert out_ny["chg_1d"] == 10.0

    # US remains strictly on upstream calendar even when supplemental US overrides are set
    custom_holidays = tmp_path / "custom_holidays.json"
    custom_holidays.write_text(
        json.dumps({"cn": {}, "hk": {}, "us": {"2027-01-04": "synthetic override"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("DALTON_MONITOR_HOLIDAYS_PATH", str(custom_holidays))
    assert indicators._is_exchange_trading_day(date(2027, 1, 4), "SPY") is True
    assert indicators._is_exchange_trading_day(date(2027, 1, 1), "SPY") is False


def test_monitor_feeds_common_preserves_original_behavior_and_error_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """monitor_feeds.common keeps exact signatures, results, env override, and CalendarLookupError."""
    assert feeds_common.EXTRA_HOLIDAYS_PATH == market_calendar.EXTRA_HOLIDAYS_PATH
    assert feeds_common.EXTRA_HOLIDAYS_PATH.is_file()
    assert feeds_common.CalendarLookupError is market_calendar.CalendarLookupError

    # 2027-01-01, 2027-01-04, Spring Festival week, HK calendar parity
    assert feeds_common.inspect_trading_day("cn", date(2027, 1, 1))[:2] == (False, "holiday_override")
    is_td_jan4, src_jan4, note_jan4 = feeds_common.inspect_trading_day("cn", date(2027, 1, 4))
    assert (is_td_jan4, src_jan4) == (True, "weekday_fallback")
    assert note_jan4 is not None and "兜底" in note_jan4

    assert [feeds_common.is_trading_day("cn", date(2027, 2, d)) for d in range(8, 13)] == [
        False,
        False,
        False,
        False,
        False,
    ]
    assert [feeds_common.is_trading_day("hk", date(2027, 2, d)) for d in range(8, 13)] == [
        False,
        False,
        True,
        True,
        True,
    ]
    assert feeds_common.previous_trading_day("cn", date(2027, 1, 4)) == date(2026, 12, 31)
    assert feeds_common.is_trading_day("hk", date(2023, 9, 1)) is False
    assert feeds_common.trading_days_between("hk", "2023-08-31", "2023-09-04") == 1

    # Custom list-format holidays file via shared loader; monitor_feeds drops redundant wrapper
    assert not hasattr(feeds_common, "load_extra_holidays")
    assert not hasattr(feeds_common, "_effective_holidays_path")
    list_file = tmp_path / "list_holidays.json"
    list_file.write_text(json.dumps({"cn": ["2026-11-16"], "hk": [], "us": []}), encoding="utf-8")
    loaded = market_calendar.load_extra_holidays(list_file)
    assert loaded["cn"] == {"2026-11-16": ""}

    # Underlying calendar failure raises CalendarLookupError (test double via create_autospec)
    orig_get_cal = feeds_common._get_exchange_calendar
    real_cal = orig_get_cal("XSHG")
    broken_cal = SimpleNamespace(
        is_session=create_autospec(real_cal.is_session, side_effect=RuntimeError("boom")),
    )
    monkeypatch.setattr(
        feeds_common,
        "_get_exchange_calendar",
        create_autospec(orig_get_cal, return_value=broken_cal),
    )
    with pytest.raises(feeds_common.CalendarLookupError):
        feeds_common.is_trading_day("cn", date(2026, 11, 16))


def test_research_runtime_market_calendar_cn_uses_unified_entry_and_us_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """research_runtime.market_calendar delegates CN to src.dalton.market_calendar and keeps US stdlib logic intact."""
    from scripts.dalton.research_runtime import market_calendar as rr_cal

    assert not hasattr(rr_cal, "cn_fixed_holidays")
    assert "cn_fixed_holidays" not in rr_cal.__all__

    # 2027-02-12 (Spring Festival, closed) & 2027-02-15 (re-open -> prev CN trading day is 2027-02-04)
    assert rr_cal.is_cn_trading_day(date(2027, 2, 12)) is False
    assert rr_cal.latest_cn_trading_day(date(2027, 2, 12)) == date(2027, 2, 4)
    assert rr_cal.is_cn_trading_day(date(2027, 2, 15)) is True
    assert rr_cal.latest_cn_trading_day(date(2027, 2, 15)) == date(2027, 2, 15)
    assert rr_cal.prev_cn_trading_day(date(2027, 2, 15)) == date(2027, 2, 4)
    assert rr_cal.prev_cn_trading_day(date(2027, 2, 15), 2) == date(2027, 2, 3)

    # 2027-04-05 (Qingming, closed)
    assert rr_cal.is_cn_trading_day(date(2027, 4, 5)) is False
    assert rr_cal.latest_cn_trading_day(date(2027, 4, 5)) == date(2027, 4, 2)
    assert rr_cal.prev_cn_trading_day(date(2027, 4, 6)) == date(2027, 4, 2)

    # 2027-01-01 (New Year's Day, closed)
    assert rr_cal.is_cn_trading_day(date(2027, 1, 1)) is False
    assert rr_cal.latest_cn_trading_day(date(2027, 1, 1)) == date(2026, 12, 31)
    assert rr_cal.prev_cn_trading_day(date(2027, 1, 4)) == date(2026, 12, 31)

    # US NYSE helpers stay unchanged and independent of supplemental holidays JSON
    us_2027 = rr_cal.us_nyse_holidays(2027)
    assert date(2027, 1, 1) in us_2027
    assert date(2027, 2, 15) in us_2027  # Washington's Birthday
    assert date(2027, 3, 26) in us_2027  # Good Friday
    assert date(2027, 11, 25) in us_2027  # Thanksgiving
    assert date(2027, 2, 12) not in us_2027
    assert date(2027, 4, 5) not in us_2027

    assert rr_cal.is_us_trading_day(date(2027, 1, 1)) is False
    assert rr_cal.latest_us_trading_day(date(2027, 1, 1)) == date(2026, 12, 31)
    assert rr_cal.is_us_trading_day(date(2027, 2, 12)) is True
    assert rr_cal.is_us_trading_day(date(2027, 2, 15)) is False
    assert rr_cal.latest_us_trading_day(date(2027, 2, 15)) == date(2027, 2, 12)
    assert rr_cal.is_us_trading_day(date(2027, 4, 5)) is True

    custom_holidays = tmp_path / "us_override.json"
    custom_holidays.write_text(
        json.dumps({"cn": {}, "hk": {}, "us": {"2027-02-12": "synthetic override"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("DALTON_MONITOR_HOLIDAYS_PATH", str(custom_holidays))
    assert rr_cal.is_us_trading_day(date(2027, 2, 12)) is True


def test_t5_cn_leverage_evaluator_uses_cn_trading_day_across_2027_holidays(
    tmp_path: Path,
) -> None:
    """T5 (`cn-leverage-daily`) freshness check uses CN previous trading day across 2027 holidays."""
    from src.dalton.data_jobs.evaluators import (
        TaskEvaluationContext,
        evaluate_task_run,
    )

    T5_JOB_KEY = "cn-leverage-daily"

    state_dir = tmp_path / "state" / "cn-leverage"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "pipeline_status.json").write_text(
        json.dumps(
            {
                "两融核心": {"status": "completed"},
                "股指期货基差": {"status": "completed"},
                "宽基ETF份额": {"status": "completed"},
                "量化中性拥挤/Unwind": {"status": "completed"},
                "北向资金": {"status": "completed"},
                "微盘股相对强弱": {"status": "completed"},
                "可转债估值": {"status": "completed"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    dash_html = tmp_path / "research-outputs" / "cn-leverage" / "index.html"
    dash_html.parent.mkdir(parents=True, exist_ok=True)
    dash_html.write_text("<html><body>ok</body></html>", encoding="utf-8")

    t5_stdout = json.dumps(
        {
            "core": {"rows": 10},
            "futures": {"rows": 10},
            "etf": {"rows": 10},
            "limit_up": {"rows": 10},
            "aux": {},
            "quant_unwind": {"rows": 10},
        }
    )
    unwind_csv = state_dir / "quant_unwind_signals.csv"

    # (reference_date, valid_prev_cn_td, stale_date)
    cases = [
        (date(2027, 2, 12), "2027-02-04", "2027-02-03"),  # Spring Festival holiday
        (date(2027, 2, 15), "2027-02-04", "2027-02-03"),  # First trading day after Spring Festival
        (date(2027, 4, 6), "2027-04-02", "2027-04-01"),   # Day after Qingming (2027-04-05)
        (date(2027, 1, 4), "2026-12-31", "2026-12-30"),   # First trading day after 2027-01-01
    ]
    for ref_day, valid_date, stale_date in cases:
        unwind_csv.write_text(f"date,signal\n{valid_date},0.12\n", encoding="utf-8")
        res_ok = evaluate_task_run(
            TaskEvaluationContext(
                job_key=T5_JOB_KEY,
                exit_code=0,
                stdout=t5_stdout,
                data_root=tmp_path,
                reference_date=ref_day,
            )
        )
        assert res_ok.ok is True, f"expected ok for ref={ref_day} latest={valid_date}: {res_ok}"

        unwind_csv.write_text(f"date,signal\n{stale_date},0.12\n", encoding="utf-8")
        res_stale = evaluate_task_run(
            TaskEvaluationContext(
                job_key=T5_JOB_KEY,
                exit_code=0,
                stdout=t5_stdout,
                data_root=tmp_path,
                reference_date=ref_day,
            )
        )
        assert res_stale.ok is False, f"expected stale for ref={ref_day} latest={stale_date}"
        assert f"t5_stale_unwind_date:{stale_date}:ref={ref_day.isoformat()}:min={valid_date}" == (
            res_stale.failure_reason
        )


def test_four_way_trading_day_parity_across_2026_2027() -> None:
    """Across every day in 2026-2027 for cn/hk/us, all four entry points agree."""
    from datetime import timedelta

    from src.dalton.report_skills import load_skill_module

    repo_root = Path(__file__).resolve().parents[3]
    conventions_dir = repo_root / "plugins" / "dalton" / "skills" / "dalton-conventions"
    shared_td = load_skill_module("scripts/trading_days.py", skill_dir=conventions_dir)

    d = date(2026, 1, 1)
    end = date(2027, 12, 31)
    while d <= end:
        for market in ("cn", "hk", "us"):
            a = market_calendar.is_market_trading_day(market, d)
            b = market_calendar.is_trading_day(market, d)
            c = feeds_common.is_trading_day(market, d)
            s = shared_td.is_trading_day(market, d)
            assert a == b == c == s, f"mismatch for {market} on {d.isoformat()}: {(a, b, c, s)}"
        d += timedelta(days=1)


def test_compute_trading_day_boundary_aliases_oob_and_bogus() -> None:
    """Shared CLI helper fixes 60-day boundary, XSHE alias, OOB holiday fallback, timezone, and bogus rejection."""
    import subprocess
    import sys

    from src.dalton.report_skills import load_skill_module

    repo_root = Path(__file__).resolve().parents[3]
    conventions_dir = repo_root / "plugins" / "dalton" / "skills" / "dalton-conventions"
    shared_td = load_skill_module("scripts/trading_days.py", skill_dir=conventions_dir)

    # Near calendar horizon: still uses exchange_calendars (no premature 60-day fallback)
    assert shared_td.compute_trading_day(date(2026, 11, 2), -1, "XSHG") == (
        date(2026, 10, 30),
        "exchange_calendars",
    )
    assert shared_td.compute_trading_day(date(2027, 10, 18), -1, "XNYS") == (
        date(2027, 10, 15),
        "exchange_calendars",
    )

    # XSHE normalizes to XSHG and skips Spring Festival 2026-02-18
    xshe_res, xshe_backend = shared_td.compute_trading_day(date(2026, 2, 18), 0, "XSHE")
    assert xshe_res == date(2026, 2, 24)
    assert xshe_backend == "exchange_calendars"

    # Past published horizon: NYSE stdlib fallback still observes 2028-07-04 Independence Day
    assert shared_td.compute_trading_day(date(2028, 7, 4), 0, "XNYS") == (
        date(2028, 7, 5),
        "stdlib_nyse",
    )

    # Invalid exchange fails loud instead of silently returning weekdays
    with pytest.raises(shared_td.CalendarLookupError):
        shared_td.compute_trading_day(date(2026, 10, 28), -1, "BOGUS")

    # CLI default timezone follows normalized market; explicit --timezone wins
    script_path = conventions_dir / "scripts" / "trading_days.py"
    proc_szse = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--date",
            "2026-10-28",
            "--minus",
            "1",
            "--exchange",
            "SZSE",
            "--at",
            "08:00",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload_szse = json.loads(proc_szse.stdout)
    assert payload_szse["ok"] is True
    assert payload_szse["timezone"] == "Asia/Shanghai"
    assert payload_szse["next_run_at"].endswith("+08:00")

    proc_override = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--date",
            "2026-10-28",
            "--minus",
            "1",
            "--exchange",
            "SZSE",
            "--at",
            "08:00",
            "--timezone",
            "UTC",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload_override = json.loads(proc_override.stdout)
    assert payload_override["ok"] is True
    assert payload_override["timezone"] == "UTC"
    assert payload_override["next_run_at"].endswith("+00:00")

    proc_bogus = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--date",
            "2026-10-28",
            "--minus",
            "1",
            "--exchange",
            "BOGUS",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bogus.returncode != 0
    assert json.loads(proc_bogus.stdout)["ok"] is False


def test_isolated_sandbox_copy_of_trading_days_reads_colocated_holidays(tmp_path: Path) -> None:
    """Running trading_days.py + market_holidays.json outside the repo resolves 2027 CN Spring Festival."""
    import shutil
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[3]
    src_dir = repo_root / "plugins" / "dalton" / "skills" / "dalton-conventions" / "scripts"
    iso_dir = tmp_path / "isolated_sandbox" / "scripts"
    iso_dir.mkdir(parents=True)
    shutil.copy2(src_dir / "trading_days.py", iso_dir / "trading_days.py")
    shutil.copy2(src_dir / "market_holidays.json", iso_dir / "market_holidays.json")

    proc = subprocess.run(
        [
            sys.executable,
            str(iso_dir / "trading_days.py"),
            "--date",
            "2027-02-15",
            "--minus",
            "1",
            "--exchange",
            "XSHG",
            "--json",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["trading_date"] == "2027-02-04"


def test_holidays_symlink_dedup_and_move_quant_subprocess_fallback() -> None:
    """Verify relative symlink, old skill script deletion, single NYSE helper, and cold-process fallback."""
    import subprocess
    import sys

    from scripts.dalton.research_runtime import market_calendar as rr_cal

    repo_root = Path(__file__).resolve().parents[3]
    canonical_holidays = (
        repo_root
        / "plugins"
        / "dalton"
        / "skills"
        / "dalton-conventions"
        / "scripts"
        / "market_holidays.json"
    )
    legacy_holidays = repo_root / "scripts" / "dalton" / "monitor_feeds" / "market_holidays.json"

    assert canonical_holidays.is_file() and not canonical_holidays.is_symlink()
    assert legacy_holidays.is_symlink()
    assert legacy_holidays.resolve() == canonical_holidays.resolve()
    assert legacy_holidays.read_text(encoding="utf-8") == canonical_holidays.read_text(encoding="utf-8")
    assert market_calendar.EXTRA_HOLIDAYS_PATH == canonical_holidays

    # Old duplicate skill script is deleted; research_runtime reuses canonical us_nyse_holidays only
    old_script = (
        repo_root
        / "plugins"
        / "dalton"
        / "skills"
        / "dalton-earnings-calendar"
        / "scripts"
        / "trading_days.py"
    )
    assert not old_script.exists()
    assert rr_cal.us_nyse_holidays(2027) == market_calendar.us_nyse_holidays(2027)
    for private_name in ("_easter_sunday", "_nth_weekday", "_last_weekday", "_observed"):
        assert not hasattr(market_calendar, private_name)
        assert not hasattr(rr_cal, private_name)

    # Cold subprocess with exchange_calendars blocked: move_quant still recognizes US holidays via stdlib
    move_quant_path = (
        repo_root / "plugins" / "dalton" / "skills" / "dalton-stock-move" / "scripts" / "move_quant.py"
    )
    probe = (
        "import builtins, importlib.util; from datetime import date; "
        "import sys; sys.modules['exchange_calendars'] = None; sys.modules['pandas_market_calendars'] = None; "
        f"spec = importlib.util.spec_from_file_location('mq', {str(move_quant_path)!r}); "
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
        "assert mod._is_us_trading_day(date(2026, 11, 26)) is False; "
        "assert mod._is_us_trading_day(date(2026, 12, 25)) is False; "
        "assert mod._is_us_trading_day(date(2026, 10, 22)) is True; "
        "assert mod._previous_trading_day(date(2026, 11, 27)) == date(2026, 11, 25)"
    )
    subprocess.run([sys.executable, "-c", probe], check=True)


def test_non_mapped_exchange_xlon_falls_back_to_weekdays_without_exchange_calendars() -> None:
    """When exchange_calendars is unavailable, non-CN/HK/US exchanges like XLON fall back to weekdays."""
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[3]
    script_path = (
        repo_root / "plugins" / "dalton" / "skills" / "dalton-conventions" / "scripts" / "trading_days.py"
    )
    probe = (
        "import builtins, importlib.util; "
        "import sys; sys.modules['exchange_calendars'] = None; "
        f"spec = importlib.util.spec_from_file_location('td', {str(script_path)!r}); "
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
        "raise SystemExit(mod.main(['--date', '2026-10-28', '--minus', '1', '--exchange', 'XLON', '--json']))"
    )
    proc = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["trading_date"] == "2026-10-27"
    assert payload["calendar_backend"] == "stdlib_weekday"


def test_range_without_exchange_calendars_matches_nyse_and_rejects_cn_hk(monkeypatch) -> None:
    """Sandboxes built before the package was added still get US sessions; CN/HK stay strict."""
    import sys

    from src.dalton.report_skills import load_skill_module

    start, end = date(2025, 12, 31), date(2027, 6, 30)
    expected = market_calendar.trading_days_in_range("us", start, end)
    assert "2026-11-27" in expected and "2026-12-25" not in expected

    conventions_dir = Path(__file__).resolve().parents[3] / "plugins/dalton/skills/dalton-conventions"
    shared_td = load_skill_module("scripts/trading_days.py", skill_dir=conventions_dir)
    monkeypatch.setitem(sys.modules, "exchange_calendars", None)
    shared_td._get_exchange_calendar.cache_clear()
    assert shared_td.trading_days_in_range("us", start, end) == expected
    for market in ("cn", "hk"):
        with pytest.raises(shared_td.CalendarLookupError):
            shared_td.trading_days_in_range(market, start, end)


def test_runtime_calendar_works_without_market_protocol(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skill environments install ``exchange-calendars`` but not ``market_protocol``."""
    from scripts.dalton.research_runtime import market_calendar as runtime_calendar

    monkeypatch.setitem(sys.modules, "market_protocol", None)
    monkeypatch.setitem(sys.modules, "market_protocol.calendars", None)
    assert runtime_calendar.latest_cn_trading_day(date(2026, 10, 5)) == date(2026, 9, 30)
    assert runtime_calendar.prev_cn_trading_day(date(2026, 10, 9)) == date(2026, 10, 8)
    assert not runtime_calendar.is_hk_trading_day(date(2026, 12, 25))
