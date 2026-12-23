"""Unit tests for generic connector daily quota and AlphaEngine per-user daily search quota (Step 1b).

Covers:
① Declared defaults (internal 1000 / external 300) and exact `quota_exceeded` JSON contract
   (no breaker trip, no `alphaengine_usage.jsonl` write, cache hit counts 1, multi-page transcript counts 1).
② Overrides: `null` -> unlimited, `0` -> paused, absent tier key -> declared default;
   `ConnectorQuotaPolicyCache` 10s TTL, reload-failure LKG retention, cold-start fallback + warning.
③ Concurrency: simultaneous requests racing for the last 1 slot admit exactly 1.
④ Persistence & Beijing midnight reset: new connector instance on the same SQLite DB keeps
   same-day counts and resets at 00:00 Asia/Shanghai.
⑤ Automation creator attribution: `quota_user_id` -> `quota_user`/`quota_tier` token signing &
   live clamping; execution identity controls data permissions while creator absorbs quota;
   unsigned calls stay external and count under shared `anonymous` bucket (no 401).
⑥ System caller exemption: verified `is_system_caller_id(caller.user)` does not consume quota.
⑦ Exempt ops & pre-deduction validation: read/meta/write/status ops, invalid arguments, and
   external allowlist rejections do not consume quota; single-source `OP_CATEGORY_MAP` + `is_search_operation`.
⑧ Remote MCP gateway (`connector_tools.py`) and federated aggregator (`federated.py`) preserve
   `error_code="quota_exceeded"`, `retryable=False`, and `quota` details while keeping other sources.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import sqlite3
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNTIME_DIR = str(REPO_ROOT / "scripts" / "dalton" / "research_runtime")
SCRIPTS_DALTON_DIR = str(REPO_ROOT / "scripts" / "dalton")
for _p in (RUNTIME_DIR, SCRIPTS_DALTON_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from scripts.dalton import alphaengine_usage_report as usage_report  # noqa: E402
import legacy_shared  # noqa: E402
from host_connectors.alphaengine import AlphaEngineConnector, TRANSCRIPT_TYPE_ID  # noqa: E402
from src.dalton import access_tiers  # noqa: E402
from src.dalton.capabilities import CapabilityId  # noqa: E402
from src.dalton.mcp_gateway import data_tools, research_client  # noqa: E402
from src.dalton.mcp_gateway.guards import McpToolError  # noqa: E402
from src.dalton.profile import DeploymentProfile  # noqa: E402
from src.dalton.research_host import connector_quota as connector_quota_mod  # noqa: E402
from src.dalton.research_host.app import (  # noqa: E402
    ResearchHostConfig,
    ResearchHostRuntime,
    create_app,
)
from src.dalton.research_host.auth import (  # noqa: E402
    CURRENT_CALLER_IDENTITY,
    CallerIdentity,
    resolve_verified_caller_identity,
)
from src.dalton.research_host.connector_quota import (  # noqa: E402
    CONNECTOR_DAILY_QUOTA_KEY,
    ConnectorDailyQuotaSpec,
    ConnectorQuotaPolicyCache,
    parse_connector_quota_overrides_json,
    resolve_connector_daily_quota,
)
from src.dalton.research_host.connector_registry import ConnectorRegistry  # noqa: E402
from src.dalton.research_host.federated import FederatedResearchConnector  # noqa: E402
from src.dalton.research_host.wiki_store import OpenWikiStore  # noqa: E402
from src.dalton.sandbox_caller_identity import (  # noqa: E402
    abound_caller_from_config,
    caller_env,
    sign_caller_token_for_user,
    verify_caller_token,
)

ACTIVE_CAPS = frozenset({CapabilityId.ALPHAENGINE})
HOST_MCP_TOKEN = "rh-mcp-token-quota-test"
HOST_ADMIN_TOKEN = "rh-admin-token-quota-test"


def _make_connector(
    tmp_path: Path,
    *,
    quota_resolver: Callable[[str, str, ConnectorDailyQuotaSpec], Awaitable[int | None]] | None = None,
    upstream_handler: Callable[[str, dict[str, Any], float], Any] | None = None,
    now_fn: Callable[[], float] | None = None,
) -> tuple[AlphaEngineConnector, Any]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    ae = AlphaEngineConnector(
        cache_db=tmp_path / "ae_cache.sqlite",
        usage_file=tmp_path / "bridge_usage.json",
        alphaengine_usage_file=tmp_path / "ae_usage.jsonl",
        query_log_dir=tmp_path / "qlog",
        company_name_resolver=lambda ticker: "NVIDIA" if ticker.upper() == "NVDA" else ticker,
        quota_resolver=quota_resolver,
    )
    if now_fn is not None:
        ae.cache._now_fn = now_fn
    ae.initialize()

    async def _default_upstream(
        operation: str,
        arguments: dict[str, Any],
        *,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        if upstream_handler is not None:
            res = upstream_handler(operation, arguments, timeout_s)
            if asyncio.iscoroutine(res):
                return await res
            return res
        return {
            "ok": True,
            "status": "ok",
            "operation": operation,
            "data": {
                "structuredContent": {
                    "results": [
                        {
                            "doc_id": "doc-1",
                            "title": "Public Sell-Side Note",
                            "document_code": "chinaReport",
                            "institution_meeting_flag": False,
                            "personal_meeting_flag": False,
                        }
                    ],
                    "returned": 1,
                }
            },
            "results": [
                {
                    "doc_id": "doc-1",
                    "title": "Public Sell-Side Note",
                    "document_code": "chinaReport",
                    "institution_meeting_flag": False,
                    "personal_meeting_flag": False,
                }
            ],
            "returned": 1,
        }

    upstream_spy = create_autospec(ae._call_upstream_mcp, side_effect=_default_upstream)
    ae._call_upstream_mcp = upstream_spy  # type: ignore[method-assign]
    return ae, upstream_spy


def _seed_quota_count(cache_db: Path, *, beijing_date: str, user_id: str, used_count: int) -> None:
    with sqlite3.connect(str(cache_db)) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO ae_user_daily_search_quota (
                beijing_date, user_id, used_count, updated_at
            ) VALUES (?, ?, ?, ?)
            """,
            (beijing_date, user_id, used_count, time.time()),
        )
        conn.commit()


def _read_quota_count(cache_db: Path, *, beijing_date: str, user_id: str) -> int:
    with sqlite3.connect(str(cache_db)) as conn:
        row = conn.execute(
            "SELECT used_count FROM ae_user_daily_search_quota WHERE beijing_date = ? AND user_id = ?",
            (beijing_date, user_id),
        ).fetchone()
    return int(row[0]) if row is not None else 0


