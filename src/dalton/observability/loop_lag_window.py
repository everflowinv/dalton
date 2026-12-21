"""Lock-free sliding window and threshold helpers for ``EventLoopLagMonitor``.

Diagnostics-only per-worker context (never consulted by request paths for business
state). Provides O(1) append and read-only snapshots of 5s / 60s event-loop lag
windows alongside dynamic ``LOOP_LAG_STALL_THRESHOLD_S`` override resolution.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
import os
import time
from typing import Any

STALL_THRESHOLD_ENV = "LOOP_LAG_STALL_THRESHOLD_S"
OVER_THRESHOLD_MS = 300.0
_WINDOW_SHORT_S = 5.0
_WINDOW_LONG_S = 60.0
_MAX_SETTLE_WINDOWS = 64

# Per-worker diagnostics-only state: immutable tuple of (start_monotonic,
# end_monotonic_or_none) for recent heap_settle passes. Replaced atomically so
# snapshot/watchdog reads from other threads stay consistent without a lock.
_settle_windows: tuple[tuple[float, float | None], ...] = ()


@contextmanager
def heap_settle_window() -> Iterator[None]:
    """Record the real monotonic ``[start, end]`` interval of a ``heap_settle`` GC pass."""
    global _settle_windows
    start = time.monotonic()
    cutoff = start - _WINDOW_LONG_S
    kept = tuple(w for w in _settle_windows if w[1] is None or w[1] >= cutoff)
    entry: tuple[float, float | None] = (start, None)
    _settle_windows = (*kept, entry)[-_MAX_SETTLE_WINDOWS:]
    try:
        yield
    finally:
        end = time.monotonic()
        cutoff = end - _WINDOW_LONG_S
        updated = list(_settle_windows)
        for i in range(len(updated) - 1, -1, -1):
            if updated[i] is entry:
                updated[i] = (start, end)
                break
        _settle_windows = tuple(
            w for w in updated if w[1] is None or w[1] >= cutoff
        )[-_MAX_SETTLE_WINDOWS:]


def settle_overlap_s(interval_start: float, interval_end: float) -> float:
    """Return total seconds within ``[interval_start, interval_end]`` covered by settle windows."""
    start = float(interval_start)
    end = float(interval_end)
    if end <= start:
        return 0.0
    windows = _settle_windows
    if not windows:
        return 0.0
    clipped: list[tuple[float, float]] = []
    for ws, we in windows:
        eff_end = end if we is None else we
        lo = start if ws < start else ws
        hi = end if eff_end > end else eff_end
        if hi > lo:
            clipped.append((lo, hi))
    if not clipped:
        return 0.0
    if len(clipped) == 1:
        return clipped[0][1] - clipped[0][0]
    clipped.sort()
    total = 0.0
    cur_lo, cur_hi = clipped[0]
    for lo, hi in clipped[1:]:
        if lo <= cur_hi:
            if hi > cur_hi:
                cur_hi = hi
        else:
            total += cur_hi - cur_lo
            cur_lo, cur_hi = lo, hi
    total += cur_hi - cur_lo
    return total


def stall_note(
    lag_ms: float,
    *,
    stall_threshold_s: float,
    watchdog_enabled: bool,
    settle_ms: float = 0.0,
) -> str:
    """Return the stall warning suffix explaining stack capture and heap-settle overlap."""
    if not watchdog_enabled:
        note = "；看门狗未启用，未采集栈"
    elif lag_ms < stall_threshold_s * 1000.0:
        note = f"；低于栈阈值 {stall_threshold_s:.1f} s，未采集"
    else:
        note = "；达到栈阈值，全线程栈由看门狗线程另行输出"
    if settle_ms > 0.0:
        note = "；内存整理" + note
    return note


def resolve_stall_threshold_s(
    explicit: float | None,
    default_s: float = 1.5,
) -> float:
    """Return effective stall-stack threshold in seconds.

    Priority: explicit constructor override > valid positive
    ``LOOP_LAG_STALL_THRESHOLD_S`` env var > ``default_s``.
    """
    if explicit is not None:
        return float(explicit)
    raw = os.environ.get(STALL_THRESHOLD_ENV, "").strip()
    if raw:
        try:
            parsed = float(raw)
            if parsed > 0.0:
                return parsed
        except ValueError:
            pass
    return float(default_s)


class LoopLagRingWindow:
    """Lock-free bounded ring buffer storing residual lag and settle pause samples."""

    def __init__(self, *, maxlen: int = 4096) -> None:
        cap = max(16, int(maxlen))
        self._samples: deque[tuple[float, float]] = deque(maxlen=cap)
        self._settle_samples: deque[tuple[float, float]] = deque(maxlen=cap)

    def record(
        self,
        lag_ms: float,
        *,
        expected_wake: float | None = None,
        actual_wake: float | None = None,
        now: float | None = None,
    ) -> float:
        """Append one lag sample, deducting overlap with ``heap_settle`` windows.

        Returns the deducted settle pause in milliseconds (0.0 when no overlap).
        """
        ts = (
            float(actual_wake)
            if actual_wake is not None
            else (time.monotonic() if now is None else float(now))
        )
        raw_ms = max(0.0, float(lag_ms))
        if expected_wake is not None:
            overlap_ms = settle_overlap_s(float(expected_wake), ts) * 1000.0
            settle_ms = min(raw_ms, overlap_ms)
            residual_ms = max(0.0, raw_ms - settle_ms)
        else:
            settle_ms = 0.0
            residual_ms = raw_ms
        if settle_ms > 0.0:
            self._settle_samples.append((ts, settle_ms))
        self._samples.append((ts, residual_ms))
        return settle_ms

    def snapshot(
        self,
        last_heartbeat: float,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.monotonic() if now is None else float(now)
        cutoff_5s = ts - _WINDOW_SHORT_S
        cutoff_60s = ts - _WINDOW_LONG_S
        max_5s = 0.0
        max_60s = 0.0
        over_300ms_60s = 0
        settle_pause_ms = 0.0
        # Snapshot tuple copy without locking (deque iteration/copy is atomic in CPython
        # and tolerates concurrent single-writer append).
        for sample_ts, lag_ms in tuple(self._samples):
            if sample_ts < cutoff_60s:
                continue
            if lag_ms > max_60s:
                max_60s = lag_ms
            if lag_ms >= OVER_THRESHOLD_MS:
                over_300ms_60s += 1
            if sample_ts >= cutoff_5s and lag_ms > max_5s:
                max_5s = lag_ms
        for sample_ts, lag_ms in tuple(self._settle_samples):
            if sample_ts < cutoff_60s:
                continue
            if lag_ms > settle_pause_ms:
                settle_pause_ms = lag_ms
        hb_ts = float(last_heartbeat) if last_heartbeat and last_heartbeat > 0.0 else 0.0
        raw_hb_age_ms = max(0.0, (ts - hb_ts) * 1000.0) if hb_ts > 0.0 else 0.0
        if raw_hb_age_ms > 0.0:
            hb_settle_ms = min(raw_hb_age_ms, settle_overlap_s(hb_ts, ts) * 1000.0)
            hb_age_ms = max(0.0, raw_hb_age_ms - hb_settle_ms)
            if hb_settle_ms > settle_pause_ms:
                settle_pause_ms = hb_settle_ms
        else:
            hb_age_ms = 0.0
        return {
            "max_5s_ms": round(max_5s, 2),
            "max_60s_ms": round(max_60s, 2),
            "over_300ms_count_60s": over_300ms_60s,
            "last_heartbeat_age_ms": round(hb_age_ms, 2),
            "settle_pause_ms": round(settle_pause_ms, 2),
        }
