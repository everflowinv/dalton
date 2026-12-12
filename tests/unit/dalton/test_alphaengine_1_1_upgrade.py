"""Unit tests for AlphaEngine 1.1.0 Dalton collect pagination and usage report summarization."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

import scripts.dalton.alphaengine_usage_report as usage_report

REPO_ROOT = Path(__file__).resolve().parents[3]

COLLECT_SCRIPT_PATH = (
    REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-thesis-delta" / "scripts" / "collect.py"
)


def _load_collect_module():
    spec = importlib.util.spec_from_file_location("dalton_thesis_delta_collect_ae11", COLLECT_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_collect_cursor_pagination_continues_past_empty_page_and_caps_at_5_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    collect_mod = _load_collect_module()
    orig_call_bridge = collect_mod.call_bridge_jsonrpc
    meta = {
        "ticker": "META",
        "name": "Meta Platforms",
        "aliases": ["META", "Meta Platforms"],
        "sec_forms": ["8-K"],
    }

    # Scenario A: page 1 has_more=True, page 2 is empty with has_more=True, page 3 has item and has_more=False
    ae_cursors_seen: list[str | None] = []

    def _fake_bridge_3pages(tool_name: str, arguments: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
        route = arguments.get("route")
        if route != "alphaengine":
            return {"ok": True, "status": "ok", "results": [], "data": {"ok": True, "status": "ok", "results": []}}
        cur = (arguments.get("params") or {}).get("cursor")
        ae_cursors_seen.append(cur)
        if cur is None:
            return {
                "ok": True,
                "status": "ok",
                "data": {
                    "structuredContent": {
                        "results": [
                            {
                                "doc_id": "290001790954279_inst_134249",
                                "title": "Meta Call Page 1",
                                "title_cn": "Meta 会议第 1 页",
                                "publish_time": "2026-10-22",
                                "rank_date": "2026-10-22 18:00:00",
                                "type_show_name": "机构会议",
                                "institution_meeting_flag": 1,
                                "personal_meeting_flag": 0,
                                "snippet": "Page 1 snippet",
                            }
                        ],
                        "has_more": True,
                        "cursor": "cur_p2",
                        "total_upstream": 2,
                    }
                },
            }
        if cur == "cur_p2":
            # Intermediate empty page with has_more=True
            return {
                "ok": True,
                "status": "ok",
                "data": {
                    "structuredContent": {
                        "results": [],
                        "has_more": True,
                        "cursor": "cur_p3",
                        "total_upstream": 2,
                    }
                },
            }
        return {
            "ok": True,
            "status": "ok",
            "data": {
                "structuredContent": {
                    "results": [
                        {
                            "doc_id": "290001790954280_inst_134250",
                            "title": "Meta Call Page 3",
                            "publish_time": "2026-10-23",
                            "snippet": "Page 3 snippet",
                        }
                    ],
                    "has_more": False,
                    "cursor": None,
                    "total_upstream": 2,
                }
            },
        }

    bridge_double_a = create_autospec(collect_mod.call_bridge_jsonrpc, side_effect=_fake_bridge_3pages)
    monkeypatch.setattr(collect_mod, "call_bridge_jsonrpc", bridge_double_a)

    internal_a, ae_a = collect_mod.collect_internal_and_ae(
        meta=meta, since="2026-10-21", until="2026-10-24", seen=set(), skip_ae=False
    )
    assert ae_cursors_seen == [None, "cur_p2", "cur_p3"]
    assert internal_a["status"]["alphaengine"]["completed"] is True
    assert internal_a["status"]["alphaengine"]["incomplete"] is False
    assert "alphaengine:290001790954279_inst_134249" in ae_a["new"]
    assert "alphaengine:290001790954280_inst_134250" in ae_a["new"]
    saved_item = ae_a["new"]["alphaengine:290001790954279_inst_134249"]
    assert saved_item["rank_date"] == "2026-10-22 18:00:00"
    assert saved_item["title_cn"] == "Meta 会议第 1 页"
    assert saved_item["type_show_name"] == "机构会议"
    assert saved_item["institution_meeting_flag"] == 1
    assert saved_item["personal_meeting_flag"] == 0

    # Scenario B: every page returns 0 new items with has_more=True -> the window scan and the per-day rescans
    # stay within the per-query request budget, the run is marked incomplete and short-circuit is blocked
    ae_calls_b = 0

    def _fake_bridge_5pages_has_more(tool_name: str, arguments: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
        nonlocal ae_calls_b
        if arguments.get("route") != "alphaengine":
            return {"ok": True, "status": "ok", "results": [], "data": {"ok": True, "status": "ok", "results": []}}
        ae_calls_b += 1
        return {
            "ok": True,
            "status": "ok",
            "data": {
                "structuredContent": {
                    "results": [],
                    "has_more": True,
                    "cursor": f"cur_{ae_calls_b + 1}",
                    "total_upstream": 200,
                }
            },
        }

    bridge_double_b = create_autospec(orig_call_bridge, side_effect=_fake_bridge_5pages_has_more)
    monkeypatch.setattr(collect_mod, "call_bridge_jsonrpc", bridge_double_b)

    internal_b, ae_b = collect_mod.collect_internal_and_ae(
        meta=meta, since="2026-10-21", until="2026-10-24", seen=set(), skip_ae=False
    )
    assert collect_mod.MAX_CURSOR_PAGES < ae_calls_b <= collect_mod.MAX_AE_REQUESTS_PER_QUERY
    assert internal_b["status"]["alphaengine"]["incomplete"] is True
    assert internal_b["status"]["alphaengine"]["completed"] is False
    assert internal_b["status"]["alphaengine"]["status"] == "incomplete"
    failures = collect_mod.summarize_source_failures(
        internal_b, ae_b, {"status": [], "new": {}}
    )
    assert any(f["source"] == "alphaengine" and "未完成" in f["error"] for f in failures)
    assert (
        collect_mod.can_short_circuit(
            auto_flags=[],
            internal_data=internal_b,
            ae_data=ae_b,
            sec_data={"status": [], "new": {}},
        )
        is False
    )


def test_usage_report_distinguishes_metadata_from_repeated_doc_reads(tmp_path: Path) -> None:
    """`get_document_info` / `list_attachments` (`op="meta"`) do not count toward `repeated_doc_reads`."""
    ledger_path = tmp_path / "alphaengine_usage.jsonl"
    rows = [
        {"ts": "2026-10-22T01:00:00Z", "op": "meta", "operation": "get_document_info", "doc_id": "290001790954279_inst_134249", "ok": True},
        {"ts": "2026-10-22T01:00:01Z", "op": "meta", "operation": "list_attachments", "doc_id": "290001790954279_inst_134249", "ok": True, "count": 2},
        {"ts": "2026-10-22T01:00:02Z", "op": "read", "operation": "get_document", "doc_id": "290001790954279_inst_134249", "ok": True, "content_field": "original_text", "offset": 100},
    ]
    ledger_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    entries = usage_report.load_entries([ledger_path])
    summary = usage_report.summarize(entries)
    assert summary["repeated_doc_reads"] == {}