# ---------------------------------------------------------------------------
# ① Declared defaults (1000 internal / 300 external) & quota_exceeded JSON
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_declared_defaults_internal_600_external_300_and_quota_exceeded_json(
    tmp_path: Path,
) -> None:
    fixed_ts = datetime(2026, 12, 17, 6, 0, 0, tzinfo=timezone.utc).timestamp()  # 2026-12-17 14:00 CST
    ae, upstream_spy = _make_connector(tmp_path, now_fn=lambda: fixed_ts)
    try:
        assert AlphaEngineConnector.daily_quota == ConnectorDailyQuotaSpec(
            default_internal=1000,
            default_external=300,
        )

        # Seed internal user at 999/1000 and external user at 299/300
        _seed_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-int", used_count=999)
        _seed_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-ext", used_count=299)

        # Internal 1000th succeeds; 1001st fails with exact quota_exceeded contract
        tok_int = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-int", tier="internal")
        )
        try:
            r_ok = await ae.call_tool(
                "search_library",
                {"query": "NVDA Q4"},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u-int",
            )
            assert r_ok["ok"] is True
            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-int") == 1000
            usage_lines_before = (
                ae.alphaengine_usage_file.read_text(encoding="utf-8").splitlines()
                if ae.alphaengine_usage_file.is_file()
                else []
            )
            assert len(usage_lines_before) == 1

            # 1001st call (even for the same cached query) is rejected before cache lookup
            r_denied = await ae.call_tool(
                "search_library",
                {"query": "NVDA Q4"},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u-int",
            )
            assert r_denied == {
                "ok": False,
                "status": "quota_exceeded",
                "error_code": "quota_exceeded",
                "retryable": False,
                "quota": {
                    "used": 1000,
                    "limit": 1000,
                    "tier": "internal",
                    "date": "2026-12-17",
                },
                "error": (
                    "今天的 AlphaEngine 搜索额度（每日检索请求数 1000 次，翻一页算一次，命中缓存不计）已用完（今日已用 1000 / 1000 次），"
                    "北京时间 0 点恢复；如需调整请联系管理员。请直接如实转告用户，停止重试。"
                ),
            }
            # Must not trip circuit breaker or append to alphaengine_usage.jsonl
            assert ae.breaker.is_open() is False
            assert len(ae.alphaengine_usage_file.read_text(encoding="utf-8").splitlines()) == 1
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok_int)

        # External 300th succeeds; 301st returns external quota_exceeded JSON
        tok_ext = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-ext", tier="external")
        )
        try:
            r_ext_ok = await ae.call_tool(
                "search_library",
                {"query": "TSMC"},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u-ext",
            )
            assert r_ext_ok["ok"] is True
            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-ext") == 300

            r_ext_denied = await ae.call_tool(
                "search_library",
                {"query": "TSMC"},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u-ext",
            )
            assert r_ext_denied["ok"] is False
            assert r_ext_denied["status"] == "quota_exceeded"
            assert r_ext_denied["error_code"] == "quota_exceeded"
            assert r_ext_denied["retryable"] is False
            assert r_ext_denied["quota"] == {
                "used": 300,
                "limit": 300,
                "tier": "external",
                "date": "2026-12-17",
            }
            assert "300" in r_ext_denied["error"]
            assert "停止重试" in r_ext_denied["error"]
            assert upstream_spy.await_count == 2
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok_ext)
    finally:
        ae.release_owner_lock()


@pytest.mark.asyncio
async def test_cache_hit_and_multipage_transcript_count_actual_upstream_requests(
    tmp_path: Path,
) -> None:
    fixed_ts = datetime(2026, 12, 17, 6, 0, 0, tzinfo=timezone.utc).timestamp()
    page_counter = {"n": 0}

    def _upstream(op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        if args.get("type_ids") == [TRANSCRIPT_TYPE_ID]:
            assert args.get("search_in") == "title"
            page_counter["n"] += 1
            has_more = page_counter["n"] < 3
            return {
                "ok": True,
                "status": "ok",
                "operation": "search_library",
                "data": {
                    "structuredContent": {
                        "results": [
                            {
                                "doc_id": f"tr-p{page_counter['n']}",
                                "title": f"NVIDIA Q{page_counter['n']} 2026 Earnings Call",
                                "publish_time": "2026-12-10",
                                "type_id": TRANSCRIPT_TYPE_ID,
                                "institution_meeting_flag": False,
                                "personal_meeting_flag": False,
                            }
                        ],
                        "returned": 1,
                        "has_more": has_more,
                        "cursor": f"cur-{page_counter['n']}" if has_more else None,
                        "upstream_pages_fetched": 1,
                    }
                },
            }
        return {
            "ok": True,
            "status": "ok",
            "operation": op,
            "data": {
                "structuredContent": {
                    "results": [{"doc_id": "d-1", "title": "Report 1", "document_code": "chinaReport"}],
                    "returned": 1,
                    "upstream_pages_fetched": 2,
                }
            },
            "results": [{"doc_id": "d-1", "title": "Report 1", "document_code": "chinaReport"}],
            "returned": 1,
        }

    ae, _spy = _make_connector(tmp_path, upstream_handler=_upstream, now_fn=lambda: fixed_ts)
    try:
        tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-cache", tier="internal")
        )
        try:
            # 1st search_library (miss, upstream_pages_fetched=2) -> 2
            r1 = await ae.call_tool("search_library", {"query": "ASML"}, active_caps=ACTIVE_CAPS)
            assert r1["ok"] is True
            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-cache") == 2

            # 2nd identical search_library (cache hit) -> refund 1, net 0 -> still 2
            r2 = await ae.call_tool("search_library", {"query": "ASML"}, active_caps=ACTIVE_CAPS)
            assert r2["ok"] is True
            assert r2["_bridge_cache"]["status"] == "hit"
            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-cache") == 2

            # Multi-page transcript (3 upstream pages) -> counts 3 -> total 5
            r3 = await ae.call_tool("transcript", {"ticker": "NVDA"}, active_caps=ACTIVE_CAPS)
            assert r3["ok"] is True
            assert page_counter["n"] == 3
            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-cache") == 5

            ledger = [
                json.loads(line)
                for line in ae.alphaengine_usage_file.read_text(encoding="utf-8").splitlines()
            ]
            assert [row["upstream_requests"] for row in ledger] == [2, 0, 3]
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok)
    finally:
        ae.release_owner_lock()


