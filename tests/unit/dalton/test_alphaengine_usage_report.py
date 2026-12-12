"""Unit tests for `scripts/dalton/alphaengine_usage_report.py`."""

from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPTS_DALTON = Path(__file__).resolve().parents[3] / "scripts" / "dalton"
if str(SCRIPTS_DALTON) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DALTON))

import alphaengine_usage_report as report  # noqa: E402


def _write_ledger(path: Path, entries: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for e in entries:
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")


def test_usage_report_summary_and_duplicates(tmp_path: Path) -> None:
    ledger = tmp_path / "alphaengine_usage.jsonl"
    _write_ledger(
        ledger,
        [
            {
                "ts": "2026-10-26T01:00:00+00:00",
                "op": "search",
                "ok": True,
                "query_sha256_12": "aaa",
                "doc_id": "",
                "user": "u1",
                "thread": "t1",
                "count": 5,
            },
            {
                "ts": "2026-10-26T02:00:00+00:00",
                "op": "search",
                "ok": True,
                "query_sha256_12": "aaa",
                "doc_id": "",
                "user": "u1",
                "thread": "t1",
                "count": 5,
            },
            {
                "ts": "2026-10-26T03:00:00+00:00",
                "op": "read",
                "ok": True,
                "query_sha256_12": "",
                "doc_id": "99001122",
                "user": "u2",
                "thread": "t2",
                "count": 1,
            },
            {
                "ts": "2026-10-27T01:00:00+00:00",
                "op": "read",
                "ok": True,
                "query_sha256_12": "",
                "doc_id": "99001122",
                "user": "u2",
                "thread": "t2",
                "count": 1,
            },
            {
                "ts": "2026-10-27T02:00:00+00:00",
                "op": "read",
                "ok": False,
                "query_sha256_12": "",
                "doc_id": "",
                "user": "",
                "thread": "t1",
                "count": 0,
            },
        ],
    )
    summary = report.summarize(report.load_entries([ledger]))
    assert summary["total_calls"] == 5
    assert summary["by_day"]["2026-10-26"]["total"] == 3
    assert summary["by_day"]["2026-10-26"]["search.ok"] == 2
    assert summary["by_day"]["2026-10-27"]["read.fail"] == 1
    assert summary["by_user"]["u1"]["search"] == 2
    assert summary["repeated_query_searches"] == {"aaa": 2}
    assert summary["repeated_doc_reads"] == {"99001122": 2}
    assert list(summary["top_threads"].items())[0] == ("t1", 3)
