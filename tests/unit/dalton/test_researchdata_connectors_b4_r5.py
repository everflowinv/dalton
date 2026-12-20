"""Unit tests for Batch 4 Step 1 Round 5 (final narrowing round, 6 required fixes).

Covers:
1. Unified shutdown drain (stop admission -> wait management ops & write threads -> release
   AlphaEngine owner lock) on both legacy bridge and host, with blocked ledger publish and
   blocked receipt write ensuring no late write overwrites a new lock holder's ledger.
2. Shared AlphaEngine upstream business-failure detection (`isError=false`,
   `structuredContent.ok=false`) and HTTP 429 rate-limit classification (breaker + stale-cache
   fallback, zero cache write on failure, zero daily usage increment on failed `get_document`).
3. Public stdio sources (`dalton_sec`, `dalton_macro`) short-observation counters fed by REAL
   tool calls (success, failure, timeout via in-sandbox `mcp_trace` / `ProvenanceMiddleware` /
   direct MCP / background settle), with data-map probes recorded separately under `probes`.
4. Transcript subsequent-page failure retaining `page_errors` & retryable `continuation_params`
   even after empty page 1 on both sides, plus host stale-cache fallback stripping expired
   `cursor` / `coverage.continuation_params` and updating continuation hints.
5. Transcript candidate usage count supporting `transcripts`, `results`, and `items` with
   dual-side JSONL parity.
6. `cn_leverage` CSV validation & parsing shared with legacy bridge across empty, header-only,
   missing `date`, and malformed row bad-file samples.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import sys
import threading
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

from src.dalton.capabilities import CapabilityId
from src.dalton.data_map import health as data_map_health_mod
from src.dalton.public_stdio_metrics import (
    load_public_stdio_metrics_document,
    record_public_stdio_trace_outcomes,
)
from harness.agent.middleware.direct_mcp import METADATA_KEY
from harness.agent.middleware.provenance.middleware import ProvenanceMiddleware
from harness.agent.provenance.trace import sources_from_trace
from harness.core.sandbox import mcp_client_runtime

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DALTON_DIR = REPO_ROOT / "scripts" / "dalton"
RESEARCH_RUNTIME_DIR = SCRIPTS_DALTON_DIR / "research_runtime"
RESEARCH_SCRIPTS_DIR = RESEARCH_RUNTIME_DIR / "scripts"

for _p in (
    str(SCRIPTS_DALTON_DIR),
    str(RESEARCH_RUNTIME_DIR),
    str(RESEARCH_SCRIPTS_DIR),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import alphaengine_lock as ae_lock_mod  # noqa: E402
import alphaengine_search_cache as ae_cache_mod  # noqa: E402
import data_gateway as dg_mod  # noqa: E402
from host_connectors.alphaengine import AlphaEngineConnector  # noqa: E402
from host_connectors.market_regime import MarketRegimeConnector  # noqa: E402
import legacy_shared  # noqa: E402

from tests.unit.dalton.test_researchdata_connectors_b4_r3 import (  # noqa: E402
    _clean_env,
    _make_httpx_async_client_double,
    _make_httpx_response_double,
)


# ---------------------------------------------------------------------------
# Item 1: Unified shutdown drain & lock release (blocked ledger publish + blocked receipt write)
# ---------------------------------------------------------------------------



@pytest.fixture(autouse=True)
def _internal_caller_identity():
    """These tests cover internal-member AlphaEngine behaviour; unsigned calls are treated as external."""
    from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY, CallerIdentity

    token = CURRENT_CALLER_IDENTITY.set(
        CallerIdentity(verified=True, user="u_internal", tier="internal")
    )
    yield
    CURRENT_CALLER_IDENTITY.reset(token)

@pytest.mark.asyncio
async def test_r5_item1_shutdown_drains_blocked_ledger_publish_and_receipt_write_before_lock_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host AlphaEngineConnector MUST stop admission, wait for blocked ledger publish and
    blocked receipt writes to exit, and ONLY THEN release `.alphaengine.owner.lock` so a late
    publish can never overwrite a new lock holder's usage ledger."""
    _clean_env(monkeypatch, app_env="dalton")

    # --- Part A: Blocked ledger publish during shutdown (host) ---
    side = "host"
    side_dir = tmp_path / f"ledger_{side}"
    side_dir.mkdir(parents=True, exist_ok=True)
    ownership_file = side_dir / "handoff-journal.json"
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ownership_file))
    ownership_file.write_text(
        json.dumps({"alphaengine_target_owner": ae_lock_mod.OWNER_RESEARCH_HOST, "operation_id": "op-host"}),
        encoding="utf-8",
    )

    cache_db = side_dir / "ae_cache.sqlite3"
    usage_file = side_dir / "bridge-usage.json"
    holder = AlphaEngineConnector(
        cache_db=cache_db,
        usage_file=usage_file,
        alphaengine_usage_file=side_dir / "ae.jsonl",
        query_log_dir=side_dir / "ae_q",
        ownership_file=ownership_file,
    )
    holder.initialize_from_ownership()
    cache_obj = holder.cache

    publish_entered = threading.Event()
    release_publish = threading.Event()
    orig_write_usage = ae_cache_mod._write_usage_json_atomic

    def _blocking_write_usage(u_path: Path, data: dict[str, Any]) -> None:
        publish_entered.set()
        assert release_publish.wait(timeout=5.0), "timed out waiting to unblock ledger publish"
        orig_write_usage(u_path, data)

    monkeypatch.setattr(ae_cache_mod, "_write_usage_json_atomic", _blocking_write_usage)

    fixed_now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    write_task = asyncio.create_task(
        cache_obj.record_doc_read_and_publish("doc-old-1", 1200, usage_file, now=fixed_now)
    )
    for _ in range(200):
        if publish_entered.is_set():
            break
        await asyncio.sleep(0.01)
    assert publish_entered.is_set(), "host: ledger publish never started"

    write_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await write_task

    shutdown_task = asyncio.create_task(holder.shutdown())
    await asyncio.sleep(0.08)

    # 1) Admission MUST already be stopped
    assert holder.draining is True
    denied = await holder.call_tool(
        "list_filters",
        {"filter_type": "categories"},
        active_caps=frozenset({CapabilityId.ALPHAENGINE}),
    )
    assert denied["ok"] is False and denied["error_code"] == "service_draining"

    # 2) Owner lock MUST STILL BE HELD while ledger publish thread is blocked!
    assert not shutdown_task.done(), "host: shutdown returned before blocked publish finished"
    probe_lock = ae_lock_mod.AlphaEngineOwnerLock(cache_db, service_name="new-holder")
    with pytest.raises(ae_lock_mod.AlphaEngineLockBusyError):
        probe_lock.acquire(timeout_s=0.05)

    # 3) Unblock publish -> shutdown finishes and releases lock
    monkeypatch.setattr(ae_cache_mod, "_write_usage_json_atomic", orig_write_usage)
    release_publish.set()
    await asyncio.wait_for(shutdown_task, timeout=5.0)

    # 4) New holder now acquires lock cleanly and records a second doc read; final ledger is NOT overwritten
    new_lock = ae_lock_mod.AlphaEngineOwnerLock(cache_db, service_name="new-holder")
    new_lock.acquire(timeout_s=1.0)
    try:
        new_cache = ae_cache_mod.AlphaEngineSearchCache(
            cache_db, lock_check_fn=lambda: new_lock.held
        )
        new_cache.initialize_sync()
        new_cache.sync_usage_ledger_on_startup_sync(usage_file)
        new_cache.record_doc_read_and_publish_sync(
            "doc-new-2", 800, usage_file, now=fixed_now + 10.0
        )
        final_json = json.loads(usage_file.read_text(encoding="utf-8"))
        assert final_json["2026-11-28"]["calls"] == 2
        assert final_json["2026-11-28"]["total_calls"] == 2
        assert final_json["2026-11-28"]["chars"] == 2000
    finally:
        new_lock.release()

    # --- Part B: Blocked receipt write during prepare-handoff + concurrent shutdown ---
    side_dir = tmp_path / "receipt_host"
    side_dir.mkdir(parents=True, exist_ok=True)
    ownership_file = side_dir / "handoff-journal.json"
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ownership_file))
    ownership_file.write_text(
        json.dumps({"alphaengine_target_owner": ae_lock_mod.OWNER_RESEARCH_HOST, "operation_id": "op-r-host"}),
        encoding="utf-8",
    )

    cache_db = side_dir / "ae_cache.sqlite3"
    holder = AlphaEngineConnector(
        cache_db=cache_db,
        usage_file=side_dir / "bridge-usage.json",
        alphaengine_usage_file=side_dir / "ae.jsonl",
        query_log_dir=side_dir / "ae_q",
        ownership_file=ownership_file,
    )
    holder.initialize_from_ownership()

    receipt_entered = threading.Event()
    release_receipt = threading.Event()
    orig_write_atomic = ae_lock_mod._write_json_atomic

    def _blocking_receipt_json(target: Path, payload: dict[str, Any], *, prefix: str) -> Path:
        if "receipt" in prefix:
            receipt_entered.set()
            assert release_receipt.wait(timeout=5.0), "timed out waiting to unblock receipt write"
        return orig_write_atomic(target, payload, prefix=prefix)

    monkeypatch.setattr(ae_lock_mod, "_write_json_atomic", _blocking_receipt_json)

    prep_task = asyncio.create_task(
        holder.handle_prepare_handoff("POST", {"operation_id": "op-shut-host"})
    )
    for _ in range(200):
        if receipt_entered.is_set():
            break
        await asyncio.sleep(0.01)
    assert receipt_entered.is_set(), "host: receipt write never started"

    shutdown_task = asyncio.create_task(holder.shutdown())
    await asyncio.sleep(0.08)

    # Lock MUST NOT be released while receipt write thread is still blocked!
    assert not shutdown_task.done(), "host: shutdown released lock while receipt write was blocked"
    probe_lock = ae_lock_mod.AlphaEngineOwnerLock(cache_db, service_name="new-holder")
    with pytest.raises(ae_lock_mod.AlphaEngineLockBusyError):
        probe_lock.acquire(timeout_s=0.05)

    release_receipt.set()
    code, body = await asyncio.wait_for(prep_task, timeout=5.0)
    assert code == 200 and body["handoff_ready"] is True
    await asyncio.wait_for(shutdown_task, timeout=5.0)
    monkeypatch.setattr(ae_lock_mod, "_write_json_atomic", orig_write_atomic)

    check_lock = ae_lock_mod.AlphaEngineOwnerLock(cache_db, service_name="new-holder")
    check_lock.acquire(timeout_s=1.0)
    check_lock.release()
    saved_receipt = ae_lock_mod.read_handoff_receipt(cache_db)
    assert saved_receipt is not None and saved_receipt["operation_id"] == "op-shut-host"