@pytest.mark.asyncio
async def test_search_quota_five_pages_breaker_queue_timeout_singleflight_midway_fail_and_overage(
    tmp_path: Path,
) -> None:
    fixed_ts = datetime(2026, 12, 17, 6, 0, 0, tzinfo=timezone.utc).timestamp()

    async def _limit_five(cid: str, tier: str, spec: ConnectorDailyQuotaSpec) -> int | None:
        return 5

    # 1. Five upstream pages consume 5; next call is rejected
    def _five_pages(op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        return {
            "ok": True,
            "status": "ok",
            "operation": op,
            "data": {
                "structuredContent": {
                    "results": [{"doc_id": "p5", "title": "R", "document_code": "chinaReport"}],
                    "returned": 1,
                    "upstream_pages_fetched": 5,
                }
            },
            "results": [{"doc_id": "p5", "title": "R", "document_code": "chinaReport"}],
            "returned": 1,
        }

    ae, _spy = _make_connector(
        tmp_path / "p5",
        quota_resolver=_limit_five,
        upstream_handler=_five_pages,
        now_fn=lambda: fixed_ts,
    )
    try:
        tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-5p", tier="internal")
        )
        try:
            r5 = await ae.call_tool("search_library", {"query": "five-pages"}, active_caps=ACTIVE_CAPS)
            assert r5["ok"] is True
            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-5p") == 5
            r_refused = await ae.call_tool("search_library", {"query": "six"}, active_caps=ACTIVE_CAPS)
            assert r_refused["error_code"] == "quota_exceeded"
            assert r_refused["quota"]["used"] == 5
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok)

        # 2. Breaker open -> refunds 1, net 0
        tok_b = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-brk", tier="internal")
        )
        try:
            ae.breaker.record_quota_failure("HTTP 429")
            r_brk = await ae.call_tool("search_library", {"query": "brk"}, active_caps=ACTIVE_CAPS)
            assert r_brk["error_code"] == "breaker_open"
            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-brk") == 0
            ae.breaker.record_success()
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok_b)
    finally:
        ae.release_owner_lock()

    # 3. Midway transcript failure: failed page's upstream_pages_fetched is also counted (2 + 1 + 2 = 5)
    tr_page = {"n": 0}

    def _tr_midway(op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        tr_page["n"] += 1
        if tr_page["n"] == 1:
            return {
                "ok": True,
                "status": "ok",
                "operation": op,
                "data": {
                    "structuredContent": {
                        "results": [{"doc_id": "t1", "title": "NVIDIA Q1 2026 Earnings Call", "publish_time": "2026-12-01"}],
                        "has_more": True,
                        "cursor": "c1",
                        "upstream_pages_fetched": 2,
                    }
                },
            }
        if tr_page["n"] == 2:
            return {
                "ok": True,
                "status": "ok",
                "operation": op,
                "data": {
                    "structuredContent": {
                        "results": [{"doc_id": "t2", "title": "NVIDIA Q2 2026 Earnings Call", "publish_time": "2026-12-02"}],
                        "has_more": True,
                        "cursor": "c2",
                        "upstream_pages_fetched": 1,
                    }
                },
            }
        return {
            "ok": False,
            "status": "error",
            "error_code": "alphaengine_upstream_error",
            "error": "boom",
            "upstream_pages_fetched": 2,
        }

    ae_mid, _ = _make_connector(
        tmp_path / "mid",
        quota_resolver=_limit_five,
        upstream_handler=_tr_midway,
        now_fn=lambda: fixed_ts,
    )
    try:
        tok_m = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-mid", tier="internal")
        )
        try:
            r_mid = await ae_mid.call_tool("transcript", {"ticker": "NVDA"}, active_caps=ACTIVE_CAPS)
            assert r_mid["ok"] is True
            assert _read_quota_count(ae_mid.cache_db, beijing_date="2026-12-17", user_id="u-mid") == 5
            ledger_mid = [
                json.loads(line)
                for line in ae_mid.alphaengine_usage_file.read_text(encoding="utf-8").splitlines()
            ]
            assert ledger_mid[-1]["upstream_requests"] == 5
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok_m)

        # 3b. External failed search_library still charges upstream_pages_fetched=2 and strips the hidden key
        async def _ext_fail_two(op: str, args: dict[str, Any], *, timeout_s: float = 30.0) -> dict[str, Any]:
            return {
                "ok": False,
                "status": "error",
                "error_code": "alphaengine_upstream_error",
                "error": "upstream failed after rotation",
                "upstream_pages_fetched": 2,
            }

        ae_mid._call_upstream_mcp.side_effect = _ext_fail_two
        tok_ef = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-ext-fail", tier="external")
        )
        try:
            r_ef = await ae_mid.call_tool("search_library", {"query": "fail-rot"}, active_caps=ACTIVE_CAPS)
            assert r_ef["ok"] is False
            assert "upstream_pages_fetched" not in r_ef
            assert _read_quota_count(ae_mid.cache_db, beijing_date="2026-12-17", user_id="u-ext-fail") == 2
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok_ef)

        # 3c. Host timeout waiting for bridge (no field) counts as 1
        async def _host_timeout(op: str, args: dict[str, Any], *, timeout_s: float = 30.0) -> dict[str, Any]:
            raise asyncio.TimeoutError("bridge timed out")

        ae_mid._call_upstream_mcp.side_effect = _host_timeout
        tok_to = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-host-to", tier="internal")
        )
        try:
            r_to = await ae_mid.call_tool("search_library", {"query": "timeout-1"}, active_caps=ACTIVE_CAPS)
            assert r_to["error_code"] == "upstream_timeout"
            assert _read_quota_count(ae_mid.cache_db, beijing_date="2026-12-17", user_id="u-host-to") == 1
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok_to)

        # 4. Overage allowed slightly: user at 4/5 settles a 3-page request -> 7, next call refused
        _seed_quota_count(ae_mid.cache_db, beijing_date="2026-12-17", user_id="u-over", used_count=4)
        async def _three_pages(op: str, args: dict[str, Any], *, timeout_s: float = 30.0) -> dict[str, Any]:
            return {
                "ok": True,
                "status": "ok",
                "operation": op,
                "data": {"structuredContent": {"results": [{"doc_id": "o1", "title": "R"}], "upstream_pages_fetched": 3}},
                "results": [{"doc_id": "o1", "title": "R"}],
                "returned": 1,
            }
        ae_mid._call_upstream_mcp.side_effect = _three_pages
        tok_o = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-over", tier="internal")
        )
        try:
            r_ov = await ae_mid.call_tool("search_library", {"query": "overage"}, active_caps=ACTIVE_CAPS)
            assert r_ov["ok"] is True
            assert _read_quota_count(ae_mid.cache_db, beijing_date="2026-12-17", user_id="u-over") == 7
            r_ov2 = await ae_mid.call_tool("search_library", {"query": "after-overage"}, active_caps=ACTIVE_CAPS)
            assert r_ov2["error_code"] == "quota_exceeded"
            assert r_ov2["quota"]["used"] == 7
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok_o)
    finally:
        ae_mid.release_owner_lock()

    # 5. Queue timeout -> refunds 1, net 0
    gate = asyncio.Event()

    async def _slow_upstream(op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        await gate.wait()
        return {
            "ok": True,
            "status": "ok",
            "operation": op,
            "data": {"structuredContent": {"results": [], "upstream_pages_fetched": 1}},
            "results": [],
            "returned": 0,
        }

    ae_q, _ = _make_connector(
        tmp_path / "qt",
        quota_resolver=_limit_five,
        upstream_handler=_slow_upstream,
        now_fn=lambda: fixed_ts,
    )
    ae_q.limiter.max_inflight_per_caller = 1
    try:
        tok_q = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-qt", tier="internal", workspace="ws-qt")
        )
        try:
            t_hold = asyncio.create_task(
                ae_q.call_tool("search_library", {"query": "hold-slot"}, active_caps=ACTIVE_CAPS)
            )
            await asyncio.sleep(0.05)
            r_qto = await ae_q.call_tool(
                "search_library",
                {"query": "queued-out", "timeout": 0.15},
                active_caps=ACTIVE_CAPS,
            )
            assert r_qto["error_code"] == "upstream_timeout"
            assert _read_quota_count(ae_q.cache_db, beijing_date="2026-12-17", user_id="u-qt") == 1
            gate.set()
            await t_hold
            assert _read_quota_count(ae_q.cache_db, beijing_date="2026-12-17", user_id="u-qt") == 1
        finally:
            gate.set()
            CURRENT_CALLER_IDENTITY.reset(tok_q)
    finally:
        ae_q.release_owner_lock()


@pytest.mark.asyncio
async def test_concurrent_quota_settlement_loses_no_updates(tmp_path: Path) -> None:
    fixed_ts = datetime(2026, 12, 17, 6, 0, 0, tzinfo=timezone.utc).timestamp()

    async def _limit_high(cid: str, tier: str, spec: ConnectorDailyQuotaSpec) -> int | None:
        return 1000

    async def _varying_pages(op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        # query format: "cq-<i>-<n>" or "sf-<n>" -> upstream_pages_fetched = n
        n = int(str(args.get("query") or "cq-1").rsplit("-", 1)[1])
        await asyncio.sleep(0.01)
        return {
            "ok": True,
            "status": "ok",
            "operation": op,
            "data": {"structuredContent": {"results": [], "upstream_pages_fetched": n}},
            "results": [],
            "returned": 0,
        }

    ae, _ = _make_connector(
        tmp_path,
        quota_resolver=_limit_high,
        upstream_handler=_varying_pages,
        now_fn=lambda: fixed_ts,
    )
    ae.limiter.max_inflight = 20
    ae.limiter.max_inflight_per_caller = 20
    try:
        tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-conc", tier="internal", workspace="ws-conc")
        )
        try:
            pages = [1, 2, 3, 4, 5, 2, 3, 1]
            res_list = await asyncio.gather(
                *[
                    ae.call_tool(
                        "search_library",
                        {"query": f"cq-{i}-{p}"},
                        active_caps=ACTIVE_CAPS,
                    )
                    for i, p in enumerate(pages)
                ]
            )
            assert all(r["ok"] for r in res_list)
            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-conc") == sum(pages)

            # Singleflight coalesced: 4 concurrent identical requests with upstream_pages_fetched=3 -> total +3 (followers net 0 & marked coalesced)
            res_sf = await asyncio.gather(
                *[
                    ae.call_tool(
                        "search_library",
                        {"query": "sf-3"},
                        active_caps=ACTIVE_CAPS,
                    )
                    for _ in range(4)
                ]
            )
            assert all(r["ok"] for r in res_sf)
            sf_statuses = sorted(r["_bridge_cache"]["status"] for r in res_sf)
            assert sf_statuses == ["coalesced", "coalesced", "coalesced", "miss"]
            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-conc") == sum(pages) + 3
            sf_ledger = [
                json.loads(line)
                for line in ae.alphaengine_usage_file.read_text(encoding="utf-8").splitlines()
            ][-4:]
            assert sorted(row["cache"] for row in sf_ledger) == ["coalesced", "coalesced", "coalesced", "miss"]
            sf_summary = usage_report.summarize(sf_ledger)
            assert sf_summary["coalesced"] == 3
            assert sf_summary["search_cache_saved"] == 3
            assert sf_summary["search_upstream_calls"] == 3
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok)
    finally:
        ae.release_owner_lock()


