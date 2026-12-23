"""Unit tests for AlphaEngine external-caller content allowlist and isolation (Step 1a R1+R2).

Covers Design §3.2 / §6.3 and Round 2 review resolutions:
- ① External search with forbidden params (`meeting_scope`, `institution_meetings`,
  `personal_meetings`, `expert_library`, `meeting_minutes`, non-allowlisted categories/codes,
  `stock_group_ids`, `own_reservations_only`, `optional_only`, `PERSONAL_TYPE_IDS` such as
  `personal_meeting` / `personalMeeting`) rejected with 403 `forbidden` BEFORE cache lookup;
  default narrowing decided strictly from forwarded `params` (top-level `document_categories`
  cannot bypass narrowing); unauthorized-row statistics (`total_upstream`) stripped on direct
  responses, `structuredContent`, and `/mcp/federated` AlphaEngine block.
- Isolated external vs internal cache namespace and singleflight keys (`search_library`,
  `transcript`, stale fallback):
  - Pre-upgrade/legacy `"team"` cache entries (missing classification/meeting flags) are
    unreachable by external callers on both normal cache hit and stale fallback.
  - External caller initiating `transcript` or `search_library` first (singleflight or cache)
    does NOT trim or pollute internal/admin callers' complete results.
- Session soft reminder: `advice_previous_docs` is never returned to external callers even
  after an internal caller searched the same company in the same thread/workspace.
- ② Positive operation allowlist (`search_library`, `transcript`, `get_document`, `list_filters`):
  `get_document` forces `mode="public"` and checks actual `type_id` (never `type_full_id`
  ancestors); `get_document_info`, `list_attachments`, `auth_status`, `book_institution_meeting`,
  and recording tools are rejected 403 and hidden from external `tools/list`.
- ③ Positive filter allowlist for `list_filters`: `watchlist_groups` / `watchlist_stocks` rejected
  403; `upstream_categories` strips account visibility (`show`) and drops non-allowlisted items.
- ④ Unsigned or invalid-signature `/mcp/alphaengine` & `/mcp/federated` requests get external
  permissions, never internal permissions.
- Verified `internal` and `admin` callers retain full unchanged access.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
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

import alphaengine_search_cache as _ae_cache  # noqa: E402
from host_connectors.alphaengine import (  # noqa: E402
    ALPHAENGINE_OPERATIONS,
    AlphaEngineConnector,
    EXTERNAL_ALLOWED_DOCUMENT_CATEGORIES,
    EXTERNAL_ALLOWED_DOCUMENT_CODES,
    EXTERNAL_ALLOWED_FILTER_TYPES,
    EXTERNAL_ALLOWED_OPERATIONS,
    EXTERNAL_DEFAULT_DOCUMENT_CATEGORIES,
    EXTERNAL_DEFAULT_DOCUMENT_CODE,
    EXTERNAL_HIDDEN_KEYS,
    TRANSCRIPT_TYPE_ID,
    VALID_FILTER_TYPES,
)
from host_connectors.bridge_alphaengine_proxy import ALPHAENGINE_ALLOWED_PARAMS  # noqa: E402
from src.dalton.capabilities import CapabilityId  # noqa: E402
from src.dalton.profile import DeploymentProfile  # noqa: E402
from src.dalton.research_host.app import (  # noqa: E402
    ResearchHostConfig,
    ResearchHostRuntime,
    create_app,
)
from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY, CallerIdentity  # noqa: E402
from src.dalton.sandbox_caller_identity import sign_caller_token  # noqa: E402

HOST_MCP_TOKEN = "rh-mcp-token-ae-allowlist"
HOST_ADMIN_TOKEN = "rh-admin-token-ae-allowlist"
ACTIVE_CAPS = frozenset({CapabilityId.ALPHAENGINE})


def _make_connector(
    tmp_path: Path,
    upstream_handler: Callable[[str, dict[str, Any], float], Any] | None = None,
) -> tuple[AlphaEngineConnector, Any]:
    ae = AlphaEngineConnector(
        cache_db=tmp_path / "ae_cache.sqlite",
        usage_file=tmp_path / "bridge_usage.json",
        alphaengine_usage_file=tmp_path / "ae_usage.jsonl",
        query_log_dir=tmp_path / "qlog",
        company_name_resolver=lambda ticker: "NVIDIA" if ticker.upper() == "NVDA" else ticker,
    )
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
            "data": {"structuredContent": {"results": [], "returned": 0}},
            "results": [],
            "returned": 0,
        }

    upstream_spy = create_autospec(ae._call_upstream_mcp, side_effect=_default_upstream)
    ae._call_upstream_mcp = upstream_spy  # type: ignore[method-assign]
    return ae, upstream_spy


def _search_payload(
    rows: list[dict[str, Any]],
    *,
    total_upstream: int | None = None,
    has_more: bool = False,
    cursor: str | None = None,
) -> dict[str, Any]:
    tot = len(rows) if total_upstream is None else total_upstream
    return {
        "ok": True,
        "status": "ok",
        "operation": "search_library",
        "data": {
            "structuredContent": {
                "results": list(rows),
                "returned": len(rows),
                "has_more": has_more,
                "cursor": cursor,
                "total_upstream": tot,
            }
        },
        "results": list(rows),
        "returned": len(rows),
        "has_more": has_more,
        "cursor": cursor,
        "total_upstream": tot,
    }


def _mcp_headers(
    *,
    tier: str | None = None,
    raw_caller_token: str | None = None,
    include_scope: bool = True,
) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {HOST_MCP_TOKEN}",
        "Content-Type": "application/json",
    }
    tok = raw_caller_token
    if tok is None and tier is not None:
        tok = sign_caller_token(
            {"user": f"u_{tier}", "workspace": "ws-1", "thread": "th-1", "tier": tier},
            admin_token=HOST_ADMIN_TOKEN,
        )
        assert tok is not None
    if tok is not None:
        if include_scope:
            headers["X-Dalton-Caller-Scope"] = "per-request"
        headers["X-Dalton-Caller-Token"] = tok
    return headers


def _build_host_app_with_ae(
    tmp_path: Path,
    ae: AlphaEngineConnector,
) -> tuple[Any, ResearchHostRuntime]:
    data_root = tmp_path / "rh_data"
    (data_root / "wiki").mkdir(parents=True, exist_ok=True)
    cfg = ResearchHostConfig(
        data_root=data_root,
        mcp_token=HOST_MCP_TOKEN,
        admin_token=HOST_ADMIN_TOKEN,
        profile=DeploymentProfile.EVERFLOW,
        environ={"APP_ENV": "dalton", "DALTON_PROFILE": "everflow"},
    )

    async def _allow_all_defaults() -> dict[str, bool]:
        return {}

    rt = ResearchHostRuntime(
        cfg,
        capabilities_provider=lambda: ACTIVE_CAPS,
        external_access_loader=_allow_all_defaults,
    )
    rt.registry.register_connector(ae)

    async def _ae_federated_leg(
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        params: dict[str, Any],
        caller_key: str,
    ) -> dict[str, Any]:
        return await ae.call_tool(
            "search_library",
            {"query": query, "start": start, "end": end, "limit": min(max(1, int(limit)), 50), "params": params},
            active_caps=ACTIVE_CAPS,
            caller_key=caller_key,
        )

    rt.registry.register_federated_source(
        "alphaengine",
        CapabilityId.ALPHAENGINE,
        search_fn=_ae_federated_leg,
        allowed_params=ALPHAENGINE_ALLOWED_PARAMS,
        top_level_block=True,
        fuse_local=False,
        provenance_identity="internal_note",
        external_readable=True,
    )
    return create_app(runtime=rt), rt


def _parse_mcp_payload(resp: httpx.Response) -> dict[str, Any]:
    body = resp.json()
    result = body.get("result") or {}
    sc = result.get("structuredContent")
    if isinstance(sc, dict):
        return sc
    content = result.get("content") or []
    if content and isinstance(content[0], dict) and content[0].get("text"):
        return json.loads(content[0]["text"])
    return {}


# ---------------------------------------------------------------------------
# Scenario ①: Search parameter rejection BEFORE cache + default narrowing + stat stripping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_params",
    [
        {"meeting_scope": "institution"},
        {"meeting_scope": "personal"},
        {"meeting_scope": "all"},
        {"document_categories": ["institution_meetings"]},
        {"document_categories": ["personal_meetings"]},
        {"document_categories": ["expert_library"]},
        {"document_categories": ["meeting_minutes"]},
        {"document_categories": ["sell_side", "meeting_minutes"]},
        {"document_categories": ["third_party_reports"]},
        {"document_codes": ["summary"]},
        {"document_codes": ["institutionMeeting"]},
        {"document_codes": ["personalMeeting"]},
        {"document_codes": ["expert_summary"]},
        {"document_codes": ["composite"]},
        {"stock_group_ids": ["grp-1"]},
        {"own_reservations_only": True},
        {"own_reservations_only": "false"},
        {"optional_only": True},
        {"type_ids": ["personalMeeting"]},
        {"type_ids": ["personal_meeting"]},
        {"type_ids": ["institution_meeting"]},
    ],
)
async def test_external_search_forbidden_params_rejected_before_cache_and_upstream(
    tmp_path: Path,
    bad_params: dict[str, Any],
) -> None:
    ae, upstream_spy = _make_connector(tmp_path)
    orig_cache_get = ae.cache.get
    cache_get_spy = create_autospec(orig_cache_get, side_effect=orig_cache_get)
    ae.cache.get = cache_get_spy  # type: ignore[method-assign]

    internal_tok = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user="u_int", tier="internal"))
    try:
        if bad_params.get("meeting_scope") == "institution":
            await ae.call_tool(
                "search_library",
                {"query": "Rubin rack", "params": dict(bad_params)},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_int",
            )
    finally:
        CURRENT_CALLER_IDENTITY.reset(internal_tok)

    cache_get_spy.reset_mock()
    upstream_spy.reset_mock()

    ext_tok = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user="u_ext", tier="external"))
    try:
        res = await ae.call_tool(
            "search_library",
            {"query": "Rubin rack", "params": dict(bad_params)},
            active_caps=ACTIVE_CAPS,
            caller_key="user:u_ext",
        )
        assert res["ok"] is False
        assert res["status"] == "forbidden"
        assert res["error_code"] == "forbidden"
        assert res["http_status"] == 403
        assert res["retryable"] is False
        assert "无权访问" in res["error"]
        assert cache_get_spy.call_count == 0, "Forbidden search must be rejected BEFORE reading cache"
        assert upstream_spy.call_count == 0
    finally:
        CURRENT_CALLER_IDENTITY.reset(ext_tok)
        await ae.shutdown()


@pytest.mark.asyncio
async def test_external_transcript_forbidden_params_rejected_before_cache(tmp_path: Path) -> None:
    ae, upstream_spy = _make_connector(tmp_path)
    orig_cache_get = ae.cache.get
    cache_get_spy = create_autospec(orig_cache_get, side_effect=orig_cache_get)
    ae.cache.get = cache_get_spy  # type: ignore[method-assign]

    ext_tok = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user="u_ext", tier="external"))
    try:
        for bad_params in (
            {"meeting_scope": "institution"},
            {"stock_group_ids": ["g1"]},
            {"own_reservations_only": True},
            {"document_categories": ["institution_meetings"]},
            {"type_ids": ["personal_meeting"]},
        ):
            res = await ae.call_tool(
                "transcript",
                {"ticker": "NVDA", "params": bad_params},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_ext",
            )
            assert res["ok"] is False
            assert res["error_code"] == "forbidden"
            assert res["http_status"] == 403
            assert res["retryable"] is False
        assert cache_get_spy.call_count == 0
        assert upstream_spy.call_count == 0
    finally:
        CURRENT_CALLER_IDENTITY.reset(ext_tok)
        await ae.shutdown()


@pytest.mark.asyncio
async def test_external_search_narrows_from_forwarded_params_and_strips_unauthorized_stats(
    tmp_path: Path,
) -> None:
    seen_upstream_args: list[dict[str, Any]] = []
    only_unauthorized = [
        {
            "doc_id": "doc_inst_only",
            "title": "Internal Recording Only",
            "document_code": "summary",
            "type_id": TRANSCRIPT_TYPE_ID,
            "institution_meeting_flag": True,
            "personal_meeting_flag": False,
        }
    ]
    mixed_rows = [
        {
            "doc_id": "doc_foreign",
            "title": "Morgan Stanley NVDA Update",
            "document_code": "foreignReport",
            "institution_meeting_flag": False,
            "personal_meeting_flag": False,
        },
        {
            "doc_id": "doc_transcript_pub",
            "title": "NVDA Q3 Earnings Call",
            "document_code": "summary",
            "type_id": TRANSCRIPT_TYPE_ID,
            "institution_meeting_flag": False,
            "personal_meeting_flag": False,
        },
        {
            "doc_id": "doc_ancestor_trick",
            "title": "Child Meeting Under Transcript Ancestor",
            "document_code": "summary",
            "type_id": "CHILD_PRIVATE_TYPE",
            "type_full_id": f"{TRANSCRIPT_TYPE_ID}:CHILD_PRIVATE_TYPE",
            "institution_meeting_flag": False,
            "personal_meeting_flag": False,
        },
        {
            "doc_id": "doc_inst_leak",
            "title": "Internal Recording",
            "document_code": "summary",
            "type_id": TRANSCRIPT_TYPE_ID,
            "institution_meeting_flag": True,
            "personal_meeting_flag": False,
        },
        {
            "doc_id": "doc_personal_leak",
            "title": "Personal 1on1",
            "document_code": "chinaReport",
            "institution_meeting_flag": False,
            "personal_meeting_flag": True,
        },
        {
            "doc_id": "doc_expert_leak",
            "title": "Expert Note",
            "document_code": "expert_summary",
            "institution_meeting_flag": False,
            "personal_meeting_flag": False,
        },
    ]

    def _handler(op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        seen_upstream_args.append(dict(args))
        assert op == "search_library"
        if args.get("query") == "RestrictedOnly":
            return _search_payload(
                only_unauthorized,
                total_upstream=1,
                has_more=True,
                cursor="ae1:secret-cursor-restricted",
            )
        return _search_payload(
            mixed_rows,
            total_upstream=42,
            has_more=True,
            cursor="ae1:secret-cursor-mixed",
        )

    ae, _spy = _make_connector(tmp_path, _handler)
    ext_tok = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user="u_ext", tier="external"))
    try:
        # 1) Top-level document_categories (not inside params) MUST NOT bypass default narrowing of params!
        res = await ae.call_tool(
            "search_library",
            {
                "query": "NVDA",
                "document_categories": ["sell_side"],
                "start": "2026-11-01",
                "end": "2026-12-01",
                "limit": 10,
            },
            active_caps=ACTIVE_CAPS,
            caller_key="user:u_ext",
        )
        assert res["ok"] is True
        assert seen_upstream_args[0]["document_categories"] == list(EXTERNAL_DEFAULT_DOCUMENT_CATEGORIES)
        returned_ids = [r["doc_id"] for r in res["results"]]
        assert returned_ids == ["doc_foreign", "doc_transcript_pub"]
        assert res["returned"] == 2
        for forbidden_stat in ("total_upstream", "total", "has_more", "cursor"):
            assert forbidden_stat not in res
            assert forbidden_stat not in res["data"]["structuredContent"]
        assert [r["doc_id"] for r in res["data"]["structuredContent"]["results"]] == returned_ids
        assert [s["document_id"] for s in res["_sources"]] == [
            "alphaengine:doc_foreign",
            "alphaengine:doc_transcript_pub",
        ]

        # 2) Upstream matches 1 restricted doc only (with has_more=True & cursor) -> empty results, NO pagination/stats!
        res_empty = await ae.call_tool(
            "search_library",
            {"query": "RestrictedOnly", "start": "2026-11-01", "end": "2026-12-01"},
            active_caps=ACTIVE_CAPS,
            caller_key="user:u_ext",
        )
        assert res_empty["ok"] is True
        assert res_empty["results"] == []
        assert res_empty["returned"] == 0
        for forbidden_stat in ("total_upstream", "total", "has_more", "cursor"):
            assert forbidden_stat not in res_empty
            assert forbidden_stat not in res_empty["data"]["structuredContent"]
        assert "_sources" not in res_empty
    finally:
        CURRENT_CALLER_IDENTITY.reset(ext_tok)
        await ae.shutdown()


# ---------------------------------------------------------------------------
# Isolated external vs internal cache & singleflight (Codex 1, 6 + Grok)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pre_upgrade_legacy_team_cache_unreachable_by_external_on_hit_and_stale(
    tmp_path: Path,
) -> None:
    """Pre-upgrade transcript/search cache entries (saved under team scope without classification/flags)
    MUST NOT be served to external callers on cache hit OR breaker-open stale fallback."""
    pub_tr_row = {
        "doc_id": "tr_pub_live",
        "title": "NVIDIA Q3 FY26 Earnings Call",
        "publish_time": "2026-11-20",
        "type_id": TRANSCRIPT_TYPE_ID,
        "institution_meeting_flag": False,
        "personal_meeting_flag": False,
    }
    inst_tr_row = {
        "doc_id": "tr_inst_live",
        "title": "NVIDIA Q3 FY26 Earnings Call Internal",
        "publish_time": "2026-11-21",
        "type_id": TRANSCRIPT_TYPE_ID,
        "institution_meeting_flag": True,
        "personal_meeting_flag": False,
    }

    def _handler(_op: str, _args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        return _search_payload([pub_tr_row, inst_tr_row])

    ae, upstream_spy = _make_connector(tmp_path, _handler)
    try:
        # Simulate pre-upgrade v4 + v3 "team" transcript cache containing an internal meeting WITHOUT flags!
        tr_args = {
            "ticker": "NVDA",
            "query": "",
            "start": "2026-11-01",
            "end": "2026-12-01",
            "limit": 4,
            "params": {},
        }
        legacy_plan = _ae_cache.prepare_alphaengine_search_request(
            tr_args,
            op=_ae_cache.OP_TRANSCRIPT,
            caller_tier="internal",
        )
        pre_upgrade_payload = {
            "ok": True,
            "status": "ok",
            "data": {
                "ok": True,
                "source": "alphaengine",
                "type_id": TRANSCRIPT_TYPE_ID,
                "names_matched": ["NVIDIA"],
                "coverage": {"complete": True, "warnings": []},
                "transcripts": [
                    {
                        "doc_id": "legacy_inst_meeting_no_flags",
                        "title": "NVIDIA Q3 FY26 Earnings Call Private Recording",
                        "publish_time": "2026-11-21",
                        "kind": "company_call",
                    }
                ],
            },
            "returned": 1,
        }
        for key in (legacy_plan.cache_key, legacy_plan.legacy_cache_key):
            await ae.cache.put(
                cache_key=key,
                base_key=legacy_plan.base_key,
                op=_ae_cache.OP_TRANSCRIPT,
                user_scope="team",
                req_limit=4,
                result_count=1,
                has_more=False,
                payload=pre_upgrade_payload,
                date_to="2026-12-01",
            )

        # 1) Breaker open -> external stale fallback MUST NOT read legacy "team" cache!
        ae.breaker.record_quota_failure("HTTP 429")
        ext_tok = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user="u_ext", tier="external"))
        try:
            r_stale_ext = await ae.call_tool(
                "transcript",
                {"ticker": "NVDA", "start": "2026-11-01", "end": "2026-12-01"},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_ext",
            )
            assert r_stale_ext["ok"] is False
            assert r_stale_ext["error_code"] == "breaker_open"
            assert "legacy_inst_meeting_no_flags" not in json.dumps(r_stale_ext)
        finally:
            CURRENT_CALLER_IDENTITY.reset(ext_tok)

        # 2) Breaker closed -> external normal call misses legacy "team" cache, hits upstream, filters out inst row
        ae.breaker.record_success()
        ext_tok = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user="u_ext", tier="external"))
        try:
            r_ext = await ae.call_tool(
                "transcript",
                {"ticker": "NVDA", "start": "2026-11-01", "end": "2026-12-01"},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_ext",
            )
            assert r_ext["ok"] is True
            assert upstream_spy.call_count == 1
            assert [t["doc_id"] for t in r_ext["data"]["transcripts"]] == ["tr_pub_live"]
            assert r_ext["data"]["coverage"]["records_scanned"] == 1
        finally:
            CURRENT_CALLER_IDENTITY.reset(ext_tok)
    finally:
        await ae.shutdown()


@pytest.mark.asyncio
async def test_external_first_transcript_and_search_never_pollute_internal_results(
    tmp_path: Path,
) -> None:
    """When external initiates transcript/search first (concurrent singleflight OR cached),
    internal caller MUST still receive complete unfiltered results."""
    gate = asyncio.Event()
    tr_rows = [
        {
            "doc_id": "tr_pub",
            "title": "NVIDIA Q3 FY26 Earnings Call",
            "publish_time": "2026-11-20",
            "type_id": TRANSCRIPT_TYPE_ID,
            "institution_meeting_flag": False,
            "personal_meeting_flag": False,
        },
        {
            "doc_id": "tr_inst",
            "title": "NVIDIA Q3 FY26 Earnings Call Internal",
            "publish_time": "2026-11-21",
            "type_id": TRANSCRIPT_TYPE_ID,
            "institution_meeting_flag": True,
            "personal_meeting_flag": False,
        },
    ]
    search_rows = [
        {"doc_id": "pub_sell", "title": "GS Report", "document_code": "comment"},
        {"doc_id": "inst_sell", "title": "Inst Note", "document_code": "summary", "institution_meeting_flag": True},
    ]

    async def _handler(_op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        await gate.wait()
        if args.get("type_ids") == [TRANSCRIPT_TYPE_ID]:
            return _search_payload(tr_rows)
        return _search_payload(search_rows, total_upstream=2)

    ae, upstream_spy = _make_connector(tmp_path, _handler)
    try:
        # 1) Concurrent singleflight on transcript: external starts first, internal starts while in flight
        async def _call_tr(tier: str) -> dict[str, Any]:
            tok = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user=f"u_{tier}", tier=tier))
            try:
                return await ae.call_tool(
                    "transcript",
                    {"ticker": "NVDA", "start": "2026-11-01", "end": "2026-12-01"},
                    active_caps=ACTIVE_CAPS,
                    caller_key=f"user:u_{tier}",
                )
            finally:
                CURRENT_CALLER_IDENTITY.reset(tok)

        t_ext = asyncio.create_task(_call_tr("external"))
        await asyncio.sleep(0.03)
        t_int = asyncio.create_task(_call_tr("internal"))
        await asyncio.sleep(0.03)
        gate.set()
        r_ext, r_int = await asyncio.gather(t_ext, t_int)

        assert [t["doc_id"] for t in r_ext["data"]["transcripts"]] == ["tr_pub"]
        assert [t["doc_id"] for t in r_int["data"]["transcripts"]] == ["tr_inst", "tr_pub"]
        assert upstream_spy.call_count == 2  # Separate external & internal singleflight keys!

        # 2) Subsequent external call hits external cache (filtered); subsequent internal call hits internal cache (full)
        r_ext_hit = await _call_tr("external")
        r_int_hit = await _call_tr("internal")
        assert (r_ext_hit.get("_bridge_cache") or {}).get("status") == "hit"
        assert (r_int_hit.get("_bridge_cache") or {}).get("status") == "hit"
        assert [t["doc_id"] for t in r_ext_hit["data"]["transcripts"]] == ["tr_pub"]
        assert [t["doc_id"] for t in r_int_hit["data"]["transcripts"]] == ["tr_inst", "tr_pub"]
        assert upstream_spy.call_count == 2

        # 3) External search_library first -> internal search_library with same params still gets full results & total_upstream
        ext_tok = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user="u_ext", tier="external"))
        try:
            s_ext = await ae.call_tool(
                "search_library",
                {"query": "HBM4", "params": {"document_categories": ["sell_side"]}},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_ext",
            )
            assert [r["doc_id"] for r in s_ext["results"]] == ["pub_sell"]
            assert "total_upstream" not in s_ext
        finally:
            CURRENT_CALLER_IDENTITY.reset(ext_tok)

        int_tok = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user="u_int", tier="internal"))
        try:
            s_int = await ae.call_tool(
                "search_library",
                {"query": "HBM4", "params": {"document_categories": ["sell_side"]}},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_int",
            )
            assert [r["doc_id"] for r in s_int["results"]] == ["pub_sell", "inst_sell"]
            assert s_int["total_upstream"] == 2
        finally:
            CURRENT_CALLER_IDENTITY.reset(int_tok)
    finally:
        await ae.shutdown()


# ---------------------------------------------------------------------------
# Strict transcript row verification for external callers (Round 3 Item 3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_external_transcript_drops_rows_missing_actual_type_id_or_explicit_false_flags(
    tmp_path: Path,
) -> None:
    tr_rows = [
        {
            "doc_id": "tr_valid_pub",
            "title": "NVIDIA Q3 FY26 Earnings Call",
            "publish_time": "2026-11-20",
            "type_id": TRANSCRIPT_TYPE_ID,
            "institution_meeting_flag": False,
            "personal_meeting_flag": False,
        },
        {
            "doc_id": "tr_missing_type_id",
            "title": "NVIDIA Q2 FY26 Earnings Call Missing Type",
            "publish_time": "2026-11-19",
            "type_full_id": f"{TRANSCRIPT_TYPE_ID}:CHILD_MEETING",
            "institution_meeting_flag": False,
            "personal_meeting_flag": False,
        },
        {
            "doc_id": "tr_no_classification_at_all",
            "title": "NVIDIA Q1 FY26 Earnings Call Unclassified",
            "publish_time": "2026-11-18",
        },
        {
            "doc_id": "tr_missing_personal_flag",
            "title": "NVIDIA Q4 FY25 Earnings Call Missing Flag",
            "publish_time": "2026-11-17",
            "type_id": TRANSCRIPT_TYPE_ID,
            "institution_meeting_flag": False,
        },
        {
            "doc_id": "tr_missing_inst_flag",
            "title": "NVIDIA Q3 FY25 Earnings Call Missing Inst Flag",
            "publish_time": "2026-11-16",
            "type_id": TRANSCRIPT_TYPE_ID,
            "personal_meeting_flag": False,
        },
    ]

    page_idx = [0]

    def _handler(_op: str, _args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        page_idx[0] += 1
        rows = tr_rows if page_idx[0] == 1 else []
        return _search_payload(rows, has_more=True, cursor="ae1:tr-cursor-1")

    ae, _spy = _make_connector(tmp_path, _handler)
    ext_tok = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user="u_ext", tier="external"))
    try:
        res = await ae.call_tool(
            "transcript",
            {"ticker": "NVDA", "start": "2026-11-01", "end": "2026-12-01", "limit": 10},
            active_caps=ACTIVE_CAPS,
            caller_key="user:u_ext",
        )
        assert res["ok"] is True
        assert [t["doc_id"] for t in res["data"]["transcripts"]] == ["tr_valid_pub"]
        assert res["data"]["coverage"]["records_scanned"] == 1
        assert "continuation_params" not in res["data"]["coverage"]
        assert "ae1:tr-cursor-1" not in json.dumps(res)
    finally:
        CURRENT_CALLER_IDENTITY.reset(ext_tok)
        await ae.shutdown()


# ---------------------------------------------------------------------------
# Session soft reminder completely disabled for external callers (Round 3 Item 2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_external_session_soft_reminder_disabled_neither_reads_nor_writes(
    tmp_path: Path,
) -> None:
    def _handler(_op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        q = str(args.get("query") or "")
        if "InternalSecret" in q:
            return _search_payload(
                [
                    {
                        "doc_id": "inst_secret_doc",
                        "title": "Internal Secret NVDA Meeting",
                        "publish_time": "2026-12-01",
                        "document_code": "summary",
                        "institution_meeting_flag": True,
                    }
                ]
            )
        return _search_payload(
            [
                {
                    "doc_id": f"pub_{q}",
                    "title": f"NVDA Public Report {q}",
                    "publish_time": "2026-12-02",
                    "document_code": "foreignReport",
                }
            ]
        )

    ae, _spy = _make_connector(tmp_path, _handler)
    orig_record = ae.company_tracker.record_and_evaluate
    tracker_spy = create_autospec(orig_record, side_effect=orig_record)
    ae.company_tracker.record_and_evaluate = tracker_spy  # type: ignore[method-assign]
    try:
        # 1) External searches in th-ext-first MUST NOT read or write company_tracker
        ext_first_tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u_user", workspace="ws-shared", thread="th-ext-first", tier="external")
        )
        try:
            for q in ("NVDA Query One", "NVDA Query Two", "NVDA Query One"):
                r_ext0 = await ae.call_tool(
                    "search_library",
                    {"query": q},
                    active_caps=ACTIVE_CAPS,
                    caller_key="user:u_user",
                )
                assert r_ext0["ok"] is True
                assert "advice" not in r_ext0
                assert "advice_previous_docs" not in r_ext0
        finally:
            CURRENT_CALLER_IDENTITY.reset(ext_first_tok)
        assert tracker_spy.call_count == 0, "External calls must not read or write session soft reminder state"

        # Internal first search in th-ext-first is unaffected by prior external calls (no repeat/3rd-query advice!)
        int_clean_tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u_user", workspace="ws-shared", thread="th-ext-first", tier="internal")
        )
        try:
            r_int_clean = await ae.call_tool(
                "search_library",
                {"query": "NVDA Query One"},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_user",
            )
            assert r_int_clean["ok"] is True
            assert "advice" not in r_int_clean
            assert "advice_previous_docs" not in r_int_clean
        finally:
            CURRENT_CALLER_IDENTITY.reset(int_clean_tok)

        # 2) Internal caller searches NVDA twice in th-shared, then downgraded to external:
        #    neither repeat query nor 3rd distinct query returns `advice` or `advice_previous_docs`!
        int_tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u_user", workspace="ws-shared", thread="th-shared", tier="internal")
        )
        try:
            await ae.call_tool(
                "search_library",
                {"query": "NVDA InternalSecret A", "params": {"meeting_scope": "institution"}},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_user",
            )
            await ae.call_tool(
                "search_library",
                {"query": "NVDA InternalSecret B", "params": {"meeting_scope": "institution"}},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_user",
            )
        finally:
            CURRENT_CALLER_IDENTITY.reset(int_tok)

        tracker_spy.reset_mock()
        ext_tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u_user", workspace="ws-shared", thread="th-shared", tier="external")
        )
        try:
            for q in ("NVDA InternalSecret A", "NVDA Public Query C"):
                r_ext = await ae.call_tool(
                    "search_library",
                    {"query": q},
                    active_caps=ACTIVE_CAPS,
                    caller_key="user:u_user",
                )
                assert r_ext["ok"] is True
                assert "advice" not in r_ext
                assert "advice_previous_docs" not in r_ext
                assert "inst_secret_doc" not in json.dumps(r_ext, ensure_ascii=False)
        finally:
            CURRENT_CALLER_IDENTITY.reset(ext_tok)
        assert tracker_spy.call_count == 0
    finally:
        await ae.shutdown()


# ---------------------------------------------------------------------------
# Federated AlphaEngine leg (forbidden params + narrowing + no total_upstream)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_federated_alphaengine_leg_enforces_external_allowlist_and_strips_stats(
    tmp_path: Path,
) -> None:
    seen_args: list[dict[str, Any]] = []
    mixed_rows = [
        {"doc_id": "fed_pub", "title": "Public Sell-Side", "document_code": "chinaReport"},
        {"doc_id": "fed_inst", "title": "Inst Meeting", "document_code": "summary", "institution_meeting_flag": True},
    ]

    def _handler(_op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        seen_args.append(dict(args))
        return _search_payload(mixed_rows, total_upstream=9, has_more=True, cursor="ae1:fed-cur-9")

    ae, upstream_spy = _make_connector(tmp_path, _handler)
    app, _rt = _build_host_app_with_ae(tmp_path, ae)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            r_forbid = await client.post(
                "/mcp/federated",
                headers=_mcp_headers(tier="external"),
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "search",
                        "arguments": {
                            "query": "NVDA",
                            "params": {"sources": ["alphaengine"], "meeting_scope": "institution"},
                        },
                    },
                },
            )
            assert r_forbid.status_code == 200
            sc_forbid = _parse_mcp_payload(r_forbid)
            assert sc_forbid["source_status"]["alphaengine"]["status"] == "forbidden"
            assert sc_forbid["alphaengine"]["results"] == []
            assert upstream_spy.call_count == 0

            r_ok = await client.post(
                "/mcp/federated",
                headers=_mcp_headers(tier="external"),
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "search",
                        "arguments": {"query": "NVDA", "params": {"sources": ["alphaengine"]}},
                    },
                },
            )
            assert r_ok.status_code == 200
            sc_ok = _parse_mcp_payload(r_ok)
            assert seen_args[-1]["document_categories"] == list(EXTERNAL_DEFAULT_DOCUMENT_CATEGORIES)
            assert [r["doc_id"] for r in sc_ok["alphaengine"]["results"]] == ["fed_pub"]
            assert sc_ok["alphaengine"]["count"] == 1
            for forbidden_stat in ("total_upstream", "has_more", "cursor"):
                assert forbidden_stat not in sc_ok["alphaengine"]
    finally:
        await ae.shutdown()


# ---------------------------------------------------------------------------
# Scenario ②: get_document (public mode, actual type_id only) & 403 on info/attachments
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "doc_meta",
    [
        {"doc_id": "d_inst", "document_code": "summary", "institution_meeting_flag": True},
        {"doc_id": "d_pers", "document_code": "summary", "personal_meeting_flag": True},
        {"doc_id": "d_inst_tr", "document_code": "summary", "type_id": TRANSCRIPT_TYPE_ID, "institution_meeting_flag": True},
        {"doc_id": "d_ancestor_only", "document_code": "summary", "type_id": "CHILD_MEETING", "type_full_id": f"{TRANSCRIPT_TYPE_ID}:CHILD_MEETING"},
        {"doc_id": "d_expert", "document_code": "expert_summary", "institution_meeting_flag": False},
        {"doc_id": "d_minutes", "document_code": "summary", "type_id": "OTHER_TYPE", "institution_meeting_flag": False},
        {"doc_id": "d_tr_missing_flag", "document_code": "summary", "type_id": TRANSCRIPT_TYPE_ID, "institution_meeting_flag": False},
        {"doc_id": "d_unclassified", "title": "Missing Code And Type"},
    ],
)
async def test_external_get_document_rejects_non_allowlisted_and_forces_public_mode(
    tmp_path: Path,
    doc_meta: dict[str, Any],
) -> None:
    seen_calls: list[tuple[str, dict[str, Any]]] = []

    def _handler(op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        seen_calls.append((op, dict(args)))
        return {
            "ok": True,
            "status": "ok",
            "data": {"structuredContent": {"metadata": dict(doc_meta), "text": "SECRET BODY", "returned_chars": 11}},
        }

    ae, _spy = _make_connector(tmp_path, _handler)
    ext_tok = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user="u_ext", tier="external"))
    try:
        res = await ae.call_tool(
            "get_document",
            {"doc_id": doc_meta["doc_id"], "params": {"mode": "private"}},
            active_caps=ACTIVE_CAPS,
            caller_key="user:u_ext",
        )
        assert res["ok"] is False
        assert res["status"] == "forbidden"
        assert res["error_code"] == "forbidden"
        assert res["http_status"] == 403
        assert res["retryable"] is False
        assert "SECRET BODY" not in json.dumps(res, ensure_ascii=False)
        assert seen_calls[-1] == ("get_document", {"doc_id": doc_meta["doc_id"], "mode": "public"})
        assert not (tmp_path / "bridge_usage.json").exists()
    finally:
        CURRENT_CALLER_IDENTITY.reset(ext_tok)
        await ae.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "allowed_meta",
    [
        {"doc_id": "d_comment", "document_code": "comment", "institution_meeting_flag": False},
        {"doc_id": "d_china", "code": "chinaReport", "personal_meeting_flag": False},
        {"doc_id": "d_foreign", "document_code": "foreignReport"},
        {"doc_id": "d_tr", "document_code": "summary", "type_id": TRANSCRIPT_TYPE_ID, "institution_meeting_flag": False, "personal_meeting_flag": False},
    ],
)
async def test_external_get_document_allows_public_sell_side_and_transcript_without_first_open(
    tmp_path: Path,
    allowed_meta: dict[str, Any],
) -> None:
    seen_calls: list[tuple[str, dict[str, Any]]] = []

    def _handler(op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        seen_calls.append((op, dict(args)))
        return {
            "ok": True,
            "status": "ok",
            "data": {"structuredContent": {"metadata": dict(allowed_meta), "text": "PUBLIC TEXT", "returned_chars": 11}},
        }

    ae, _spy = _make_connector(tmp_path, _handler)
    try:
        # Internal reads the public doc first -> internal gets first_open=True
        int_tok = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user="u_int", tier="internal"))
        try:
            r_int = await ae.call_tool(
                "get_document",
                {"doc_id": allowed_meta["doc_id"]},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_int",
            )
            assert r_int["ok"] is True
            assert r_int["first_open"] is True
        finally:
            CURRENT_CALLER_IDENTITY.reset(int_tok)

        # External reads the same public doc -> allowed with mode=public, NO first_open leaked!
        ext_tok = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user="u_ext", tier="external"))
        try:
            r_doc = await ae.call_tool(
                "get_document",
                {"doc_id": allowed_meta["doc_id"], "params": {"mode": "auto"}},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_ext",
            )
            assert r_doc["ok"] is True
            assert "first_open" not in r_doc
            assert seen_calls[-1] == ("get_document", {"doc_id": allowed_meta["doc_id"], "mode": "public"})
        finally:
            CURRENT_CALLER_IDENTITY.reset(ext_tok)
    finally:
        await ae.shutdown()


# ---------------------------------------------------------------------------
# Scenario ③: Positive allowlist for tools & filters + upstream_categories sanitization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_external_positive_tool_and_filter_allowlists_and_list_filters_sanitized(
    tmp_path: Path,
) -> None:
    seen_filter_args: list[dict[str, Any]] = []

    def _handler(op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        assert op == "list_filters"
        seen_filter_args.append(dict(args))
        ft = args.get("filter_type")
        if ft == "categories":
            return {
                "ok": True,
                "status": "ok",
                "data": {
                    "structuredContent": {
                        "categories": [
                            {"id": "sell_side", "label": "卖方观点", "document_codes": ["comment", "chinaReport", "foreignReport"], "show": True},
                            {"id": "foreign_report", "label": "海外研报", "document_codes": ["foreignReport"]},
                            {"id": "institution_meetings", "label": "本机构录制会议", "document_codes": ["institutionMeeting"], "show": True},
                            {"id": "personal_meetings", "label": "个人录制会议", "document_codes": ["personalMeeting"]},
                            {"id": "expert_library", "label": "专家库", "document_codes": ["expert_summary"]},
                            {"id": "meeting_minutes", "label": "会议纪要", "document_codes": ["summary"]},
                            {"id": "future_unlisted_category", "label": "未来新分类", "document_codes": ["futureCode"]},
                        ]
                    }
                },
            }
        if ft == "upstream_categories":
            return {
                "ok": True,
                "status": "ok",
                "data": {
                    "structuredContent": {
                        "upstream_categories": [
                            {"key": "chinaReport", "value": "国内研报", "show": True},
                            {"key": "foreignReport", "value": "海外研报", "show": True},
                            {"key": "institutionMeeting", "value": "本机构录制会议", "show": True},
                            {"key": "expert_summary", "value": "专家库", "show": False},
                            {"key": "future_unlisted_code", "value": "未来新码", "show": True},
                        ],
                        "total": 5,
                        "offset": 0,
                        "returned": 5,
                        "next_offset": None,
                    }
                },
            }
        if ft == "document_types":
            return {
                "ok": True,
                "status": "ok",
                "data": {
                    "structuredContent": {
                        "document_code": args.get("document_code"),
                        "document_types": [{"type_id": "t_broker", "type_name": "公司深度"}],
                        "total": 1,
                        "returned": 1,
                    }
                },
            }
        return {"ok": True, "status": "ok", "data": {"structuredContent": {}}}

    ae, upstream_spy = _make_connector(tmp_path, _handler)
    ext_tok = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user="u_ext", tier="external"))
    try:
        # Every operation outside EXTERNAL_ALLOWED_OPERATIONS is 403 (including get_document_info & list_attachments!)
        disallowed_ops = (set(ALPHAENGINE_OPERATIONS) - EXTERNAL_ALLOWED_OPERATIONS) | {"status"}
        assert {"get_document_info", "list_attachments", "auth_status", "book_institution_meeting", "list_recording_tasks", "get_recording_status", "get_recording_task"} <= disallowed_ops
        for op in sorted(disallowed_ops):
            res_op = await ae.call_tool(
                op,
                {"doc_id": "d_1", "read_only": True, "roadshow_id": "rs-1"},
                active_caps=ACTIVE_CAPS,
            )
            assert res_op["ok"] is False
            assert res_op["status"] == "forbidden"
            assert res_op["error_code"] == "forbidden"
            assert res_op["http_status"] == 403
            assert res_op["retryable"] is False

        # Every filter_type outside EXTERNAL_ALLOWED_FILTER_TYPES is 403 (watchlist_groups, watchlist_stocks, unknown types)
        for ftype in (*(set(VALID_FILTER_TYPES) - EXTERNAL_ALLOWED_FILTER_TYPES), "future_private_dict"):
            res_ft = await ae.call_tool(
                "list_filters",
                {"filter_type": ftype},
                active_caps=ACTIVE_CAPS,
            )
            assert res_ft["ok"] is False
            assert res_ft["error_code"] == "forbidden"
            assert res_ft["http_status"] == 403
            assert res_ft["retryable"] is False

        # document_types rejects non-allowlisted document_code (composite, summary, institutionMeeting, expert_summary)
        for bad_dc in ("composite", "summary", "institutionMeeting", "personalMeeting", "expert_summary"):
            res_dc = await ae.call_tool(
                "list_filters",
                {"filter_type": "document_types", "params": {"document_code": bad_dc}},
                active_caps=ACTIVE_CAPS,
            )
            assert res_dc["ok"] is False
            assert res_dc["error_code"] == "forbidden"
            assert res_dc["http_status"] == 403

        assert upstream_spy.call_count == 0

        # Default list_filters() (omitted filter_type -> categories): only allowlisted categories, no `show`
        r_cat = await ae.call_tool("list_filters", {}, active_caps=ACTIVE_CAPS)
        assert r_cat["ok"] is True
        cat_items = r_cat["data"]["structuredContent"]["categories"]
        assert [c["id"] for c in cat_items] == ["sell_side", "foreign_report"]
        assert all(c["id"] in EXTERNAL_ALLOWED_DOCUMENT_CATEGORIES for c in cat_items)
        assert all("show" not in c for c in cat_items)

        # upstream_categories: strips `show` and keeps only EXTERNAL_ALLOWED_DOCUMENT_CODES (drops unlisted)
        r_uc = await ae.call_tool(
            "list_filters",
            {"filter_type": "upstream_categories"},
            active_caps=ACTIVE_CAPS,
        )
        assert r_uc["ok"] is True
        sc_uc = r_uc["data"]["structuredContent"]
        assert [c["key"] for c in sc_uc["upstream_categories"]] == ["chinaReport", "foreignReport"]
        assert all("show" not in c for c in sc_uc["upstream_categories"])
        assert all(c["key"] in EXTERNAL_ALLOWED_DOCUMENT_CODES for c in sc_uc["upstream_categories"])
        assert sc_uc["returned"] == 2
        assert "total" not in sc_uc
        assert "offset" not in sc_uc
        assert "next_offset" not in sc_uc

        # document_types omitting document_code -> defaults to EXTERNAL_DEFAULT_DOCUMENT_CODE (inside allowlist)
        r_dt_def = await ae.call_tool(
            "list_filters",
            {"filter_type": "document_types"},
            active_caps=ACTIVE_CAPS,
        )
        assert r_dt_def["ok"] is True
        assert seen_filter_args[-1]["document_code"] == EXTERNAL_DEFAULT_DOCUMENT_CODE
        assert EXTERNAL_DEFAULT_DOCUMENT_CODE in EXTERNAL_ALLOWED_DOCUMENT_CODES

        # document_types with allowlisted document_code -> forwarded as-is
        r_dt_ok = await ae.call_tool(
            "list_filters",
            {"filter_type": "document_types", "params": {"document_code": "foreignReport"}},
            active_caps=ACTIVE_CAPS,
        )
        assert r_dt_ok["ok"] is True
        assert seen_filter_args[-1]["document_code"] == "foreignReport"
    finally:
        CURRENT_CALLER_IDENTITY.reset(ext_tok)
        await ae.shutdown()


@pytest.mark.asyncio
async def test_mcp_tools_list_reflects_positive_allowlist_for_external_and_full_for_internal(
    tmp_path: Path,
) -> None:
    ae, _spy = _make_connector(tmp_path)
    app, _rt = _build_host_app_with_ae(tmp_path, ae)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            r_ext = await client.post(
                "/mcp/alphaengine",
                headers=_mcp_headers(tier="external"),
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            assert r_ext.status_code == 200
            ext_tools = r_ext.json()["result"]["tools"]
            assert {t["name"] for t in ext_tools} == EXTERNAL_ALLOWED_OPERATIONS
            ext_lf = next(t for t in ext_tools if t["name"] == "list_filters")
            assert set(ext_lf["inputSchema"]["properties"]["filter_type"]["enum"]) == EXTERNAL_ALLOWED_FILTER_TYPES
            for ft in EXTERNAL_ALLOWED_FILTER_TYPES:
                assert ft in ext_lf["description"]
            for hidden_ft in set(VALID_FILTER_TYPES) - EXTERNAL_ALLOWED_FILTER_TYPES:
                assert hidden_ft not in ext_lf["description"]

            r_int = await client.post(
                "/mcp/alphaengine",
                headers=_mcp_headers(tier="internal"),
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert r_int.status_code == 200
            int_tools = r_int.json()["result"]["tools"]
            assert {t["name"] for t in int_tools} == set(ALPHAENGINE_OPERATIONS) | {"transcript"}
            int_lf = next(t for t in int_tools if t["name"] == "list_filters")
            assert set(int_lf["inputSchema"]["properties"]["filter_type"]["enum"]) == set(VALID_FILTER_TYPES)
    finally:
        await ae.shutdown()


# ---------------------------------------------------------------------------
# Scenario ④: Unsigned or invalid-signature callers get external (never internal) permissions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_headers",
    [
        _mcp_headers(),
        _mcp_headers(raw_caller_token="forged.invalid_sig"),
        _mcp_headers(tier="admin", include_scope=False),
    ],
)
async def test_unsigned_or_invalid_signature_gets_external_permissions_never_internal(
    tmp_path: Path,
    bad_headers: dict[str, str],
) -> None:
    seen_args: list[tuple[str, dict[str, Any]]] = []
    mixed_rows = [
        {"doc_id": "pub_1", "title": "Public Report", "document_code": "foreignReport"},
        {"doc_id": "inst_1", "title": "Internal Call", "document_code": "summary", "institution_meeting_flag": True},
    ]

    def _handler(op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        seen_args.append((op, dict(args)))
        if op == "search_library":
            return _search_payload(mixed_rows, total_upstream=2)
        if op == "get_document":
            return {
                "ok": True,
                "status": "ok",
                "data": {
                    "structuredContent": {
                        "metadata": {"doc_id": "inst_1", "document_code": "summary", "institution_meeting_flag": True},
                        "text": "PRIVATE TRANSCRIPT",
                        "returned_chars": 18,
                    }
                },
            }
        return {"ok": True, "status": "ok", "data": {"structuredContent": {}}}

    ae, _spy = _make_connector(tmp_path, _handler)
    app, _rt = _build_host_app_with_ae(tmp_path, ae)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            r_list = await client.post(
                "/mcp/alphaengine",
                headers=bad_headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            assert r_list.status_code == 200
            assert {t["name"] for t in r_list.json()["result"]["tools"]} == EXTERNAL_ALLOWED_OPERATIONS

            for call_id, name, arguments in (
                (2, "search_library", {"query": "NVDA", "params": {"meeting_scope": "institution"}}),
                (3, "auth_status", {"read_only": True}),
                (4, "list_filters", {"filter_type": "watchlist_groups"}),
                (5, "get_document_info", {"doc_id": "inst_1"}),
                (6, "list_attachments", {"doc_id": "inst_1"}),
                (7, "get_document", {"doc_id": "inst_1", "params": {"mode": "private"}}),
            ):
                r = await client.post(
                    "/mcp/alphaengine",
                    headers=bad_headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": call_id,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    },
                )
                assert r.status_code == 403, f"Expected 403 for unsigned {name}"
                assert _parse_mcp_payload(r)["error_code"] == "forbidden"

            assert seen_args[-1] == ("get_document", {"doc_id": "inst_1", "mode": "public"})

            r_pub = await client.post(
                "/mcp/alphaengine",
                headers=bad_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {"name": "search_library", "arguments": {"query": "NVDA"}},
                },
            )
            assert r_pub.status_code == 200
            sc_pub = _parse_mcp_payload(r_pub)
            assert sc_pub["ok"] is True
            assert [r["doc_id"] for r in sc_pub["results"]] == ["pub_1"]
            assert "total_upstream" not in sc_pub
            assert seen_args[-1][1]["document_categories"] == list(EXTERNAL_DEFAULT_DOCUMENT_CATEGORIES)
    finally:
        await ae.shutdown()


# ---------------------------------------------------------------------------
# Internal & Admin callers remain completely unaffected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["internal", "admin"])
async def test_internal_and_admin_callers_unaffected(tmp_path: Path, tier: str) -> None:
    seen_calls: list[tuple[str, dict[str, Any]]] = []
    inst_row = {
        "doc_id": "inst_99",
        "title": "Internal Recording",
        "document_code": "summary",
        "institution_meeting_flag": True,
    }

    def _handler(op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        seen_calls.append((op, dict(args)))
        if op == "search_library":
            return _search_payload([inst_row], total_upstream=7)
        if op == "get_document":
            return {
                "ok": True,
                "status": "ok",
                "data": {"structuredContent": {"metadata": inst_row, "text": "INTERNAL BODY", "returned_chars": 13}},
            }
        if op == "list_filters" and args.get("filter_type") == "upstream_categories":
            return {
                "ok": True,
                "status": "ok",
                "data": {
                    "structuredContent": {
                        "upstream_categories": [{"key": "institutionMeeting", "show": True}],
                        "total": 1,
                        "returned": 1,
                    }
                },
            }
        return {"ok": True, "status": "ok", "data": {"structuredContent": {"authenticated": True}}}

    ae, _spy = _make_connector(tmp_path, _handler)
    app, _rt = _build_host_app_with_ae(tmp_path, ae)
    hdrs = _mcp_headers(tier=tier)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            r_s = await client.post(
                "/mcp/alphaengine",
                headers=hdrs,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "search_library",
                        "arguments": {
                            "query": "NVDA",
                            "params": {"meeting_scope": "institution", "stock_group_ids": ["g1"]},
                        },
                    },
                },
            )
            assert r_s.status_code == 200
            sc_s = _parse_mcp_payload(r_s)
            assert sc_s["ok"] is True
            assert [r["doc_id"] for r in sc_s["results"]] == ["inst_99"]
            assert sc_s["total_upstream"] == 7
            assert "document_categories" not in seen_calls[-1][1]

            r_d = await client.post(
                "/mcp/alphaengine",
                headers=hdrs,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "get_document", "arguments": {"doc_id": "inst_99", "params": {"mode": "private"}}},
                },
            )
            assert r_d.status_code == 200 and _parse_mcp_payload(r_d)["ok"] is True
            assert seen_calls[-1] == ("get_document", {"doc_id": "inst_99", "mode": "private"})

            for req_id, name, arguments in (
                (3, "get_document_info", {"doc_id": "inst_99"}),
                (4, "list_attachments", {"doc_id": "inst_99"}),
                (5, "list_filters", {"filter_type": "watchlist_groups"}),
                (6, "auth_status", {"read_only": True}),
                (7, "list_recording_tasks", {}),
            ):
                r = await client.post(
                    "/mcp/alphaengine",
                    headers=hdrs,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    },
                )
                assert r.status_code == 200 and _parse_mcp_payload(r)["ok"] is True

            r_uc = await client.post(
                "/mcp/alphaengine",
                headers=hdrs,
                json={
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {"name": "list_filters", "arguments": {"filter_type": "upstream_categories"}},
                },
            )
            assert r_uc.status_code == 200
            uc_items = _parse_mcp_payload(r_uc)["data"]["structuredContent"]["upstream_categories"]
            assert uc_items == [{"key": "institutionMeeting", "show": True}]
    finally:
        await ae.shutdown()


# ---------------------------------------------------------------------------
# Recursive external hidden-key stripping & transcript pagination-hint removal
# ---------------------------------------------------------------------------


def _collect_dict_keys(obj: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(str(k))
            keys.update(_collect_dict_keys(v))
    elif isinstance(obj, list):
        for item in obj:
            keys.update(_collect_dict_keys(item))
    return keys


@pytest.mark.asyncio
async def test_external_responses_strip_hidden_keys_recursively_while_internal_preserves_them(
    tmp_path: Path,
) -> None:
    search_row_pub = {
        "doc_id": "pub_meta_1",
        "title": "Public Sell-Side Report",
        "document_code": "foreignReport",
        "institution_meeting_flag": False,
        "personal_meeting_flag": False,
        "read": True,
        "metadata": {"read": True},
    }
    transcript_pub_row = {
        "doc_id": "tr_meta_pub",
        "title": "NVIDIA Q3 FY26 Earnings Call",
        "publish_time": "2026-11-20",
        "type_id": TRANSCRIPT_TYPE_ID,
        "institution_meeting_flag": False,
        "personal_meeting_flag": False,
        "read": True,
    }
    transcript_inst_only_row = {
        "doc_id": "tr_meta_inst",
        "title": "NVIDIA Q3 FY26 Earnings Call Internal",
        "publish_time": "2026-11-21",
        "type_id": TRANSCRIPT_TYPE_ID,
        "institution_meeting_flag": True,
        "personal_meeting_flag": False,
        "read": True,
    }
    tr_page_counts: dict[str, int] = {}

    def _handler(op: str, args: dict[str, Any], _timeout: float) -> dict[str, Any]:
        if op == "search_library" and args.get("type_ids") == [TRANSCRIPT_TYPE_ID]:
            q = str(args.get("query") or "")
            page_no = tr_page_counts.get(q, 0) + 1
            tr_page_counts[q] = page_no
            if "RestrictedOnly" in q:
                rows = [dict(transcript_inst_only_row)]
            else:
                rows = (
                    [dict(transcript_pub_row)]
                    if page_no == 1
                    else [
                        {
                            **transcript_pub_row,
                            "doc_id": f"tr_meta_pub_note_{page_no}",
                            "title": f"NVIDIA Investor Day {page_no}",
                        }
                    ]
                )
            return {
                "ok": True,
                "status": "ok",
                "operation": "search_library",
                "data": {
                    "structuredContent": {
                        "results": rows,
                        "returned": len(rows),
                        "has_more": True,
                        "cursor": f"ae1:tr-p-{q}-{page_no}",
                        "total_upstream": 999,
                        "upstream_pages_fetched": page_no,
                    }
                },
                "results": rows,
                "returned": len(rows),
                "has_more": True,
                "cursor": f"ae1:tr-p-{q}-{page_no}",
                "total_upstream": 999,
            }
        if op == "search_library":
            row_copy = {**search_row_pub, "metadata": dict(search_row_pub["metadata"])}
            return {
                "ok": True,
                "status": "ok",
                "operation": "search_library",
                "data": {
                    "structuredContent": {
                        "results": [row_copy],
                        "returned": 1,
                        "total_upstream": 42,
                        "total": 42,
                        "has_more": True,
                        "cursor": "ae1:search-cur-1",
                        "pagination_note": "more pages exist",
                        "cursor_unavailable": "stale",
                        "upstream_pages_fetched": 3,
                        "offset": 0,
                        "next_offset": 10,
                    }
                },
                "results": [row_copy],
                "returned": 1,
                "total_upstream": 42,
                "total": 42,
                "has_more": True,
                "cursor": "ae1:search-cur-1",
                "pagination_note": "more pages exist",
                "cursor_unavailable": "stale",
                "upstream_pages_fetched": 3,
                "offset": 0,
                "next_offset": 10,
            }
        if op == "list_filters":
            return {
                "ok": True,
                "status": "ok",
                "data": {
                    "structuredContent": {
                        "document_code": args.get("document_code"),
                        "document_types": [{"type_id": "t_broker", "type_name": "公司深度"}],
                        "total": 12,
                        "offset": 0,
                        "returned": 1,
                        "next_offset": 1,
                        "has_more": True,
                        "cursor": "ae1:dt-cur-1",
                    }
                },
            }
        if op == "get_document":
            return {
                "ok": True,
                "status": "ok",
                "data": {
                    "structuredContent": {
                        "metadata": {
                            "doc_id": args.get("doc_id"),
                            "title": "Public Sell-Side Report",
                            "document_code": "foreignReport",
                            "read": True,
                        },
                        "text": "PUBLIC BODY",
                        "returned_chars": 11,
                        "total": 5000,
                        "offset": 0,
                        "next_offset": 11,
                    }
                },
            }
        return {"ok": True, "status": "ok", "data": {"structuredContent": {}}}

    ae, _spy = _make_connector(tmp_path, _handler)
    try:
        # --- External caller: none of EXTERNAL_HIDDEN_KEYS may appear anywhere ---
        ext_tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u_ext", tier="external")
        )
        try:
            r_ext_search = await ae.call_tool(
                "search_library",
                {"query": "Rubin", "params": {"document_categories": ["sell_side"]}},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_ext",
            )
            assert r_ext_search["ok"] is True
            assert r_ext_search["returned"] == 1
            assert _collect_dict_keys(r_ext_search) & EXTERNAL_HIDDEN_KEYS == set()

            r_ext_tr = await ae.call_tool(
                "transcript",
                {"ticker": "NVDA", "start": "2026-11-01", "end": "2026-12-01"},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_ext",
            )
            assert r_ext_tr["ok"] is True
            assert [t["doc_id"] for t in r_ext_tr["data"]["transcripts"]] == ["tr_meta_pub"]
            assert _collect_dict_keys(r_ext_tr) & EXTERNAL_HIDDEN_KEYS == set()
            tr_ext_dump = json.dumps(r_ext_tr, ensure_ascii=False)
            assert "后续页" not in tr_ext_dump
            assert "cursor" not in tr_ext_dump
            assert "continuation_params" not in tr_ext_dump
            assert "hint" not in r_ext_tr

            r_ext_tr_empty = await ae.call_tool(
                "transcript",
                {"ticker": "NVDA", "query": "RestrictedOnly", "start": "2026-11-01", "end": "2026-12-01"},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_ext",
            )
            assert r_ext_tr_empty["ok"] is True
            assert r_ext_tr_empty["data"]["transcripts"] == []
            assert _collect_dict_keys(r_ext_tr_empty) & EXTERNAL_HIDDEN_KEYS == set()
            tr_ext_empty_dump = json.dumps(r_ext_tr_empty, ensure_ascii=False)
            assert "后续页" not in tr_ext_empty_dump
            assert "cursor" not in tr_ext_empty_dump
            assert "continuation_params" not in tr_ext_empty_dump
            assert "hint" not in r_ext_tr_empty

            r_ext_dt = await ae.call_tool(
                "list_filters",
                {"filter_type": "document_types", "params": {"document_code": "chinaReport", "limit": 1}},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_ext",
            )
            assert r_ext_dt["ok"] is True
            assert r_ext_dt["data"]["structuredContent"]["returned"] == 1
            assert _collect_dict_keys(r_ext_dt) & EXTERNAL_HIDDEN_KEYS == set()

            r_ext_doc = await ae.call_tool(
                "get_document",
                {"doc_id": "pub_meta_1"},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_ext",
            )
            assert r_ext_doc["ok"] is True
            assert r_ext_doc["data"]["structuredContent"]["text"] == "PUBLIC BODY"
            assert _collect_dict_keys(r_ext_doc) & EXTERNAL_HIDDEN_KEYS == set()
        finally:
            CURRENT_CALLER_IDENTITY.reset(ext_tok)

        # --- Internal caller on the exact same fake upstream data: all keys remain intact ---
        tr_page_counts.clear()
        int_tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="u_int", tier="internal")
        )
        try:
            r_int_search = await ae.call_tool(
                "search_library",
                {"query": "Rubin", "params": {"document_categories": ["sell_side"]}},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_int",
            )
            assert r_int_search["ok"] is True
            sc_int_s = r_int_search["data"]["structuredContent"]
            for k in (
                "total_upstream",
                "total",
                "has_more",
                "cursor",
                "pagination_note",
                "cursor_unavailable",
                "upstream_pages_fetched",
                "offset",
                "next_offset",
            ):
                assert k in sc_int_s
            assert sc_int_s["results"][0]["read"] is True
            assert sc_int_s["results"][0]["metadata"]["read"] is True

            r_int_tr = await ae.call_tool(
                "transcript",
                {"ticker": "NVDA", "start": "2026-11-01", "end": "2026-12-01"},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_int",
            )
            assert r_int_tr["ok"] is True
            cov_int = r_int_tr["data"]["coverage"]
            assert cov_int["pages_scanned"] == 10
            assert "continuation_params" in cov_int
            assert "cursor" in cov_int["continuation_params"]
            assert any("后续页" in w and "cursor" in w for w in cov_int["warnings"])
            assert "hint" in r_int_tr

            r_int_dt = await ae.call_tool(
                "list_filters",
                {"filter_type": "document_types", "params": {"document_code": "chinaReport", "limit": 1}},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_int",
            )
            assert r_int_dt["ok"] is True
            sc_int_dt = r_int_dt["data"]["structuredContent"]
            for k in ("total", "offset", "next_offset", "has_more", "cursor", "returned"):
                assert k in sc_int_dt

            r_int_doc = await ae.call_tool(
                "get_document",
                {"doc_id": "pub_meta_1"},
                active_caps=ACTIVE_CAPS,
                caller_key="user:u_int",
            )
            assert r_int_doc["ok"] is True
            assert "first_open" in r_int_doc
            sc_int_doc = r_int_doc["data"]["structuredContent"]
            assert sc_int_doc["metadata"]["read"] is True
            assert sc_int_doc["offset"] == 0
            assert sc_int_doc["next_offset"] == 11
            assert sc_int_doc["total"] == 5000
        finally:
            CURRENT_CALLER_IDENTITY.reset(int_tok)
    finally:
        await ae.shutdown()
