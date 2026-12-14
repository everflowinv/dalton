"""Process-wide Yahoo snapshot concurrency bound and 429 pause."""

from __future__ import annotations

import asyncio
import logging
import threading
from unittest.mock import create_autospec

import pandas as pd
import pytest
import yfinance as yf
from yfinance.exceptions import YFRateLimitError

from src.dalton import yfinance_throttle as yf_throttle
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


def test_reuses_watchlist_metrics_snapshot_concurrency_constant():
    assert yf_throttle.MAX_SNAPSHOT_SYMBOL_CONCURRENCY == 12
    assert (
        watchlist_metrics.MAX_SNAPSHOT_SYMBOL_CONCURRENCY
        is yf_throttle.MAX_SNAPSHOT_SYMBOL_CONCURRENCY
    )
    assert yf_throttle.RATE_LIMIT_PAUSE_SECONDS == 60.0


@pytest.mark.asyncio
async def test_concurrent_get_snapshots_calls_never_exceed_shared_limit(
    monkeypatch: pytest.MonkeyPatch,
    clock: _FakeClock,
):
    limit = yf_throttle.MAX_SNAPSHOT_SYMBOL_CONCURRENCY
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
async def test_429_stops_remaining_batch_logs_once_and_expires_on_clock(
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
        snaps = await YFinanceDataSource().get_snapshots(["S0", "S1", "S2", "S3", "S4"])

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
    assert await YFinanceDataSource().get_snapshots(["S5", "S6"]) == []
    assert await YFinanceDataSource().get_daily("AAPL") == []
    assert await YFinanceDataSource().get_intraday("AAPL", "5min") == []
    assert seen == ["S0", "S1"]

    # At 60 s the pause expires and Yahoo is queried again.
    fake_clock.advance(0.1)
    assert yf_throttle.is_rate_limited() is False
    recovered_snaps = await YFinanceDataSource().get_snapshots(["S7"])
    recovered_daily = await YFinanceDataSource().get_daily("AAPL")
    assert [s["symbol"] for s in recovered_snaps] == ["S7"]
    assert len(recovered_daily) == 2
    assert seen == ["S0", "S1", "S7", "AAPL"]


@pytest.mark.asyncio
async def test_multiple_concurrent_429s_log_only_one_warning_and_skip_queued(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    fake_clock = _FakeClock(start=2000.0)
    wave_size = 4
    monkeypatch.setattr(
        yf_throttle,
        "_throttle",
        yf_throttle.YFinanceThrottle(max_concurrency=wave_size, clock=fake_clock),
    )

    barrier = threading.Barrier(wave_size, timeout=5.0)
    seen: list[str] = []
    seen_lock = threading.Lock()

    def _build_ticker(sym: str) -> yf.Ticker:
        with seen_lock:
            seen.append(sym)
        ticker = create_autospec(yf.Ticker, instance=True)

        def _rate_limited_history(**_kwargs):
            barrier.wait()
            raise YFRateLimitError()

        ticker.history.side_effect = _rate_limited_history
        return ticker

    monkeypatch.setattr(
        yf_ds,
        "yahoo_ticker",
        create_autospec(yf_ds.yahoo_ticker, side_effect=_build_ticker),
    )

    symbols = [f"T{i}" for i in range(10)]
    with caplog.at_level(logging.WARNING):
        snaps = await YFinanceDataSource().get_snapshots(symbols)

    assert snaps == []
    assert len(seen) == wave_size
    rate_limit_warnings = [
        r for r in caplog.records if "yfinance.rate_limited" in r.getMessage()
    ]
    failed_warnings = [
        r for r in caplog.records if "yfinance.snapshot.failed" in r.getMessage()
    ]
    assert len(rate_limit_warnings) == 1
    assert failed_warnings == []


@pytest.mark.asyncio
async def test_logged_too_many_requests_starts_pause_and_stops_batch(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    fake_clock = _FakeClock(start=3000.0)
    monkeypatch.setattr(
        yf_throttle,
        "_throttle",
        yf_throttle.YFinanceThrottle(max_concurrency=1, clock=fake_clock),
    )

    seen: list[str] = []

    def _build_ticker(sym: str) -> yf.Ticker:
        seen.append(sym)
        ticker = create_autospec(yf.Ticker, instance=True)

        def _swallowed_429(**_kwargs):
            logging.getLogger("yfinance").error("HTTP Error 429: Too Many Requests")
            return pd.DataFrame()

        ticker.history.side_effect = _swallowed_429
        ticker.history_metadata = {}
        return ticker

    monkeypatch.setattr(
        yf_ds,
        "yahoo_ticker",
        create_autospec(yf_ds.yahoo_ticker, side_effect=_build_ticker),
    )

    with caplog.at_level(logging.WARNING):
        snaps = await YFinanceDataSource().get_snapshots(["M0", "M1", "M2"])

    assert snaps == []
    assert seen == ["M0"]
    assert yf_throttle.is_rate_limited() is True
    rate_limit_warnings = [
        r for r in caplog.records if "yfinance.rate_limited" in r.getMessage()
    ]
    no_chart_warnings = [
        r for r in caplog.records if "yfinance.snapshot.no_chart" in r.getMessage()
    ]
    assert len(rate_limit_warnings) == 1
    assert no_chart_warnings == []

    fake_clock.advance(60.0)
    assert yf_throttle.is_rate_limited() is False


@pytest.mark.asyncio
async def test_history_429_pauses_charts_and_snapshots_until_expiry(
    monkeypatch: pytest.MonkeyPatch,
    clock: _FakeClock,
    caplog: pytest.LogCaptureFixture,
):
    seen: list[str] = []

    def _build_ticker(sym: str) -> yf.Ticker:
        seen.append(sym)
        if len(seen) == 1:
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
        assert await YFinanceDataSource().get_daily("AAPL") == []
        assert await YFinanceDataSource().get_intraday("AAPL", "5min") == []
        assert await YFinanceDataSource().get_snapshots(["MSFT"]) == []

    assert seen == ["AAPL"]
    rate_limit_warnings = [
        r for r in caplog.records if "yfinance.rate_limited" in r.getMessage()
    ]
    assert len(rate_limit_warnings) == 1

    clock.advance(60.0)
    bars = await YFinanceDataSource().get_daily("AAPL")
    assert len(bars) == 2
    assert seen == ["AAPL", "AAPL"]


@pytest.mark.asyncio
async def test_non_rate_limit_error_does_not_pause(
    monkeypatch: pytest.MonkeyPatch,
    clock: _FakeClock,
    caplog: pytest.LogCaptureFixture,
):
    seen: list[str] = []

    def _build_ticker(sym: str) -> yf.Ticker:
        seen.append(sym)
        if sym == "BAD":
            ticker = create_autospec(yf.Ticker, instance=True)
            ticker.history.side_effect = RuntimeError("temporary parse failure")
            return ticker
        return _make_ok_ticker()

    monkeypatch.setattr(
        yf_ds,
        "yahoo_ticker",
        create_autospec(yf_ds.yahoo_ticker, side_effect=_build_ticker),
    )

    with caplog.at_level(logging.WARNING):
        snaps = await YFinanceDataSource().get_snapshots(["BAD", "GOOD"])

    assert yf_throttle.is_rate_limited() is False
    assert [s["symbol"] for s in snaps] == ["GOOD"]
    assert set(seen) == {"BAD", "GOOD"}
    assert any("yfinance.snapshot.failed" in r.getMessage() for r in caplog.records)
