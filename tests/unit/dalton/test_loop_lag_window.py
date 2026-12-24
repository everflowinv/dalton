"""Unit tests for EventLoopLagMonitor 1.5s stall stack capture and sliding window."""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

from src.dalton.observability import loop_lag_window
from src.dalton.observability.loop_lag_window import (
    STALL_THRESHOLD_ENV,
    LoopLagRingWindow,
    heap_settle_window,
    resolve_stall_threshold_s,
    stall_note,
)
from src.observability.heavy_tasks import heavy_task
from src.observability.loop_lag import (
    _STALL_THRESHOLD_S,
    _WARN_THRESHOLD_MS,
    EventLoopLagMonitor,
)


def test_default_thresholds_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _STALL_THRESHOLD_S == 1.5
    assert _WARN_THRESHOLD_MS == 300.0

    monkeypatch.delenv(STALL_THRESHOLD_ENV, raising=False)
    assert resolve_stall_threshold_s(None, _STALL_THRESHOLD_S) == 1.5

    monkeypatch.setenv(STALL_THRESHOLD_ENV, "5.0")
    assert resolve_stall_threshold_s(None, _STALL_THRESHOLD_S) == 5.0
    # Explicit constructor argument still wins over env.
    assert resolve_stall_threshold_s(0.2, _STALL_THRESHOLD_S) == 0.2

    monkeypatch.setenv(STALL_THRESHOLD_ENV, "not-a-number")
    assert resolve_stall_threshold_s(None, _STALL_THRESHOLD_S) == 1.5


def test_ring_window_5s_60s_and_over_300ms_counts() -> None:
    win = LoopLagRingWindow()
    t0 = 1000.0
    # Outside 60s window -> ignored
    win.record(999.0, now=t0 - 65.0)
    # Inside 60s window, outside 5s window
    win.record(420.0, now=t0 - 30.0)
    win.record(310.0, now=t0 - 10.0)
    win.record(50.0, now=t0 - 8.0)
    # Inside 5s window
    win.record(180.0, now=t0 - 2.0)
    win.record(350.0, now=t0 - 0.5)

    snap = win.snapshot(last_heartbeat=t0 - 0.25, now=t0)
    assert snap["max_5s_ms"] == pytest.approx(350.0, abs=0.1)
    assert snap["max_60s_ms"] == pytest.approx(420.0, abs=0.1)
    assert snap["over_300ms_count_60s"] == 3
    assert snap["last_heartbeat_age_ms"] == pytest.approx(250.0, abs=0.1)