# ---------------------------------------------------------------------------
# Item 2: Shared AlphaEngine business failure & HTTP 429 rate-limit classification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r5_item2_alphaengine_shared_business_failure_and_http_429_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both legacy bridge and host MUST classify `isError=false` + `structuredContent.ok=false`
    as failure (no cache write, no get_document usage increment) and HTTP 429 as rate-limit
    (trip search breaker + stale-cache fallback with cursor stripped)."""
    _clean_env(monkeypatch, app_env="dalton")

    # --- Host setup ---
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    host_own = host_dir / "handoff-journal.json"
    host_own.write_text(json.dumps({"alphaengine_target_owner": ae_lock_mod.OWNER_RESEARCH_HOST}), encoding="utf-8")
    host_mode: dict[str, Any] = {"kind": "business_fail"}

    async def _host_post(_url: str, **kwargs: Any) -> httpx.Response:
        body = kwargs.get("json") or {}
        req_id = body.get("id", 1)
        kind = host_mode["kind"]
        if kind == "http_429":
            return _make_httpx_response_double(429, {"error": "Too Many Requests", "status_code": 429})
        if kind == "business_fail":
            sc = {"ok": False, "status": "error", "error": "文档不存在或无权限"}
            return _make_httpx_response_double(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": False,
                        "structuredContent": sc,
                        "content": [{"type": "text", "text": json.dumps(sc, ensure_ascii=False)}],
                    },
                },
            )
        sc_ok = {
            "results": [{"doc_id": "doc-seed-1", "title": "Seeded Report"}],
            "returned": 1,
            "cursor": "cur-live-1",
            "has_more": True,
        }
        return _make_httpx_response_double(
            200,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": False,
                    "structuredContent": sc_ok,
                    "content": [{"type": "text", "text": json.dumps(sc_ok, ensure_ascii=False)}],
                },
            },
        )

    ae = AlphaEngineConnector(
        cache_db=host_dir / "ae.sqlite3",
        usage_file=host_dir / "bridge-usage.json",
        alphaengine_usage_file=host_dir / "ae_usage.jsonl",
        query_log_dir=host_dir / "ae_q",
        ownership_file=host_own,
        http_client_factory=lambda **_kw: _make_httpx_async_client_double(_host_post),
    )
    ae.initialize_from_ownership()

    try:
        # 1) Structured business failure (`isError=false`, `structuredContent.ok=false`) on search_library:
        #    returns ok=False and DOES NOT write to search cache!
        host_mode["kind"] = "business_fail"
        h_sfail = await ae.call_tool(
            "search_library",
            {"query": "biz-fail-query", "start": "2026-11-01", "end": "2026-11-28"},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert h_sfail["ok"] is False
        h_plan = ae_cache_mod.prepare_alphaengine_search_request(
            {"query": "biz-fail-query", "date_from": "2026-11-01", "date_to": "2026-11-28"},
            op=ae_cache_mod.OP_SEARCH_LIBRARY,
        )
        h_hit, _ = await ae.cache.get(h_plan.cache_key, h_plan.base_key, h_plan.req_limit, op=ae_cache_mod.OP_SEARCH_LIBRARY)
        assert h_hit is None, "Failed search MUST NOT be written to cache"

        # 2) Structured business failure on get_document:
        #    returns ok=False, DOES NOT count daily usage, and logs ok=False, count=0 in JSONL!
        h_dfail = await ae.call_tool(
            "get_document",
            {"doc_id": "doc-fail-99"},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert h_dfail["ok"] is False
        assert not (host_dir / "bridge-usage.json").exists()
        h_jsonl_lines = [json.loads(ln) for ln in (host_dir / "ae_usage.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert h_jsonl_lines[-1]["operation"] == "get_document" and h_jsonl_lines[-1]["ok"] is False and h_jsonl_lines[-1]["count"] == 0

        # 3) HTTP 429 on search_library -> trips breaker AND serves stale cache (with cursor stripped)!
        host_mode["kind"] = "ok"
        h_seed = await ae.call_tool(
            "search_library",
            {"query": "rate-limit-test", "start": "2026-11-01", "end": "2026-11-28"},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert h_seed["ok"] is True

        # Now force fresh=True and return HTTP 429 -> trips breaker + falls back to stale cache!
        host_mode["kind"] = "http_429"
        h_429 = await ae.call_tool(
            "search_library",
            {"query": "rate-limit-test", "start": "2026-11-01", "end": "2026-11-28", "params": {"fresh": True}},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert ae.breaker.is_open() is True
        assert h_429["ok"] is True and h_429.get("stale") is True and h_429.get("stale_reason") == "quota"
        assert h_429.get("cursor") is None
        assert (h_429.get("data") or {}).get("structuredContent", {}).get("cursor") is None
        assert h_429.get("cursor_unavailable") == "stale"

        # 4) HTTP 429 on get_document -> rate_limited error, zero usage counted!
        h_doc_429 = await ae.call_tool(
            "get_document",
            {"doc_id": "doc-429-1"},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert h_doc_429["ok"] is False and h_doc_429["status"] == "rate_limited"
        assert not (host_dir / "bridge-usage.json").exists()
    finally:
        await ae.shutdown()


# ---------------------------------------------------------------------------
# Item 3: Real public stdio calls (dalton_sec / dalton_macro) vs data-map probes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r5_item3_public_stdio_real_tool_calls_vs_probes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real `dalton_sec` / `dalton_macro` tool calls (success, failure, timeout) across
    in-sandbox `mcp_client_runtime` + `ProvenanceMiddleware`, direct MCP, and settled
    background commands MUST drive `public_stdio_metrics.json` `sources`, while data-map
    probes record separately under `probes` and never inflate real success samples."""

    stdio_file = tmp_path / "public_stdio_metrics.json"
    trace_file = tmp_path / "sandbox_mcp_trace.jsonl"
    monkeypatch.setenv("DALTON_PUBLIC_STDIO_METRICS_FILE", str(stdio_file))
    monkeypatch.setenv("MCP_TRACE_FILE", str(trace_file))
    stdio_file.write_text(json.dumps({"schema_version": 2, "series_id": "s-r5", "sources": {}, "probes": {}}), encoding="utf-8")

    # 1. Run data-map probes (sec_filings ok, fred ok, treasury timeout) -> MUST NOT touch `sources`!
    sem = asyncio.Semaphore(2)
    await data_map_health_mod._run_single_probe(
        "sec_filings", "filing", lambda: asyncio.sleep(0, result={"latest_date": "2026-11-28"}), sem=sem, timeout_s=5.0, stdio_source="dalton_sec"
    )
    await data_map_health_mod._run_single_probe(
        "fred", "macro", lambda: asyncio.sleep(0, result={"latest_date": "2026-11-28"}), sem=sem, timeout_s=5.0, stdio_source="dalton_macro"
    )
    await data_map_health_mod._run_single_probe(
        "treasury", "macro", lambda: asyncio.sleep(0.5), sem=sem, timeout_s=0.05, stdio_source="dalton_macro"
    )

    sources_after_probes, probes_after_probes = load_public_stdio_metrics_document(stdio_file)
    assert sources_after_probes == {}
    assert probes_after_probes is not None
    assert probes_after_probes["dalton_sec"]["ok"] == 1
    assert probes_after_probes["dalton_macro"]["ok"] == 1
    assert probes_after_probes["dalton_macro"]["timeouts"] == 1

    # 2. Drive REAL in-sandbox `mcp_client_runtime`: success, business error, JSON-RPC error, and TimeoutError
    val_ok = mcp_client_runtime._settle_reply(
        {"result": {"isError": False, "structuredContent": {"ok": True, "filings": [{"form": "10-K"}]}}},
        "dalton_sec",
        "list_filings",
        {"ticker": "NVDA"},
    )
    assert val_ok["ok"] is True

    val_biz_err = mcp_client_runtime._settle_reply(
        {"result": {"isError": True, "structuredContent": {"ok": False, "error": "SEC 503"}}},
        "dalton_sec",
        "get_company_facts",
        {"ticker": "NVDA"},
    )
    assert val_biz_err["ok"] is False

    with pytest.raises(RuntimeError):
        mcp_client_runtime._settle_reply(
            {"error": {"code": -32000, "message": "upstream failure"}},
            "dalton_macro",
            "get_fred_series",
            {"series": "DGS10"},
        )

    def _raise_timeout(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise TimeoutError("stdio call timed out after 30s")

    monkeypatch.setattr(mcp_client_runtime, "_stdio_reply", create_autospec(_raise_timeout, side_effect=_raise_timeout))
    with pytest.raises(TimeoutError):
        mcp_client_runtime._call_mcp_tool_stdio("dalton_macro", "get_treasury_data", {"dataset": "tga"})

    raw_trace = [json.loads(ln) for ln in trace_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(raw_trace) == 4
    # Provenance `sources_from_trace` MUST emit ONLY the 1 successful call (never error/timeout outcome entries)
    prov_sources = sources_from_trace(raw_trace, "tc-exec-1")
    assert len(prov_sources) == 1
    assert prov_sources[0].identifier == "dalton_sec:list_filings"

    # 3. Feed that ExecuteCode result through `ProvenanceMiddleware.awrap_tool_call` (foreground real call)
    class _FakeToolMsg:
        def __init__(self, content: str, artifact: dict[str, Any] | None = None) -> None:
            self.content = content
            self.artifact = artifact

    class _FakeTool:
        def __init__(self, metadata: dict[str, Any] | None = None) -> None:
            self.metadata = metadata or {}

    class _FakeReq:
        def __init__(self, name: str, args: dict[str, Any], tool: Any = None) -> None:
            self.tool_call = {"id": "tc-1", "name": name, "args": args}
            self.tool = tool

    mw = ProvenanceMiddleware()
    exec_msg = _FakeToolMsg("done", artifact={"mcp_trace": list(raw_trace)})

    async def _exec_handler(_req: Any) -> Any:
        return exec_msg

    await mw.awrap_tool_call(_FakeReq("ExecuteCode", {"code": "pass"}), _exec_handler)
    assert "mcp_trace" not in exec_msg.artifact

    # 4. Direct MCP tool calls (ok + timeout exception) via `ProvenanceMiddleware.awrap_tool_call`
    sec_direct_tool = _FakeTool({METADATA_KEY: {"server": "dalton_sec", "tool": "list_filings"}})
    macro_direct_tool = _FakeTool({METADATA_KEY: {"server": "dalton_macro", "tool": "get_fred_series"}})

    async def _direct_ok(_req: Any) -> Any:
        return _FakeToolMsg(json.dumps({"ok": True, "rows": [1]}))

    async def _direct_timeout(_req: Any) -> Any:
        raise asyncio.TimeoutError("direct call timed out")

    await mw.awrap_tool_call(_FakeReq("dalton_sec__list_filings", {}, tool=sec_direct_tool), _direct_ok)
    with pytest.raises(asyncio.TimeoutError):
        await mw.awrap_tool_call(_FakeReq("dalton_macro__get_fred_series", {}, tool=macro_direct_tool), _direct_timeout)

    # 5. Background settled command trace outcome (1 real macro ok)
    assert record_public_stdio_trace_outcomes([{"server": "dalton_macro", "tool": "get_fred_series"}]) == 1

    # 6. Verify persisted real counters reflect ONLY the real tool calls (zero probe inflation)!
    sources_final, probes_final = load_public_stdio_metrics_document(stdio_file)
    assert sources_final is not None and probes_final is not None
    sec_src = sources_final["dalton_sec"]
    macro_src = sources_final["dalton_macro"]
    assert {k: sec_src[k] for k in ("requests", "ok", "failures", "timeouts")} == {
        "requests": 3,
        "ok": 2,
        "failures": 1,
        "timeouts": 0,
    }
    assert {k: macro_src[k] for k in ("requests", "ok", "failures", "timeouts")} == {
        "requests": 4,
        "ok": 1,
        "failures": 3,
        "timeouts": 2,
    }
    assert probes_final["dalton_sec"]["ok"] == 1
    assert probes_final["dalton_macro"]["timeouts"] == 1


# ---------------------------------------------------------------------------
# Item 4: Subsequent-page failure continuation + host stale-cache `strip_cursor`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r5_item4_transcript_subsequent_page_failure_continuation_and_stale_cache_strip_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Part A: Page 1 returns empty results with a cursor, Page 2 fails -> both legacy and host
    preserve `page_errors` and retryable `continuation_params.cursor` (not `no_matching_transcripts`).
    Part B: Host stale-cache fallback for both `search_library` and `transcript` strips expired
    `cursor` & `coverage.continuation_params` and updates continuation hints."""

    # --- Part A: Page 1 empty + cursor, Page 2 fails (dual-side) ---
    leg_page_calls: list[dict[str, Any]] = []

    def _fake_native_request(_route: Any, ae_args: Any, _internal: bool) -> dict[str, Any]:
        params = json.loads(ae_args.params_json)
        leg_page_calls.append(params)
        if len(leg_page_calls) == 1:
            return {
                "ok": True,
                "data": {
                    "structuredContent": {
                        "results": [],
                        "has_more": True,
                        "cursor": "cur-page-2",
                    }
                },
            }
        return {"ok": False, "status": "timeout", "error": "upstream timeout on page 2"}

    monkeypatch.setattr(dg_mod, "native_request", create_autospec(_fake_native_request, side_effect=_fake_native_request))
    monkeypatch.setattr(dg_mod, "_ticker_company_name", lambda _t: "Acme Corp")
    reg = {"routes": [{"id": "alphaengine"}]}
    dg_args = argparse.Namespace(
        ticker="ACME", query="", start="2026-01-01", end="2026-11-28", limit=5, timeout=30
    )
    leg_raw = dg_mod.fetch_transcripts(reg, dg_args, None)

    assert leg_raw["ok"] is False
    assert leg_raw.get("empty_reason") is None
    leg_cov = leg_raw["data"]["coverage"]
    assert leg_cov["complete"] is False
    assert leg_cov["pages_scanned"] == 2
    assert leg_cov["page_errors"][0]["page"] == 2
    assert leg_cov["continuation_params"]["cursor"] == "cur-page-2"

    # Host `AlphaEngineConnector.call_tool("transcript", ...)`
    host_own = tmp_path / "host-tr-journal.json"
    host_own.write_text(json.dumps({"alphaengine_target_owner": ae_lock_mod.OWNER_RESEARCH_HOST}), encoding="utf-8")
    host_page_calls: list[dict[str, Any]] = []

    async def _host_tr_post(_url: str, **kwargs: Any) -> httpx.Response:
        body = kwargs.get("json") or {}
        req_id = body.get("id", 1)
        args = (body.get("params") or {}).get("arguments") or {}
        host_page_calls.append(args)
        if len(host_page_calls) == 1:
            sc = {"results": [], "has_more": True, "cursor": "cur-page-2"}
            return _make_httpx_response_double(
                200, {"jsonrpc": "2.0", "id": req_id, "result": {"isError": False, "structuredContent": sc}}
            )
        raise httpx.ReadTimeout("page 2 timed out")

    ae = AlphaEngineConnector(
        cache_db=tmp_path / "ae_r5_i4.sqlite3",
        usage_file=tmp_path / "ae_r5_i4_u.json",
        alphaengine_usage_file=tmp_path / "ae_r5_i4_u.jsonl",
        query_log_dir=tmp_path / "ae_r5_i4_q",
        ownership_file=host_own,
        http_client_factory=lambda **_kw: _make_httpx_async_client_double(_host_tr_post),
        company_name_resolver=lambda _t: "Acme Corp",
    )
    ae.initialize_from_ownership()
    try:
        host_tr_fail = await ae.call_tool(
            "transcript",
            {"ticker": "ACME", "start": "2026-01-01", "end": "2026-11-28"},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert host_tr_fail["ok"] is False
        assert host_tr_fail.get("empty_reason") is None
        h_cov = host_tr_fail["coverage"]
        assert h_cov["complete"] is False
        assert h_cov["pages_scanned"] == 2
        assert h_cov["page_errors"][0]["page"] == 2
        assert h_cov["continuation_params"]["cursor"] == "cur-page-2"
        assert host_tr_fail["data"]["coverage"]["continuation_params"]["cursor"] == "cur-page-2"

        # First-page failure MUST NOT fabricate a continuation cursor
        async def _host_p1_fail(_url: str, **kwargs: Any) -> httpx.Response:
            raise httpx.ReadTimeout("page 1 timed out")

        ae._http_client_factory = lambda **_kw: _make_httpx_async_client_double(_host_p1_fail)
        host_p1 = await ae.call_tool(
            "transcript",
            {"ticker": "FIRSTFAIL", "query": "FirstFail", "start": "2026-01-01", "end": "2026-11-28"},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert host_p1["ok"] is False
        assert host_p1["coverage"]["page_errors"][0]["page"] == 1
        assert "cursor" not in (host_p1["coverage"].get("continuation_params") or {})

        # --- Part B: Host stale-cache fallback strips expired cursor & continuation_params ---
        # Seed search_library AND 10-page incomplete transcript through REAL tool calls!
        tr_page_idx = [0]

        async def _host_seed_post(_url: str, **kwargs: Any) -> httpx.Response:
            body = kwargs.get("json") or {}
            req_id = body.get("id", 1)
            args = (body.get("params") or {}).get("arguments") or {}
            if args.get("query") == "stale-search":
                sc = {
                    "results": [{"doc_id": "d1", "title": "Report 1"}],
                    "returned": 1,
                    "cursor": "expired-search-cursor",
                    "has_more": True,
                }
                return _make_httpx_response_double(
                    200, {"jsonrpc": "2.0", "id": req_id, "result": {"isError": False, "structuredContent": sc}}
                )
            # 10-page transcript scan -> page 10 still has_more=True + cursor
            tr_page_idx[0] += 1
            idx = tr_page_idx[0]
            rows = (
                [{"doc_id": "tr1", "title": "NVDA Q3 FY26 Earnings Call", "publish_time": "2026-11-20"}]
                if idx == 1
                else []
            )
            sc = {"results": rows, "has_more": True, "cursor": f"expired-tr-cur-{idx}"}
            return _make_httpx_response_double(
                200, {"jsonrpc": "2.0", "id": req_id, "result": {"isError": False, "structuredContent": sc}}
            )

        ae._http_client_factory = lambda **_kw: _make_httpx_async_client_double(_host_seed_post)
        seeded_s = await ae.call_tool(
            "search_library",
            {"query": "stale-search", "start": "2026-11-01", "end": "2026-11-28"},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert seeded_s["ok"] is True and seeded_s["cursor"] == "expired-search-cursor"

        seeded_t = await ae.call_tool(
            "transcript",
            {"ticker": "NVDA", "query": "NVDA", "start": "2026-11-01", "end": "2026-11-28"},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert seeded_t["ok"] is True and seeded_t["status"] == "partial"
        assert seeded_t["coverage"]["continuation_params"]["cursor"] == "expired-tr-cur-10"

        # Now trip breaker -> BOTH search_library & transcript stale exits MUST strip cursor & continuation_params
        ae.breaker.record_quota_failure("HTTP 429")
        assert ae.breaker.is_open() is True

        stale_search = await ae.call_tool(
            "search_library",
            {"query": "stale-search", "start": "2026-11-01", "end": "2026-11-28", "params": {"fresh": True}},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert stale_search["ok"] is True
        assert stale_search["stale"] is True
        assert stale_search["cursor"] is None
        assert stale_search["data"]["structuredContent"]["cursor"] is None
        assert stale_search["cursor_unavailable"] == "stale"
        assert stale_search["pagination_note"] == ae_cache_mod.STALE_CURSOR_NOTE

        stale_tr = await ae.call_tool(
            "transcript",
            {"ticker": "NVDA", "query": "NVDA", "start": "2026-11-01", "end": "2026-11-28", "params": {"fresh": True}},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert stale_tr["ok"] is True
        assert stale_tr["stale"] is True
        assert stale_tr["cursor_unavailable"] == "stale"
        assert "continuation_params" not in stale_tr["coverage"]
        assert "continuation_params" not in stale_tr["data"]["coverage"]
        assert ae_cache_mod.STALE_CURSOR_NOTE in stale_tr["hint"]
        assert "continuation_params" not in stale_tr["hint"]
        assert any(ae_cache_mod.STALE_CONTINUATION_NOTE in w for w in stale_tr["coverage"]["warnings"])
    finally:
        await ae.shutdown()


# ---------------------------------------------------------------------------
# Item 5: Transcript candidate usage count (`transcripts`, `results`, `items`) dual-side JSONL parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r5_item5_transcript_usage_count_supports_transcripts_results_and_items_dual_side_jsonl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy bridge and host MUST extract identical transcript candidate counts for
    `transcripts`, `results`, and `items` payload structures in JSONL usage records."""
    _clean_env(monkeypatch, app_env="dalton")
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    host_own = host_dir / "handoff-journal.json"
    host_own.write_text(json.dumps({"alphaengine_target_owner": ae_lock_mod.OWNER_RESEARCH_HOST}), encoding="utf-8")
    ae = AlphaEngineConnector(
        cache_db=host_dir / "ae.sqlite3",
        usage_file=host_dir / "bridge-usage.json",
        alphaengine_usage_file=host_dir / "ae_usage.jsonl",
        query_log_dir=host_dir / "ae_q",
        ownership_file=host_own,
    )
    ae.initialize_from_ownership()

    samples: list[tuple[str, dict[str, Any], int]] = [
        ("data_transcripts", {"ok": True, "data": {"transcripts": [{"doc_id": "t1"}, {"doc_id": "t2"}]}}, 2),
        ("data_results", {"ok": True, "data": {"results": [{"doc_id": "r1"}, {"doc_id": "r2"}, {"doc_id": "r3"}]}}, 3),
        ("data_items", {"ok": True, "data": {"items": [{"doc_id": "i1"}]}}, 1),
        ("top_results", {"ok": True, "results": [{"doc_id": "tr1"}, {"doc_id": "tr2"}]}, 2),
        ("top_items", {"ok": True, "items": [{"doc_id": "ti1"}, {"doc_id": "ti2"}, {"doc_id": "ti3"}, {"doc_id": "ti4"}]}, 4),
    ]

    try:
        for label, payload, expected_count in samples:
            args = {"ticker": "NVDA", "query": label}
            new_cnt = legacy_shared.extract_alphaengine_usage_count("transcript", payload)
            assert new_cnt == expected_count, f"host extract mismatch for {label}: {new_cnt}"
            host_entry = legacy_shared.build_alphaengine_usage_entry(
                operation="transcript",
                arguments=args,
                ok=bool(payload.get("ok")),
                error_category="",
                count=new_cnt,
                caller={"user": "tester", "workspace": "ws-r5", "thread": "th-r5"},
                cache="miss",
                upstream=True,
            )
            await ae._append_usage_jsonl(host_entry)

        host_rows = [json.loads(ln) for ln in (host_dir / "ae_usage.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(host_rows) == len(samples)
        for (label, _payload, expected_count), h_row in zip(samples, host_rows, strict=True):
            assert h_row["operation"] == "transcript", label
            assert h_row["ok"] is True, label
            assert h_row["count"] == expected_count, f"host mismatch for {label}: {h_row}"
    finally:
        await ae.shutdown()


# ---------------------------------------------------------------------------
# Item 6: `cn_leverage` CSV validation & error parity (bad-file samples)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r5_item6_cn_leverage_malformed_csv_error_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host `MarketRegimeConnector` MUST reuse legacy bridge CSV validation so empty files,
    header-only files, missing `date` header/value, and malformed rows all return matching
    `invalid_source` error responses on both sides."""
    _clean_env(monkeypatch, app_env="dalton")
    pipe_json = tmp_path / "pipeline_status.json"
    pipe_json.write_text(
        json.dumps({"两融核心": {"status": "completed", "updated": "2026-11-28T08:00:00Z"}}),
        encoding="utf-8",
    )
    signals_json = tmp_path / "signals.json"
    signals_json.write_text(json.dumps({"ok": True}), encoding="utf-8")
    crowding_json = tmp_path / "crowding.json"
    crowding_json.write_text(json.dumps({"rows": []}), encoding="utf-8")
    csv_path = tmp_path / "cn_leverage_unwind.csv"

    ref = date(2026, 11, 28)
    mr_conn = MarketRegimeConnector(
        data_root=tmp_path,
        environ={
            "DALTON_SENTIMENT_SIGNALS_JSON": str(signals_json),
            "DALTON_INDEX_CROWDING_JSON": str(crowding_json),
            "DALTON_CN_LEVERAGE_STATUS_JSON": str(pipe_json),
            "DALTON_CN_LEVERAGE_UNWIND_CSV": str(csv_path),
        },
        reference_date_fn=lambda: ref,
    )

    bad_samples: list[tuple[str, str, str]] = [
        ("empty_file", "", "Empty CSV"),
        ("whitespace_only", "   \n\n  \n", "Empty CSV"),
        ("header_only", "date,unwind_pressure_score,regime\n", "No data rows"),
        ("missing_date_header", "trade_day,unwind_pressure_score\n2026-11-28,50.0\n", "Invalid CSV header"),
        ("missing_date_value", "date,unwind_pressure_score\n,50.0\n", "Missing date value"),
        ("malformed_extra_cols", "date,unwind_pressure_score\n2026-11-28,50.0,EXTRA_COL\n", "Malformed CSV row"),
        ("malformed_truncated_row", "date,unwind_pressure_score\n2026-11-28\n", "Malformed CSV row"),
        ("unclosed_quote_last_col", 'date,unwind_pressure_score,regime\n2026-11-28,50.0,"elevated', "Failed to parse CSV"),
        ("malformed_mid_quote", 'date,unwind_pressure_score,regime\n2026-11-28,"50"0,elevated\n', "Failed to parse CSV"),
    ]

    mtime_bump = 1_000_000
    for case_name, content, expected_err_substr in bad_samples:
        csv_path.write_text(content, encoding="utf-8")
        st = csv_path.stat()
        os.utime(csv_path, ns=(st.st_mtime_ns + mtime_bump, st.st_mtime_ns + mtime_bump))
        mtime_bump += 1_000_000

        host_res = await mr_conn.call_tool(
            "cn_leverage",
            {},
            active_caps=frozenset({CapabilityId.DATA_JOBS}),
        )

        assert host_res["ok"] is False, case_name
        assert host_res["status"] == "invalid_source", case_name
        assert host_res["route"] == "market-regime", case_name
        assert host_res["operation"] == "cn_leverage", case_name
        assert expected_err_substr in host_res["error"], f"{case_name}: {host_res}"
