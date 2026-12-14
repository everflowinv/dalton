"""Process-wide Yahoo snapshot concurrency bound and 429 pause."""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timezone
from unittest.mock import NonCallableMagicMock, PropertyMock, create_autospec

import pandas as pd
import pytest
import yfinance as yf
from yfinance.exceptions import YFRateLimitError

from src.dalton import yfinance_throttle as yf_throttle
from src.dalton.extended_hours import enrich_yfinance_snapshot_extended_hours
from src.dalton.watchlist import metrics as watchlist_metrics
from src.data_client.yfinance import data_source as yf_ds
from src.data_client.yfinance.data_source import YFinanceDataSource


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
    fake_clock = _FakeClock()
    monkeypatch.setattr(
        yf_throttle,
        "_throttle",
        yf_throttle.YFinanceThrottle(clock=fake_clock),
    )
    return fake_clock


def _make_ok_ticker(price: float = 150.0) -> yf.Ticker:
    ticker = create_autospec(yf.Ticker, instance=True)
    days = pd.DatetimeIndex(
        [
            pd.Timestamp("2026-10-20", tz="UTC"),
            pd.Timestamp("2026-10-21", tz="UTC"),
        ]
    )
    frame = pd.DataFrame(
        {
            "Open": [price - 1.0, price],
            "High": [price, price + 1.0],
            "Low": [price - 2.0, price - 1.0],
            "Close": [price - 0.5, price],
            "Volume": [1_000_000, 1_200_000],
        },
        index=days,
    )
    ticker.history.return_value = frame
    ticker.history_metadata = {
        "regularMarketPrice": price,
        "chartPreviousClose": price - 0.5,
        "regularMarketTime": 1792612800,
        "exchangeTimezoneName": "America/New_York",
        "instrumentType": "EQUITY",
    }
    return ticker


@pytest.mark.asyncio
async def test_concurrent_get_snapshots_calls_never_exceed_shared_limit(
    monkeypatch: pytest.MonkeyPatch,
    clock: _FakeClock,
):
    limit = yf_throttle.MAX_SNAPSHOT_SYMBOL_CONCURRENCY
    assert limit == 12
    assert watchlist_metrics.MAX_SNAPSHOT_SYMBOL_CONCURRENCY is limit

    lock = threading.Lock()
    in_flight = 0
    peak_in_flight = 0
    wave_barrier = threading.Barrier(limit, timeout=5.0)
    first_wave_remaining = limit

    def _fake_fetch(sym: str) -> dict[str, object]:
        nonlocal in_flight, peak_in_flight, first_wave_remaining
        with lock:
            in_flight += 1
            if in_flight > peak_in_flight:
                peak_in_flight = in_flight
            join_wave = first_wave_remaining > 0
            if join_wave:
                first_wave_remaining -= 1
        try:
            if join_wave:
                wave_barrier.wait()
            return {"symbol": sym, "price": 100.0}
        finally:
            with lock:
                in_flight -= 1

    monkeypatch.setattr(
        yf_ds,
        "_fetch_single_snapshot",
        create_autospec(yf_ds._fetch_single_snapshot, side_effect=_fake_fetch),
    )

    batch_a = [f"A{i}" for i in range(limit + 8)]
    batch_b = [f"B{i}" for i in range(limit + 8)]
    res_a, res_b = await asyncio.gather(
        YFinanceDataSource().get_snapshots(batch_a),
        YFinanceDataSource().get_snapshots(batch_b),
    )

    assert peak_in_flight == limit
    assert [r["symbol"] for r in res_a] == batch_a
    assert [r["symbol"] for r in res_b] == batch_b


