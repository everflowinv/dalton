"""Process-wide Yahoo snapshot concurrency bound via shared ThreadPoolExecutor."""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import create_autospec

import pytest

from src.dalton import yfinance_throttle as yf_throttle
from src.dalton.watchlist import metrics as watchlist_metrics
from src.data_client.yfinance import data_source as yf_ds
from src.data_client.yfinance.data_source import YFinanceDataSource


@pytest.mark.asyncio
async def test_concurrent_get_snapshots_calls_never_exceed_shared_limit(
    monkeypatch: pytest.MonkeyPatch,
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
async def test_cancelled_await_does_not_allow_13th_concurrent_fetch(
    monkeypatch: pytest.MonkeyPatch,
):
    limit = yf_throttle.MAX_SNAPSHOT_SYMBOL_CONCURRENCY
    lock = threading.Lock()
    in_flight = 0
    peak_in_flight = 0
    all_busy = threading.Event()
    release = threading.Event()
    extra_started = threading.Event()

    def _fake_fetch(sym: str) -> dict[str, object]:
        nonlocal in_flight, peak_in_flight
        with lock:
            in_flight += 1
            if in_flight > peak_in_flight:
                peak_in_flight = in_flight
            if in_flight == limit:
                all_busy.set()
        try:
            if sym == "EXTRA":
                extra_started.set()
            else:
                assert release.wait(timeout=5.0)
            return {"symbol": sym, "price": 100.0}
        finally:
            with lock:
                in_flight -= 1

    monkeypatch.setattr(
        yf_ds,
        "_fetch_single_snapshot",
        create_autospec(yf_ds._fetch_single_snapshot, side_effect=_fake_fetch),
    )

    first_task = asyncio.create_task(
        YFinanceDataSource().get_snapshots([f"S{i}" for i in range(limit)])
    )
    extra_task: asyncio.Task[list[dict[str, object]]] | None = None
    try:
        while not all_busy.is_set():
            await asyncio.sleep(0.005)

        first_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first_task

        extra_task = asyncio.create_task(YFinanceDataSource().get_snapshots(["EXTRA"]))
        # Give the event loop and executor a chance to schedule EXTRA if a slot were free.
        assert not await asyncio.to_thread(extra_started.wait, 0.05)
        assert extra_started.is_set() is False
        assert in_flight == limit
    finally:
        release.set()

    assert extra_task is not None
    result = await extra_task
    assert [r["symbol"] for r in result] == ["EXTRA"]
    assert peak_in_flight == limit