@pytest.mark.asyncio
async def test_transcript_title_search_early_stop_and_filter_unchanged(tmp_path: Path) -> None:
    fixed_ts = datetime(2026, 12, 17, 6, 0, 0, tzinfo=timezone.utc).timestamp()
    seen_calls: list[dict[str, Any]] = []

    def _fuzzy_upstream(op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        seen_calls.append(dict(args))
        idx = len(seen_calls)
        if idx == 1:
            rows = [
                {"doc_id": "d-tight", "title": "PDD Holdings Q3 2026 Earnings Call", "publish_time": "2026-11-20"},
                {"doc_id": "d-other", "title": "Alibaba Q3 2026 Earnings Call", "publish_time": "2026-11-21"},
                {"doc_id": "d-loose", "title": "Q3 2026 briefing on PDD Holdings", "publish_time": "2026-11-19"},
            ]
        elif idx == 2:
            # No title matches company name -> MUST stop here and NOT fetch page 3
            rows = [
                {"doc_id": "d-fuzz-1", "title": "JD.com Q3 2026 Earnings Call", "publish_time": "2026-11-18"},
                {"doc_id": "d-fuzz-2", "title": "Meituan Q3 2026 Earnings Call", "publish_time": "2026-11-17"},
            ]
        else:
            rows = [
                {"doc_id": "d-should-not-fetch", "title": "PDD Holdings Q1 2026 Earnings Call", "publish_time": "2026-05-20"},
            ]
        return {
            "ok": True,
            "status": "ok",
            "operation": op,
            "data": {
                "structuredContent": {
                    "results": rows,
                    "has_more": True,
                    "cursor": f"cur-{idx}",
                    "upstream_pages_fetched": 1,
                }
            },
        }

    ae, _ = _make_connector(tmp_path, upstream_handler=_fuzzy_upstream, now_fn=lambda: fixed_ts)
    ae._company_name_resolver = lambda t: "PDD Holdings" if t.upper() == "PDD" else t
    try:
        tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-tr", tier="internal")
        )
        try:
            res = await ae.call_tool("transcript", {"ticker": "PDD"}, active_caps=ACTIVE_CAPS)
            assert res["ok"] is True
            assert res["status"] == "ok"
            assert len(seen_calls) == 2
            assert all(c.get("search_in") == "title" for c in seen_calls)
            assert res["data"]["coverage"]["complete"] is True
            assert res["data"]["coverage"]["warnings"] == []
            assert [t["doc_id"] for t in res["data"]["transcripts"]] == ["d-tight"]
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok)
    finally:
        ae.release_owner_lock()


@pytest.mark.asyncio
async def test_transcript_ten_page_cap_preserves_search_in_continuation(tmp_path: Path) -> None:
    fixed_ts = datetime(2026, 12, 17, 6, 0, 0, tzinfo=timezone.utc).timestamp()
    seen = {"n": 0}

    def _ten_matching_pages(op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        assert args.get("search_in") == "title"
        seen["n"] += 1
        return {
            "ok": True,
            "status": "ok",
            "operation": op,
            "data": {
                "structuredContent": {
                    "results": [
                        {
                            "doc_id": f"p-{seen['n']}",
                            "title": f"NVIDIA Investor Update {seen['n']}",
                            "publish_time": "2026-11-20",
                        }
                    ],
                    "has_more": True,
                    "cursor": f"cur-{seen['n']}",
                    "upstream_pages_fetched": 1,
                }
            },
        }

    ae, _ = _make_connector(tmp_path, upstream_handler=_ten_matching_pages, now_fn=lambda: fixed_ts)
    try:
        tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-cap", tier="internal")
        )
        try:
            res = await ae.call_tool("transcript", {"ticker": "NVDA"}, active_caps=ACTIVE_CAPS)
            assert seen["n"] == 10
            cov = res["data"]["coverage"]
            assert cov["complete"] is False
            assert cov["continuation_params"]["search_in"] == "title"
            assert cov["continuation_params"]["cursor"] == "cur-10"
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok)
    finally:
        ae.release_owner_lock()


@pytest.mark.asyncio
async def test_external_transcript_early_stop_uses_raw_rows_not_filtered_rows(
    tmp_path: Path,
) -> None:
    """External caller: page 1 with ONLY matching institution meetings must NOT stop before page 2."""
    fixed_ts = datetime(2026, 12, 17, 6, 0, 0, tzinfo=timezone.utc).timestamp()
    seen = {"n": 0}

    def _inst_then_public(op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        assert args.get("search_in") == "title"
        seen["n"] += 1
        if seen["n"] == 1:
            rows = [
                {
                    "doc_id": "inst-1",
                    "title": "PDD Holdings Q3 2026 Earnings Call (Internal)",
                    "publish_time": "2026-11-21",
                    "type_id": TRANSCRIPT_TYPE_ID,
                    "institution_meeting_flag": True,
                    "personal_meeting_flag": False,
                }
            ]
        else:
            rows = [
                {
                    "doc_id": "pub-2",
                    "title": "PDD Holdings Q2 2026 Earnings Call",
                    "publish_time": "2026-08-21",
                    "type_id": TRANSCRIPT_TYPE_ID,
                    "institution_meeting_flag": False,
                    "personal_meeting_flag": False,
                }
            ]
        return {
            "ok": True,
            "status": "ok",
            "operation": op,
            "data": {
                "structuredContent": {
                    "results": rows,
                    "has_more": seen["n"] == 1,
                    "cursor": "cur-2" if seen["n"] == 1 else None,
                    "upstream_pages_fetched": 1,
                }
            },
        }

    ae, _ = _make_connector(tmp_path, upstream_handler=_inst_then_public, now_fn=lambda: fixed_ts)
    ae._company_name_resolver = create_autospec(ae._company_name_resolver, return_value="PDD Holdings")
    try:
        tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-ext-raw", tier="external")
        )
        try:
            res = await ae.call_tool("transcript", {"ticker": "PDD"}, active_caps=ACTIVE_CAPS)
            assert res["ok"] is True
            assert seen["n"] == 2
            assert [t["doc_id"] for t in res["data"]["transcripts"]] == ["pub-2"]
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok)
    finally:
        ae.release_owner_lock()