@pytest.mark.asyncio
async def test_default_1_5s_stall_captures_stack_and_main_process_heavy_task(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Blocking the event loop past the default 1.5s threshold triggers stack capture
    and prints the main-process heavy_task tag in the watchdog warning."""
    monkeypatch.delenv(STALL_THRESHOLD_ENV, raising=False)
    monkeypatch.delenv("LOOP_LAG_WATCHDOG_ENABLED", raising=False)
    monitor = EventLoopLagMonitor(stall_cooldown_s=60.0, interval_s=0.05)

    with caplog.at_level(logging.WARNING, logger="src.observability.loop_lag"):
        monitor.start()
        try:
            await asyncio.sleep(0.06)
            with heavy_task("redis.cache.serialize"):
                # Keep blocking the event loop (sync sleep slices) until the watchdog
                # thread finishes capturing stacks and emits the warning carrying our
                # heavy_task tag AND lag exceeds 1.5s.
                stall_start = time.monotonic()
                deadline = stall_start + 5.0
                while time.monotonic() < deadline:
                    elapsed = time.monotonic() - stall_start
                    captured = any(
                        r.levelno == logging.WARNING
                        and "heartbeat stalled" in r.getMessage()
                        and "redis.cache.serialize" in r.getMessage()
                        for r in list(caplog.records)
                    )
                    if captured and elapsed >= 1.65:
                        break
                    time.sleep(0.05)
            settle_deadline = time.monotonic() + 1.5
            snap = monitor.snapshot_recent_lag()
            while time.monotonic() < settle_deadline and (
                snap["over_300ms_count_60s"] < 1 or snap["max_5s_ms"] < 1500.0
            ):
                await asyncio.sleep(0.02)
                snap = monitor.snapshot_recent_lag()
        finally:
            await monitor.stop()

    stall_warnings = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "heartbeat stalled" in r.getMessage()
    ]
    assert len(stall_warnings) == 1
    msg = stall_warnings[0]
    assert "(threshold 1.50 s)" in msg
    assert "heavy compute in flight:" in msg
    assert "redis.cache.serialize" in msg
    assert snap["max_5s_ms"] >= 1500.0
    assert snap["over_300ms_count_60s"] >= 1


def test_heap_settle_overlap_case_a_blocks_before_short_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(a) Expected wake 0.50s, blocked by sync work, settle 2.10–2.20s, wake 2.21s:
    only 100ms is deducted and residual 1610ms enters max_5s_ms / max_60s_ms."""
    monkeypatch.setattr(loop_lag_window, "_settle_windows", ((2.10, 2.20),))
    win = LoopLagRingWindow()
    deducted = win.record(1710.0, expected_wake=0.50, actual_wake=2.21)
    assert deducted == pytest.approx(100.0, abs=0.1)

    snap = win.snapshot(last_heartbeat=2.21, now=2.50)
    assert snap["max_5s_ms"] == pytest.approx(1610.0, abs=0.1)
    assert snap["max_60s_ms"] == pytest.approx(1610.0, abs=0.1)
    assert snap["over_300ms_count_60s"] == 1
    assert snap["settle_pause_ms"] == pytest.approx(100.0, abs=0.1)


def test_heap_settle_overlap_case_b_long_settle_then_550ms_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(b) Settle 0.40–2.40s followed by a 550ms callback (wake 2.95s, expected 0.50s):
    1900ms is deducted and only 550ms remains, well below the 1500ms P2 threshold."""
    monkeypatch.setattr(loop_lag_window, "_settle_windows", ((0.40, 2.40),))
    win = LoopLagRingWindow()
    deducted = win.record(2450.0, expected_wake=0.50, actual_wake=2.95)
    assert deducted == pytest.approx(1900.0, abs=0.1)

    snap = win.snapshot(last_heartbeat=2.95, now=3.00)
    assert snap["max_5s_ms"] == pytest.approx(550.0, abs=0.1)
    assert snap["max_60s_ms"] == pytest.approx(550.0, abs=0.1)
    assert snap["max_5s_ms"] < 1500.0
    assert snap["over_300ms_count_60s"] == 1
    assert snap["settle_pause_ms"] == pytest.approx(1900.0, abs=0.1)


def test_heap_settle_heartbeat_age_deducts_only_overlap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Heartbeat age subtracts only the settle overlap instead of resetting to 0."""
    monkeypatch.setattr(loop_lag_window, "_settle_windows", ((10.2, 11.2),))
    win = LoopLagRingWindow()
    # Raw age = 12.0 - 10.0 = 2000ms; overlap with [10.2, 11.2] = 1000ms -> 1000ms remains.
    snap = win.snapshot(last_heartbeat=10.0, now=12.0)
    assert snap["last_heartbeat_age_ms"] == pytest.approx(1000.0, abs=0.1)
    assert snap["settle_pause_ms"] == pytest.approx(1000.0, abs=0.1)

    # Overlapping settle windows are merged so overlap is not double-deducted.
    monkeypatch.setattr(loop_lag_window, "_settle_windows", ((10.2, 11.0), (10.5, 11.2)))
    snap_merged = win.snapshot(last_heartbeat=10.0, now=12.0)
    assert snap_merged["last_heartbeat_age_ms"] == pytest.approx(1000.0, abs=0.1)
    assert snap_merged["settle_pause_ms"] == pytest.approx(1000.0, abs=0.1)


def test_heap_settle_window_context_manager_closes_on_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(loop_lag_window, "_settle_windows", ())
    with pytest.raises(RuntimeError, match="boom"):
        with heap_settle_window():
            assert len(loop_lag_window._settle_windows) == 1
            assert loop_lag_window._settle_windows[0][1] is None
            raise RuntimeError("boom")
    assert len(loop_lag_window._settle_windows) == 1
    start, end = loop_lag_window._settle_windows[0]
    assert end is not None and end >= start


def test_stall_note_variants() -> None:
    assert stall_note(
        500.0, stall_threshold_s=1.5, watchdog_enabled=False
    ) == "；看门狗未启用，未采集栈"
    assert stall_note(
        500.0, stall_threshold_s=1.5, watchdog_enabled=True
    ) == "；低于栈阈值 1.5 s，未采集"
    assert stall_note(
        2000.0, stall_threshold_s=1.5, watchdog_enabled=True
    ) == "；达到栈阈值，全线程栈由看门狗线程另行输出"
    assert stall_note(
        500.0, stall_threshold_s=1.5, watchdog_enabled=True, settle_ms=350.0
    ) == "；内存整理；低于栈阈值 1.5 s，未采集"


@pytest.mark.asyncio
async def test_loop_lag_log_marks_heap_settle_pause(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """EventLoopLagMonitor still logs stalled warnings during heap settle, annotated with 内存整理."""
    monkeypatch.setattr(loop_lag_window, "_settle_windows", ())
    monitor = EventLoopLagMonitor(stall_cooldown_s=60.0, interval_s=0.05)
    try:
        with caplog.at_level(logging.WARNING, logger="src.observability.loop_lag"):
            monitor.start()
            await asyncio.sleep(0.06)
            with heap_settle_window():
                time.sleep(0.4)
            await asyncio.sleep(0.1)
            snap = monitor.snapshot_recent_lag()
    finally:
        await monitor.stop()

    stalled_msgs = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "[loop-lag] event loop stalled" in r.getMessage()
    ]
    assert len(stalled_msgs) == 1
    assert "内存整理" in stalled_msgs[0]
    assert snap["max_5s_ms"] < 300.0
    assert snap["max_60s_ms"] < 300.0
    assert snap["over_300ms_count_60s"] == 0
    assert snap["settle_pause_ms"] >= 300.0


def test_gc_callback_register_idempotent_and_unregister() -> None:
    import gc

    cb = loop_lag_window._gc_callback
    loop_lag_window.unregister_gc_callback()
    assert cb not in gc.callbacks
    try:
        loop_lag_window.register_gc_callback()
        loop_lag_window.register_gc_callback()
        assert gc.callbacks.count(cb) == 1
    finally:
        loop_lag_window.unregister_gc_callback()
    assert cb not in gc.callbacks


def test_gc_callback_records_generation_and_excludes_settle_overlap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(loop_lag_window, "_settle_windows", ())
    monkeypatch.setattr(loop_lag_window, "_gc_windows", ())
    monkeypatch.setattr(loop_lag_window, "_gc_in_flight", None)

    from types import SimpleNamespace

    now_val = [10.0]
    monkeypatch.setattr(
        loop_lag_window,
        "time",
        SimpleNamespace(monotonic=lambda: now_val[0]),
    )
    loop_lag_window._gc_callback("start", {"generation": 2})
    assert loop_lag_window._gc_in_flight == (10.0, 2)
    now_val[0] = 10.35
    loop_lag_window._gc_callback("stop", {"generation": 2})
    assert loop_lag_window._gc_in_flight is None
    assert loop_lag_window._gc_windows == ((10.0, 10.35, 2),)

    # A short pass is not kept, so many of them cannot push out the long one
    loop_lag_window._gc_callback("start", {"generation": 0})
    now_val[0] = 10.351
    loop_lag_window._gc_callback("stop", {"generation": 0})
    assert loop_lag_window._gc_windows == ((10.0, 10.35, 2),)

    # Malformed info must never raise
    loop_lag_window._gc_callback("start", None)  # type: ignore[arg-type]

    # Pure GC pause (no settle overlap)
    win = LoopLagRingWindow()
    settle_ms = win.record(400.0, expected_wake=9.9, actual_wake=10.4)
    assert settle_ms == 0.0
    assert win.last_gc_ms == pytest.approx(350.0, abs=0.1)
    assert (
        stall_note(
            400.0,
            stall_threshold_s=1.5,
            watchdog_enabled=True,
            settle_ms=settle_ms,
            gc_ms=win.last_gc_ms,
        )
        == "；对象回收 350 ms；低于栈阈值 1.5 s，未采集"
    )

    # Settle covers [10.0, 10.2]; overlapping 200 ms must not be double-counted.
    monkeypatch.setattr(loop_lag_window, "_settle_windows", ((10.0, 10.2),))
    settle_ms2 = win.record(400.0, expected_wake=9.9, actual_wake=10.4)
    assert settle_ms2 == pytest.approx(200.0, abs=0.1)
    assert win.last_gc_ms == pytest.approx(150.0, abs=0.1)
    assert (
        stall_note(
            400.0,
            stall_threshold_s=1.5,
            watchdog_enabled=True,
            settle_ms=settle_ms2,
            gc_ms=win.last_gc_ms,
        )
        == "；内存整理；对象回收 150 ms；低于栈阈值 1.5 s，未采集"
    )

    # Settle fully covers GC -> no 对象回收 suffix at all.
    monkeypatch.setattr(loop_lag_window, "_settle_windows", ((9.95, 10.4),))
    settle_ms3 = win.record(400.0, expected_wake=9.9, actual_wake=10.4)
    assert settle_ms3 == pytest.approx(400.0, abs=0.1)
    assert win.last_gc_ms == 0.0
    assert "对象回收" not in stall_note(
        400.0,
        stall_threshold_s=1.5,
        watchdog_enabled=True,
        settle_ms=settle_ms3,
        gc_ms=win.last_gc_ms,
    )


@pytest.mark.asyncio
async def test_monitor_start_stop_manages_gc_callback() -> None:
    import gc

    cb = loop_lag_window._gc_callback
    loop_lag_window.unregister_gc_callback()
    monitor = EventLoopLagMonitor(stall_cooldown_s=60.0, interval_s=0.05)
    try:
        monitor.start()
        monitor.start()
        assert gc.callbacks.count(cb) == 1
    finally:
        await monitor.stop()
    assert cb not in gc.callbacks

