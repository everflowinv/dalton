"""Shared helpers the weekly report skills import from dalton-conventions."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
CONVENTIONS_SCRIPTS = str(REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-conventions" / "scripts")
if CONVENTIONS_SCRIPTS not in sys.path:
    sys.path.insert(0, CONVENTIONS_SCRIPTS)

import consumer_weekly_core as cw_core  # noqa: E402
import market_reads  # noqa: E402


def test_window_return_skips_suspended_stocks():
    """Suspended / stale windows return None instead of 0.0%."""
    rows = [
        {"d": "2026-12-04", "c": 99.0},
        {"d": "2026-12-11", "c": 100.0},
        {"d": "2026-12-18", "c": 110.0},
    ]
    assert round(market_reads.window_return(rows, "2026-12-18", 7), 2) == 10.0

    # Suspended stock: last bar is on or before start -> must return None (never 0.0)
    suspended_rows = [
        {"d": "2026-12-04", "c": 99.0},
        {"d": "2026-12-11", "c": 100.0},
    ]
    assert market_reads.window_return(suspended_rows, "2026-12-18", 7) is None

    # Holiday on start falls back to latest bar <= start
    holiday_rows = [
        {"d": "2026-12-10", "c": 100.0},
        {"d": "2026-12-14", "c": 102.0},
        {"d": "2026-12-18", "c": 108.0},
    ]
    assert round(market_reads.window_return(holiday_rows, "2026-12-18", 7), 2) == 8.0


def test_checkpoints_rerun_leak_free_and_confirmed_label():
    rows = []
    # 29 due+confirmed on or before 2026-12-18
    for i in range(29):
        rows.append({
            "id": f"2026-01-02-{i:02d}", "anchor": "2026-01-02", "status": "confirmed",
            "subsector": "baijiu", "company": "X", "market": "A", "claim": "c",
            "metric": "m", "threshold": "t", "due": "2026-12-18", "source": "s",
            "resolved_anchor": "2026-12-18", "resolved_at": "2026-12-18T10:00:00",
        })
    # 1 future-due item resolved early -> MUST NOT unlock 30-item confirmed rate!
    rows.append({
        "id": "2026-12-11-01", "anchor": "2026-12-11", "status": "confirmed",
        "subsector": "baijiu", "company": "Y", "market": "A", "claim": "c",
        "metric": "m", "threshold": "t", "due": "2027-01-15", "source": "s",
        "resolved_anchor": "2026-12-18", "resolved_at": "2026-12-18T10:00:00",
    })
    res = cw_core.summarize_checkpoints(rows, "2026-12-18")
    assert res["judged_count"] == 29
    assert res["confirmed_rate_pct"] is None
    assert "证实比例" in res["confirmed_rate_note"]
    # Resolved this week stays visible even after render failure rerun!
    assert res["resolved_this_week_count"] == 30

    # Add 30th due+falsified item -> 29/30 = 96.7%
    rows.append({
        "id": "2026-02-06-01", "anchor": "2026-02-06", "status": "falsified",
        "subsector": "baijiu", "company": "Z", "market": "A", "claim": "c",
        "metric": "m", "threshold": "t", "due": "2026-12-11", "source": "s",
        "resolved_anchor": "2026-12-11", "resolved_at": "2026-12-11T10:00:00",
    })
    res30 = cw_core.summarize_checkpoints(rows, "2026-12-18")
    assert res30["judged_count"] == 30
    assert res30["confirmed_rate_pct"] == 96.7
    # Historical replay before 2026-12-18 sees only the 1 item resolved on 2026-12-11
    res_hist = cw_core.summarize_checkpoints(rows, "2026-12-11")
    assert res_hist["judged_count"] == 1
    assert res_hist["confirmed_rate_pct"] is None


def test_required_headings_include_the_highlights_section():
    text = "## 一句话定性\n\nx\n\n## 重要事实\n\nx\n\n## 口径说明\n\nx\n"
    assert cw_core.missing_headings(text) == ["本周看点"]
    assert cw_core.missing_headings(text + "\n## 本周看点\n\nx\n") == []