def test_data_gateway_fetch_transcripts_title_search_and_early_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse

    scripts_dir = str(REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import data_gateway as dg_mod

    calls: list[dict[str, Any]] = []

    def _fake_native(_route: Any, ae_args: Any, _internal: bool) -> dict[str, Any]:
        params = json.loads(ae_args.params_json)
        calls.append(params)
        if len(calls) == 1:
            rows = [{"doc_id": "d1", "title": "PDD Holdings Q3 2026 Earnings Call", "publish_time": "2026-11-20"}]
        else:
            rows = [{"doc_id": "d2", "title": "Alibaba Q3 2026 Earnings Call", "publish_time": "2026-11-19"}]
        return {
            "ok": True,
            "data": {
                "structuredContent": {
                    "results": rows,
                    "has_more": True,
                    "cursor": f"cur-{len(calls)}",
                }
            },
        }

    monkeypatch.setattr(dg_mod, "native_request", create_autospec(_fake_native, side_effect=_fake_native))
    monkeypatch.setattr(
        dg_mod, "_ticker_company_name", create_autospec(dg_mod._ticker_company_name, return_value="PDD Holdings")
    )
    out = dg_mod.fetch_transcripts(
        {"routes": [{"id": "alphaengine"}]},
        argparse.Namespace(ticker="PDD", query="", start="2026-01-01", end="2026-12-23", limit=4, timeout=30),
        None,
    )
    assert out["ok"] is True
    assert out["status"] == "ok"
    assert len(calls) == 2
    assert all(c.get("search_in") == "title" for c in calls)
    assert out["data"]["coverage"]["complete"] is True
    assert out["data"]["coverage"]["warnings"] == []
    assert [t["doc_id"] for t in out["data"]["transcripts"]] == ["d1"]


# ---------------------------------------------------------------------------
# ② Overrides: null -> unlimited, 0 -> paused, cache TTL / LKG / cold-start
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_overrides_null_unlimited_zero_paused_and_cache_fallback(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    spec = ConnectorDailyQuotaSpec(default_internal=600, default_external=300)

    # Pure parsing & resolution semantics
    parsed = parse_connector_quota_overrides_json(
        json.dumps({"demo-source": {"internal": None, "external": 0}})
    )
    assert parsed == {"demo-source": {"internal": None, "external": 0}}
    assert resolve_connector_daily_quota("demo-source", "internal", spec=spec, overrides=parsed) is None
    assert resolve_connector_daily_quota("demo-source", "admin", spec=spec, overrides=parsed) is None
    assert resolve_connector_daily_quota("demo-source", "external", spec=spec, overrides=parsed) == 0
    # Absent tier key falls back to connector declared default
    partial = parse_connector_quota_overrides_json(json.dumps({"demo-source": {"external": 5}}))
    assert resolve_connector_daily_quota("demo-source", "internal", spec=spec, overrides=partial) == 600
    assert resolve_connector_daily_quota("demo-source", "external", spec=spec, overrides=partial) == 5

    # ConnectorQuotaPolicyCache: 10s TTL, reload failure retains LKG, cold-start falls back + warns
    now_box = [100.0]

    async def _loader_proto() -> dict[str, dict[str, int | None]]:
        raise NotImplementedError

    cold_loader = create_autospec(_loader_proto, side_effect=RuntimeError("db down"))
    cold_cache = ConnectorQuotaPolicyCache(ttl_s=10.0, loader=cold_loader, clock=lambda: now_box[0])
    with caplog.at_level(logging.WARNING, logger="dalton-research-host"):
        cold_limit = await cold_cache.resolve_limit("demo-source", "internal", spec)
    assert cold_limit == 600
    assert any("falling back to connector declared defaults" in rec.message for rec in caplog.records)
    assert cold_loader.await_count == 1

    # Cold-start failure advances retry window by TTL (10s) so subsequent calls do not hammer DB
    now_box[0] = 105.0
    assert await cold_cache.resolve_limit("demo-source", "internal", spec) == 600
    assert cold_loader.await_count == 1
    now_box[0] = 111.0
    assert await cold_cache.resolve_limit("demo-source", "internal", spec) == 600
    assert cold_loader.await_count == 2

    now_box[0] = 100.0
    loader_state: list[Any] = [
        {"alphaengine": {"internal": None, "external": 0}},
        RuntimeError("transient pg outage"),
    ]

    async def _flaky_loader() -> dict[str, dict[str, int | None]]:
        nxt = loader_state.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    flaky_spy = create_autospec(_loader_proto, side_effect=_flaky_loader)
    cache = ConnectorQuotaPolicyCache(ttl_s=10.0, loader=flaky_spy, clock=lambda: now_box[0])

    # Initial load -> cached for 10s
    assert await cache.resolve_limit("alphaengine", "internal", spec) is None
    assert await cache.resolve_limit("alphaengine", "external", spec) == 0
    assert flaky_spy.await_count == 1

    # Within 10s TTL -> no reload
    now_box[0] = 109.0
    assert await cache.resolve_limit("alphaengine", "external", spec) == 0
    assert flaky_spy.await_count == 1

    # Past 10s TTL -> reload fails -> retains LKG, logs warning, and advances retry window by 10s
    now_box[0] = 111.0
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="dalton-research-host"):
        assert await cache.resolve_limit("alphaengine", "internal", spec) is None
        assert await cache.resolve_limit("alphaengine", "external", spec) == 0
    assert any("retaining last known-good overrides" in rec.message for rec in caplog.records)
    assert flaky_spy.await_count == 2
    now_box[0] = 115.0
    assert await cache.resolve_limit("alphaengine", "external", spec) == 0
    assert flaky_spy.await_count == 2

    # End-to-end with AlphaEngineConnector using null (unlimited) and 0 (paused)
    fixed_ts = datetime(2026, 12, 17, 6, 0, 0, tzinfo=timezone.utc).timestamp()
    ae, upstream_spy = _make_connector(
        tmp_path,
        quota_resolver=cache.resolve_limit,
        now_fn=lambda: fixed_ts,
    )
    try:
        # Internal has override=null (unlimited) -> even past 600, still allowed!
        _seed_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-unlim", used_count=999)
        tok_int = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-unlim", tier="internal")
        )
        try:
            r_unlim = await ae.call_tool("search_library", {"query": "AAPL"}, active_caps=ACTIVE_CAPS)
            assert r_unlim["ok"] is True
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok_int)

        # External has override=0 (paused) -> immediately rejected with limit=0, upstream not called
        calls_before = upstream_spy.await_count
        tok_ext = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-paused", tier="external")
        )
        try:
            r_paused = await ae.call_tool("search_library", {"query": "AAPL"}, active_caps=ACTIVE_CAPS)
            assert r_paused["ok"] is False
            assert r_paused["status"] == "quota_exceeded"
            assert r_paused["error_code"] == "quota_exceeded"
            assert r_paused["retryable"] is False
            assert r_paused["quota"] == {
                "used": 0,
                "limit": 0,
                "tier": "external",
                "date": "2026-12-17",
            }
            assert upstream_spy.await_count == calls_before
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok_ext)
    finally:
        ae.release_owner_lock()


# ---------------------------------------------------------------------------
# ③ Concurrency: simultaneous requests racing for the last 1 slot admit only 1
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_race_for_last_quota_slot_admits_exactly_one(tmp_path: Path) -> None:
    fixed_ts = datetime(2026, 12, 17, 6, 0, 0, tzinfo=timezone.utc).timestamp()

    async def _resolver(cid: str, tier: str, spec: ConnectorDailyQuotaSpec) -> int | None:
        return 5

    resolver_spy = create_autospec(_resolver, side_effect=_resolver)
    ae, _spy = _make_connector(tmp_path, quota_resolver=resolver_spy, now_fn=lambda: fixed_ts)
    try:
        _seed_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-race", used_count=4)
        tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-race", tier="internal")
        )
        try:
            results = await asyncio.gather(
                *[
                    ae.call_tool(
                        "search_library",
                        {"query": f"race-query-{i}"},
                        active_caps=ACTIVE_CAPS,
                        caller_key="user:u-race",
                    )
                    for i in range(12)
                ]
            )
            admitted = [r for r in results if r.get("ok") is True]
            denied = [r for r in results if r.get("error_code") == "quota_exceeded"]
            assert len(admitted) == 1
            assert len(denied) == 11
            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-race") == 5
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok)
    finally:
        ae.release_owner_lock()