@pytest.mark.asyncio
async def test_rate_limit_pauses_batch_and_charts_logs_once_and_expires_after_60s(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    fake_clock = _FakeClock(start=1000.0)
    monkeypatch.setattr(
        yf_throttle,
        "_throttle",
        yf_throttle.YFinanceThrottle(max_concurrency=1, clock=fake_clock),
    )

    seen: list[str] = []

    def _build_ticker(sym: str) -> yf.Ticker:
        seen.append(sym)
        if sym == "S1":
            ticker = create_autospec(yf.Ticker, instance=True)
            ticker.history.side_effect = YFRateLimitError()
            return ticker
        return _make_ok_ticker()

    monkeypatch.setattr(
        yf_ds,
        "yahoo_ticker",
        create_autospec(yf_ds.yahoo_ticker, side_effect=_build_ticker),
    )

    with caplog.at_level(logging.WARNING):
        snaps = await YFinanceDataSource().get_snapshots(["S0", "S1", "S2", "S3"])

    assert [s["symbol"] for s in snaps] == ["S0"]
    assert seen == ["S0", "S1"]
    assert yf_throttle.is_rate_limited() is True

    rate_limit_warnings = [
        r for r in caplog.records if "yfinance.rate_limited" in r.getMessage()
    ]
    failed_warnings = [
        r for r in caplog.records if "yfinance.snapshot.failed" in r.getMessage()
    ]
    assert len(rate_limit_warnings) == 1
    assert failed_warnings == []

    # Still paused just before 60 s: snapshots, daily, and intraday skip Yahoo.
    fake_clock.advance(59.9)
    assert await YFinanceDataSource().get_snapshots(["S4"]) == []
    assert await YFinanceDataSource().get_daily("AAPL") == []
    assert await YFinanceDataSource().get_intraday("AAPL", "5min") == []
    assert seen == ["S0", "S1"]

    # At 60 s the pause expires and Yahoo is queried again.
    fake_clock.advance(0.1)
    assert yf_throttle.is_rate_limited() is False
    recovered_snaps = await YFinanceDataSource().get_snapshots(["S5"])
    recovered_daily = await YFinanceDataSource().get_daily("AAPL")
    assert [s["symbol"] for s in recovered_snaps] == ["S5"]
    assert len(recovered_daily) == 2
    assert seen == ["S0", "S1", "S5", "AAPL"]


def test_wrapped_rate_limit_error_trips_pause_once_and_non_rate_limit_does_not(
    clock: _FakeClock,
    caplog: pytest.LogCaptureFixture,
):
    assert yf_throttle.note_rate_limit(RuntimeError("Too Many Requests")) is False
    assert yf_throttle.is_rate_limited() is False

    try:
        raise RuntimeError("wrapped") from YFRateLimitError()
    except RuntimeError as wrapped:
        with caplog.at_level(logging.WARNING):
            assert yf_throttle.note_rate_limit(wrapped) is True
            assert yf_throttle.note_rate_limit(YFRateLimitError()) is True

    assert yf_throttle.is_rate_limited() is True
    rate_limit_warnings = [
        r for r in caplog.records if "yfinance.rate_limited" in r.getMessage()
    ]
    assert len(rate_limit_warnings) == 1


def test_extended_hours_skips_ticker_info_while_paused(clock: _FakeClock):
    # 2026-10-21 16:00 ET = 1792612800; 2026-10-22 08:04 ET = 1792670640 (pre-market).
    pre_now = datetime.fromtimestamp(1792670640, tz=timezone.utc)
    base_snap = {
        "symbol": "GOOG",
        "price": 330.95,
        "previous_close": 336.40,
        "change": -5.45,
        "change_percent": -1.6201,
        "as_of": 1792612800 * 1000,
        "regular_only": True,
    }

    ticker = create_autospec(yf.Ticker, instance=True)
    info_prop = PropertyMock(
        return_value={
            "marketState": "PRE",
            "preMarketPrice": 328.50,
            "preMarketTime": 1792670640,
        }
    )
    object.__dict__["__class__"].__set__(
        ticker,
        type("_TickerInstanceMock", (NonCallableMagicMock,), {"info": info_prop}),
    )

    assert yf_throttle.note_rate_limit(YFRateLimitError()) is True
    paused_snap = enrich_yfinance_snapshot_extended_hours(
        base_snap, "GOOG", ticker, now=pre_now
    )
    assert info_prop.call_count == 0
    assert paused_snap["regular_only"] is True

    clock.advance(60.0)
    resumed_snap = enrich_yfinance_snapshot_extended_hours(
        base_snap, "GOOG", ticker, now=pre_now
    )
    assert info_prop.call_count == 1
    assert resumed_snap["regular_only"] is False
    assert resumed_snap["last_trade_price"] == 328.50