# ---------------------------------------------------------------------------
# ④ Restart persistence & Beijing 00:00 rollover
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restart_preserves_daily_count_and_beijing_midnight_resets(tmp_path: Path) -> None:
    # 2026-12-17 23:59:50 Asia/Shanghai == 2026-12-17 15:59:50 UTC
    clock_box = [datetime(2026, 12, 17, 15, 59, 50, tzinfo=timezone.utc).timestamp()]

    async def _limit_two(cid: str, tier: str, spec: ConnectorDailyQuotaSpec) -> int | None:
        return 2

    ae1, _ = _make_connector(tmp_path, quota_resolver=_limit_two, now_fn=lambda: clock_box[0])
    tok = CURRENT_CALLER_IDENTITY.set(
        CallerIdentity(verified=True, user="u-persist", tier="internal")
    )
    try:
        r1 = await ae1.call_tool("search_library", {"query": "q1"}, active_caps=ACTIVE_CAPS)
        assert r1["ok"] is True
        ae1.release_owner_lock()

        # Restart: brand-new AlphaEngineConnector instance pointing to the same SQLite DB
        ae2, _ = _make_connector(tmp_path, quota_resolver=_limit_two, now_fn=lambda: clock_box[0])
        try:
            r2 = await ae2.call_tool("search_library", {"query": "q2"}, active_caps=ACTIVE_CAPS)
            assert r2["ok"] is True
            # 3rd call on same Beijing day (2026-12-17) is denied -> proves count persisted across restart
            r3 = await ae2.call_tool("search_library", {"query": "q3"}, active_caps=ACTIVE_CAPS)
            assert r3["error_code"] == "quota_exceeded"
            assert r3["quota"]["date"] == "2026-12-17"
            assert r3["quota"]["used"] == 2

            # Advance clock 15 seconds past Beijing midnight -> 2026-12-18 00:00:05 Asia/Shanghai
            clock_box[0] = datetime(2026, 12, 17, 16, 0, 5, tzinfo=timezone.utc).timestamp()
            r4 = await ae2.call_tool("search_library", {"query": "q4"}, active_caps=ACTIVE_CAPS)
            assert r4["ok"] is True
            assert _read_quota_count(ae2.cache_db, beijing_date="2026-12-18", user_id="u-persist") == 1
        finally:
            ae2.release_owner_lock()
    finally:
        CURRENT_CALLER_IDENTITY.reset(tok)


# ---------------------------------------------------------------------------
# ⑤ Automation creator attribution & unsigned anonymous bucket
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_automation_creator_quota_attribution_and_data_permission_split(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", HOST_ADMIN_TOKEN)

    async def _tier_lookup(uid: str, **_kwargs: Any) -> str:
        return {"analyst-internal": "internal", "creator-external": "external"}.get(uid, "external")

    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, side_effect=_tier_lookup),
    )

    # Interactive turn: quota_user / quota_tier default to user / tier
    interactive_cfg = {"configurable": {"user_id": "analyst-internal", "workspace_id": "ws-1"}}
    async with abound_caller_from_config(interactive_cfg, "th-interactive"):
        int_tok = caller_env()["DALTON_CALLER_TOKEN"]
    int_claims = verify_caller_token(int_tok, admin_token=HOST_ADMIN_TOKEN)
    assert int_claims is not None
    assert int_claims["user"] == "analyst-internal"
    assert int_claims["quota_user"] == "analyst-internal"
    assert int_claims["tier"] == "internal"
    assert int_claims["quota_tier"] == "internal"

    # Automation turn: executor is internal analyst, creator is external user
    auto_cfg = {
        "configurable": {
            "user_id": "analyst-internal",
            "quota_user_id": "creator-external",
            "workspace_id": "ws-1",
            "turn_origin_automation_id": "auto-99",
        }
    }
    async with abound_caller_from_config(auto_cfg, "th-auto"):
        auto_tok = caller_env()["DALTON_CALLER_TOKEN"]

    ident = await resolve_verified_caller_identity(
        headers={"x-dalton-caller-scope": "per-request", "x-dalton-caller-token": auto_tok},
        admin_secrets=(HOST_ADMIN_TOKEN,),
    )
    assert ident.verified is True
    assert ident.user == "analyst-internal"
    assert ident.tier == "internal"
    assert ident.is_internal_or_admin is True  # data permission follows execution user
    assert ident.quota_user == "creator-external"
    assert ident.quota_tier == "external"
    assert ident.effective_quota_user == "creator-external"
    assert ident.effective_quota_tier == "external"

    # Run against AlphaEngineConnector: internal-only param allowed (execution tier), quota charged to creator (external tier)
    fixed_ts = datetime(2026, 12, 17, 6, 0, 0, tzinfo=timezone.utc).timestamp()

    async def _tier_limits(cid: str, tier: str, spec: ConnectorDailyQuotaSpec) -> int | None:
        return 10 if tier == "internal" else 1

    ae, _ = _make_connector(tmp_path, quota_resolver=_tier_limits, now_fn=lambda: fixed_ts)
    try:
        tok = CURRENT_CALLER_IDENTITY.set(ident)
        try:
            # 1st call succeeds even with internal-only meeting_scope="institution"
            r1 = await ae.call_tool(
                "search_library",
                {"query": "institution briefing", "params": {"meeting_scope": "institution"}},
                active_caps=ACTIVE_CAPS,
            )
            assert r1["ok"] is True
            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="creator-external") == 1
            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="analyst-internal") == 0

            # 2nd call hits creator's external limit (1), NOT executor's internal limit (10)
            r2 = await ae.call_tool(
                "search_library",
                {"query": "institution briefing 2", "params": {"meeting_scope": "institution"}},
                active_caps=ACTIVE_CAPS,
            )
            assert r2["error_code"] == "quota_exceeded"
            assert r2["quota"] == {
                "used": 1,
                "limit": 1,
                "tier": "external",
                "date": "2026-12-17",
            }
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok)
    finally:
        ae.release_owner_lock()


@pytest.mark.asyncio
async def test_unsigned_http_mcp_stays_200_external_and_shares_anonymous_quota(
    tmp_path: Path,
) -> None:
    """Decision 3: unsigned calls stay Step 1a external (not 401) and share `anonymous` external quota."""
    fixed_ts = datetime(2026, 12, 17, 6, 0, 0, tzinfo=timezone.utc).timestamp()

    async def _ext_overrides() -> dict[str, bool]:
        return {"alphaengine": True}

    async def _quota_overrides() -> dict[str, dict[str, int | None]]:
        return {"alphaengine": {"internal": 10, "external": 1}}

    cfg = ResearchHostConfig(
        data_root=tmp_path / "host_data",
        mcp_token=HOST_MCP_TOKEN,
        admin_token=HOST_ADMIN_TOKEN,
        profile=DeploymentProfile.EVERFLOW,
    )
    rt = ResearchHostRuntime(
        cfg,
        capabilities_provider=lambda: ACTIVE_CAPS,
        external_access_loader=create_autospec(_ext_overrides, side_effect=_ext_overrides),
        connector_quota_loader=create_autospec(_quota_overrides, side_effect=_quota_overrides),
    )
    ae, _ = _make_connector(
        tmp_path / "ae",
        quota_resolver=rt.registry.quota_resolver,
        now_fn=lambda: fixed_ts,
    )
    rt.registry.register_connector(ae)
    app = create_app(runtime=rt)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            headers = {"Authorization": f"Bearer {HOST_MCP_TOKEN}"}
            body = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "search_library", "arguments": {"query": "NVDA"}},
            }
            resp1 = await client.post("/mcp/alphaengine", json=body, headers=headers)
            assert resp1.status_code == 200
            payload1 = json.loads(resp1.json()["result"]["content"][0]["text"])
            assert payload1["ok"] is True
            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="anonymous") == 1

            resp2 = await client.post("/mcp/alphaengine", json=body, headers=headers)
            assert resp2.status_code == 200
            payload2 = json.loads(resp2.json()["result"]["content"][0]["text"])
            assert payload2["ok"] is False
            assert payload2["error_code"] == "quota_exceeded"
            assert payload2["retryable"] is False
            assert payload2["quota"] == {
                "used": 1,
                "limit": 1,
                "tier": "external",
                "date": "2026-12-17",
            }
    finally:
        ae.release_owner_lock()


# ---------------------------------------------------------------------------
# ⑥ System caller exemption
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verified_system_caller_is_exempt_from_quota(tmp_path: Path) -> None:
    fixed_ts = datetime(2026, 12, 17, 6, 0, 0, tzinfo=timezone.utc).timestamp()

    async def _paused_all(cid: str, tier: str, spec: ConnectorDailyQuotaSpec) -> int | None:
        return 0

    ae, _ = _make_connector(tmp_path, quota_resolver=_paused_all, now_fn=lambda: fixed_ts)
    try:
        for sys_uid in ("system:dalton-company", "ops:preflight", "backend-discovery"):
            tok = CURRENT_CALLER_IDENTITY.set(
                CallerIdentity(verified=True, user=sys_uid, tier="internal")
            )
            try:
                res = await ae.call_tool(
                    "search_library",
                    {"query": f"probe-{sys_uid}"},
                    active_caps=ACTIVE_CAPS,
                )
                assert res["ok"] is True
                assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id=sys_uid) == 0
            finally:
                CURRENT_CALLER_IDENTITY.reset(tok)
    finally:
        ae.release_owner_lock()


# ---------------------------------------------------------------------------
# ⑦ Read/non-search ops, param validation failures, and single-source OP_CATEGORY_MAP
# ---------------------------------------------------------------------------


def test_single_source_op_category_map_and_is_search_operation() -> None:
    assert not hasattr(usage_report, "_META_OPERATIONS")
    assert legacy_shared.OP_CATEGORY_MAP is usage_report.OP_CATEGORY_MAP
    assert legacy_shared.is_search_operation is usage_report.is_search_operation
    assert usage_report.OP_CATEGORY_MAP["book_institution_meeting"] == "write"
    assert legacy_shared.alphaengine_usage_op("book_institution_meeting") == "write"

    # Legacy ledger row with op="read" + operation="get_document_info" resolves strictly via OP_CATEGORY_MAP
    summary = usage_report.summarize(
        [
            {
                "ts": "2026-12-17T01:00:00+00:00",
                "op": "read",
                "operation": "get_document_info",
                "ok": True,
                "user": "u1",
                "doc_id": "d-meta",
            }
        ]
    )
    assert summary["by_user"]["u1"]["meta"] == 1
    assert summary["by_user"]["u1"]["read"] == 0
    assert summary["read_first_open"] == 0

    for search_op in (
        "search_library",
        "transcript",
        "list_filters",
        "list_recording_tasks",
        "brand_new_unregistered_op",
    ):
        assert usage_report.is_search_operation(search_op) is True

    for exempt_op in (
        "get_document",
        "get_document_info",
        "list_attachments",
        "get_recording_status",
        "get_recording_task",
        "book_institution_meeting",
        "auth_status",
    ):
        assert usage_report.is_search_operation(exempt_op) is False


@pytest.mark.asyncio
async def test_read_ops_validation_errors_and_allowlist_denials_do_not_consume_quota(
    tmp_path: Path,
) -> None:
    fixed_ts = datetime(2026, 12, 17, 6, 0, 0, tzinfo=timezone.utc).timestamp()

    def _upstream(op: str, _args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        if op == "get_document":
            return {
                "ok": True,
                "status": "ok",
                "operation": op,
                "data": {
                    "structuredContent": {
                        "text": "hello report",
                        "metadata": {
                            "doc_id": "d-1",
                            "document_code": "chinaReport",
                            "institution_meeting_flag": False,
                            "personal_meeting_flag": False,
                        },
                    }
                },
            }
        return {"ok": True, "status": "ok", "operation": op, "data": {"structuredContent": {}}}

    ae, _ = _make_connector(tmp_path, upstream_handler=_upstream, now_fn=lambda: fixed_ts)
    try:
        # Internal user: read / meta / status / validation errors must not increment quota
        tok_int = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-exempt", tier="internal")
        )
        try:
            r_doc = await ae.call_tool("get_document", {"doc_id": "d-1"}, active_caps=ACTIVE_CAPS)
            assert r_doc["ok"] is True
            r_info = await ae.call_tool("get_document_info", {"doc_id": "d-1"}, active_caps=ACTIVE_CAPS)
            assert r_info["ok"] is True
            r_auth = await ae.call_tool("auth_status", {}, active_caps=ACTIVE_CAPS)
            assert r_auth["ok"] is True

            # Parameter validation failures
            r_bad_tr = await ae.call_tool("transcript", {}, active_caps=ACTIVE_CAPS)
            assert r_bad_tr["ok"] is False and r_bad_tr["status"] == "invalid_arguments"
            r_bad_flt = await ae.call_tool(
                "list_filters", {"filter_type": "invalid_kind"}, active_caps=ACTIVE_CAPS
            )
            assert r_bad_flt["ok"] is False and r_bad_flt["status"] == "invalid_arguments"
            r_bad_comp = await ae.call_tool(
                "list_filters", {"filter_type": "companies"}, active_caps=ACTIVE_CAPS
            )
            assert r_bad_comp["ok"] is False and r_bad_comp["status"] == "invalid_arguments"

            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-exempt") == 0

            # Valid list_filters and list_recording_tasks DO count 1 each
            r_flt_ok = await ae.call_tool(
                "list_filters", {"filter_type": "categories"}, active_caps=ACTIVE_CAPS
            )
            assert r_flt_ok["ok"] is True
            r_rec_ok = await ae.call_tool("list_recording_tasks", {}, active_caps=ACTIVE_CAPS)
            assert r_rec_ok["ok"] is True
            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-exempt") == 2
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok_int)

        # External user: forbidden allowlist check happens BEFORE quota deduction
        tok_ext = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u-ext-check", tier="external")
        )
        try:
            r_forb = await ae.call_tool(
                "search_library",
                {"query": "secret", "params": {"meeting_scope": "institution"}},
                active_caps=ACTIVE_CAPS,
            )
            assert r_forb["error_code"] == "forbidden"
            assert _read_quota_count(ae.cache_db, beijing_date="2026-12-17", user_id="u-ext-check") == 0
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok_ext)
    finally:
        ae.release_owner_lock()


# ---------------------------------------------------------------------------
# ⑧ Remote MCP gateway & Federated aggregator preserve quota_exceeded + retryable=False
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gateway_and_federated_preserve_quota_exceeded_non_retryable(
    tmp_path: Path,
) -> None:
    quota_payload = {
        "ok": False,
        "status": "quota_exceeded",
        "error_code": "quota_exceeded",
        "retryable": False,
        "quota": {"used": 300, "limit": 300, "tier": "external", "date": "2026-12-17"},
        "error": (
            "今天的 AlphaEngine 搜索额度（每日检索请求数 300 次，翻一页算一次，命中缓存不计）已用完（今日已用 300 / 300 次），"
            "北京时间 0 点恢复；如需调整请联系管理员。请直接如实转告用户，停止重试。"
        ),
    }

    # 1. Shared remote MCP gateway error converter raises non-retryable McpToolError("quota_exceeded")
    with pytest.raises(McpToolError) as exc_info:
        research_client.raise_if_research_upstream_error(quota_payload, "检索纪要列表失败。")
    err = exc_info.value
    assert err.error == "quota_exceeded"
    assert err.retryable is False
    assert err.retry_after_s is None
    assert "300" in err.message
    assert err.extra == {"quota": quota_payload["quota"]}

    # 2. End-to-end chain: host FederatedResearchConnector -> remote MCP gateway research_search
    reg = ConnectorRegistry()
    wiki_store = OpenWikiStore(tmp_path / "fed_data")

    async def _leg_proto(
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        params: dict[str, Any],
        caller_key: str,
    ) -> dict[str, Any]:
        raise NotImplementedError

    ae_leg = create_autospec(_leg_proto, return_value=quota_payload)
    wiki_leg = create_autospec(
        _leg_proto,
        return_value={
            "ok": True,
            "status": "ok",
            "count": 1,
            "results": [
                {
                    "document_id": "wiki:nvda-memo",
                    "title": "NVDA Internal Memo",
                    "snippet": "Kept despite another leg hitting quota",
                }
            ],
        },
    )
    reg.register_federated_source(
        "company-wiki",
        CapabilityId.COMPANY_WIKI,
        search_fn=wiki_leg,
        top_level_block=False,
        fuse_local=True,
        external_readable=True,
    )
    reg.register_federated_source(
        "alphaengine",
        CapabilityId.ALPHAENGINE,
        search_fn=ae_leg,
        top_level_block=True,
        fuse_local=False,
        external_readable=True,
    )

    fed = FederatedResearchConnector(reg, wiki_store, fanout_grace_s=5.0)
    active_fed_caps = frozenset({CapabilityId.COMPANY_WIKI, CapabilityId.ALPHAENGINE})

    async def _forward_to_host_federated(
        connector_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        user_id: str,
        timeout_s: float = research_client.RESEARCH_HOST_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        assert connector_id == "federated"
        tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user=user_id, tier="internal")
        )
        try:
            return await fed.call_tool(tool_name, arguments, active_caps=active_fed_caps)
        finally:
            CURRENT_CALLER_IDENTITY.reset(tok)

    rh_client = create_autospec(research_client.ResearchHostClient, instance=True)
    rh_client.call_tool.side_effect = _forward_to_host_federated

    # 2a. Multi-source query (`source="all"`): keeps wiki hits and preserves alphaengine quota_exceeded in source_status
    multi_res = await data_tools._run_federated_search(
        client=rh_client,
        user_id="u-fed",
        query="NVDA",
        source="all",
        limit=5,
    )
    assert multi_res["status"] == "partial"
    assert len(multi_res["hits"]) == 1
    assert multi_res["hits"][0]["doc_id"] == "wiki:nvda-memo"
    ae_gw_st = multi_res["source_status"]["alphaengine"]
    assert ae_gw_st["ok"] is False
    assert ae_gw_st["status"] == "quota_exceeded"
    assert ae_gw_st["error_code"] == "quota_exceeded"
    assert ae_gw_st["retryable"] is False
    assert ae_gw_st["quota"] == quota_payload["quota"]
    assert "300" in ae_gw_st["reason"]

    # 2b. Single-source query (`source="alphaengine"`): raises non-retryable McpToolError("quota_exceeded")
    with pytest.raises(McpToolError) as single_exc:
        await data_tools._run_federated_search(
            client=rh_client,
            user_id="u-fed",
            query="NVDA",
            source="alphaengine",
            limit=5,
        )
    assert single_exc.value.error == "quota_exceeded"
    assert single_exc.value.retryable is False
    assert single_exc.value.retry_after_s is None
    assert single_exc.value.extra == {"quota": quota_payload["quota"]}
    assert "300" in single_exc.value.message

    # 2c. All sources fail (alphaengine quota_exceeded + company-wiki timeout) -> raises non-retryable quota_exceeded
    wiki_leg.return_value = {
        "ok": False,
        "status": "timeout",
        "reason": "company-wiki timed out",
        "count": 0,
        "results": [],
    }
    with pytest.raises(McpToolError) as all_fail_exc:
        await data_tools._run_federated_search(
            client=rh_client,
            user_id="u-fed",
            query="NVDA",
            source="all",
            limit=5,
        )
    assert all_fail_exc.value.error == "quota_exceeded"
    assert all_fail_exc.value.retryable is False
    assert all_fail_exc.value.retry_after_s is None
    assert all_fail_exc.value.extra == {"quota": quota_payload["quota"]}
    assert "300" in all_fail_exc.value.message

    # Restore wiki_leg for direct host federated check
    wiki_leg.return_value = {
        "ok": True,
        "status": "ok",
        "count": 1,
        "results": [
            {
                "document_id": "wiki:nvda-memo",
                "title": "NVDA Internal Memo",
                "snippet": "Kept despite another leg hitting quota",
            }
        ],
    }

    # 2d. Direct host federated check: both source_status and top-level block preserve quota details
    tok = CURRENT_CALLER_IDENTITY.set(
        CallerIdentity(verified=True, user="u-fed", tier="internal")
    )
    try:
        res = await fed.call_tool(
            "search",
            {"query": "NVDA", "limit": 5},
            active_caps=active_fed_caps,
        )
    finally:
        CURRENT_CALLER_IDENTITY.reset(tok)

    assert res["ok"] is True
    assert res["status"] == "partial"
    assert len(res["results"]) == 1
    assert res["results"][0]["document_id"] == "wiki:nvda-memo"

    ae_st = res["source_status"]["alphaengine"]
    assert ae_st["ok"] is False
    assert ae_st["status"] == "quota_exceeded"
    assert ae_st["error_code"] == "quota_exceeded"
    assert ae_st["retryable"] is False
    assert ae_st["quota"] == quota_payload["quota"]
    assert "300" in ae_st["reason"]

    assert res["alphaengine"]["error_code"] == "quota_exceeded"
    assert res["alphaengine"]["retryable"] is False
    assert res["alphaengine"]["quota"] == quota_payload["quota"]
    assert res["source_status"]["company-wiki"]["ok"] is True


def test_automation_executor_hook_contains_quota_user_id() -> None:
    """Verify `automation_executor.py` wires `quota_user_id` via DALTON-HOOK(connector-daily-quota)."""
    src = (REPO_ROOT / "src" / "server" / "services" / "automation_executor.py").read_text(
        encoding="utf-8"
    )
    assert "DALTON-HOOK(connector-daily-quota)" in src
    assert "automation_quota_configurable(automation, user_id)" in src


def test_automation_quota_goes_to_creator_only_when_creator_differs() -> None:
    from src.dalton.sandbox_caller_identity import automation_quota_configurable

    assert automation_quota_configurable({"created_by": "u_creator"}, "u_runner") == {
        "quota_user_id": "u_creator"
    }
    assert automation_quota_configurable({"created_by": "u_runner"}, "u_runner") == {}
    assert automation_quota_configurable({"created_by": None}, "u_runner") == {}
    assert automation_quota_configurable({}, "u_runner") == {}


def test_connector_quota_core_has_no_alphaengine_references_or_dead_apis() -> None:
    src = (REPO_ROOT / "src" / "dalton" / "research_host" / "connector_quota.py").read_text(
        encoding="utf-8"
    )
    assert "alphaengine" not in src.lower()
    assert CONNECTOR_DAILY_QUOTA_KEY == "DALTON_CONNECTOR_DAILY_QUOTA"
    assert not hasattr(connector_quota_mod, "extract_connector_daily_quota")
    for removed in ("has_loaded", "get_cached_overrides", "update_overrides", "invalidate"):
        assert not hasattr(ConnectorQuotaPolicyCache, removed)
    assert not hasattr(ConnectorQuotaPolicyCache(), "ttl_s")
    assert "quota_user_id" not in inspect.signature(sign_caller_token_for_user).parameters
