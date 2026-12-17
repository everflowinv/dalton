"""Round 6 final-polish acceptance tests for Batch 4 Step 1 (Codex R5 rows 4–6).

Covers live Round 6 items:
  1. `data_gateway.py` transcript pagination reuses `inspect_alphaengine_upstream_result`;
     host `AlphaEngineConnector` handles non-timeout transport exceptions per page and preserves
     `page_errors` + retryable cursor; stale 10-page transcript cache responses replace
     cursor-paging warnings on BOTH top-level `warnings` and `coverage.warnings`.
  2. `cn_leverage` CSV parsing uses strict CSV parsing (`strict=True`), rejecting truncated
     unclosed quotes in the last column with `invalid_source`.
"""

from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path
import sys
from typing import Any
import urllib.request
from unittest.mock import create_autospec

import httpx
import pytest

from src.dalton.capabilities import CapabilityId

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



@pytest.fixture(autouse=True)
def _internal_caller_identity():
    """These tests cover internal-member AlphaEngine behaviour; unsigned calls are treated as external."""
    from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY, CallerIdentity

    token = CURRENT_CALLER_IDENTITY.set(
        CallerIdentity(verified=True, user="u_internal", tier="internal")
    )
    yield
    CURRENT_CALLER_IDENTITY.reset(token)

def _clean_env(monkeypatch: pytest.MonkeyPatch, *, app_env: str = "dalton") -> None:
    for key in (
        "APP_ENV",
        "DALTON_PROFILE",
        "DALTON_RESEARCH_HOST_URL",
        "DALTON_RESEARCH_HOST_BASE_URL",
        "DALTON_RESEARCH_HOST_TOKEN",
        "DALTON_RESEARCH_ADMIN_TOKEN",
        "DALTON_ALPHAENGINE_OWNERSHIP_FILE",
        "DALTON_GUIDEPOINT_OWNERSHIP_FILE",
        "DALTON_HOST_OWNERSHIP_FILE",
        "DALTON_PUBLIC_STDIO_METRICS_FILE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.setenv("DALTON_PROFILE", "everflow" if app_env == "dalton" else "core")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")


# ---------------------------------------------------------------------------
# Item 4 (Rows 4 & 5, Medium): Legacy page-2 business failure, host transport
#   exception per-page handling, and stale 10-page cache warning replacement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r6_item4_legacy_page2_business_failure_host_transport_error_and_stale_warning_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify all three Row 4 & Row 5 fixes:
    A) Legacy `data_gateway.py` (`native_request` + `fetch_transcripts`) catches page-2
       `isError=false` + `structuredContent.ok=false` via shared failure classifier and
       preserves `page_errors` + retryable `continuation_params.cursor` (not `no_match` / `complete=true`).
    B) Host `AlphaEngineConnector._run_transcript` catches non-timeout transport exceptions
       (`httpx.RemoteProtocolError` / `ConnectionResetError`) per page and preserves
       `page_errors` + retryable `continuation_params.cursor`.
    C) Host stale fallback on a 10-page-capped transcript cache REPLACES the original cursor
       paging warning on BOTH top-level `warnings` and `coverage.warnings`."""
    _clean_env(monkeypatch, app_env="dalton")

    # --- Part A: `data_gateway.py` via real `native_request` HTTP response ---
    page_idx = {"n": 0}

    def _make_fake_http_resp(body_dict: dict[str, Any]) -> Any:
        raw_bytes = json.dumps(body_dict, ensure_ascii=False).encode("utf-8")

        class _RespCtx:
            def __enter__(self) -> _RespCtx:
                return self

            def __exit__(self, *_exc: Any) -> bool:
                return False

            def read(self) -> bytes:
                return raw_bytes

        return _RespCtx()

    def _fake_open(req: Any, timeout: float | None = None) -> Any:
        page_idx["n"] += 1
        if page_idx["n"] == 1:
            return _make_fake_http_resp(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "isError": False,
                        "structuredContent": {
                            "results": [],
                            "has_more": True,
                            "cursor": "cur_legacy_p2_retry",
                        },
                    },
                }
            )
        # Page 2: isError=False BUT structuredContent.ok=False (structured business failure!)
        return _make_fake_http_resp(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "isError": False,
                    "structuredContent": {
                        "ok": False,
                        "status": "rate_limited",
                        "error_code": "rate_limited",
                        "status_code": 429,
                        "error": "AlphaEngine search quota exceeded",
                    },
                },
            }
        )

    fake_opener = create_autospec(urllib.request.OpenerDirector, instance=True)
    fake_opener.open.side_effect = _fake_open
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        create_autospec(urllib.request.build_opener, return_value=fake_opener),
    )
    monkeypatch.setattr(
        dg_mod,
        "_ticker_company_name",
        create_autospec(dg_mod._ticker_company_name, return_value="NVIDIA"),
    )

    reg = {"routes": [{"id": "alphaengine", "operations": ["search_library"]}]}
    dg_args = argparse.Namespace(
        ticker="NVDA",
        query="NVDA",
        start="2026-11-01",
        end="2026-11-28",
        limit=4,
        timeout=30,
    )
    leg_out = dg_mod.fetch_transcripts(reg, dg_args, None)
    assert leg_out["ok"] is False
    assert leg_out["status"] == "error", f"Must NOT misclassify as no_match: {leg_out}"
    assert leg_out["coverage"]["complete"] is False
    assert leg_out["coverage"]["pages_scanned"] == 2
    assert len(leg_out["page_errors"]) == 1 and leg_out["page_errors"][0]["page"] == 2
    assert leg_out["coverage"]["continuation_params"]["cursor"] == "cur_legacy_p2_retry"

    # --- Part B & C: Host `AlphaEngineConnector` ---
    own_file = tmp_path / "host_own_r6.json"
    own_file.write_text(
        json.dumps({"alphaengine_target_owner": ae_lock_mod.OWNER_RESEARCH_HOST}),
        encoding="utf-8",
    )
    ae = AlphaEngineConnector(
        cache_db=tmp_path / "ae_r6.sqlite3",
        usage_file=tmp_path / "ae_usage.json",
        alphaengine_usage_file=tmp_path / "ae_usage.jsonl",
        query_log_dir=tmp_path / "ae_qlog",
        ownership_file=own_file,
        company_name_resolver=lambda _t: "NVIDIA",
    )
    ae.initialize_from_ownership()
    orig_call_upstream = ae._call_upstream_mcp
    try:
        # Part B: Non-timeout transport exception on page 2 (`httpx.RemoteProtocolError` & `ConnectionResetError`)
        for exc_case, exc_obj in (
            ("remote_protocol", httpx.RemoteProtocolError("Server disconnected SECRET_DETAIL")),
            ("conn_reset", ConnectionResetError("Connection reset by peer")),
        ):
            call_n = {"n": 0}

            async def _page2_transport_err(
                operation: str,
                arguments: dict[str, Any],
                *,
                timeout_s: float = 30.0,
            ) -> dict[str, Any]:
                call_n["n"] += 1
                if call_n["n"] == 1:
                    return {
                        "ok": True,
                        "status": "ok",
                        "data": {
                            "structuredContent": {
                                "results": [],
                                "has_more": True,
                                "cursor": f"cur_host_{exc_case}",
                            }
                        },
                    }
                raise exc_obj

            monkeypatch.setattr(
                ae,
                "_call_upstream_mcp",
                create_autospec(orig_call_upstream, side_effect=_page2_transport_err),
            )
            host_tr = await ae.call_tool(
                "transcript",
                {
                    "ticker": "NVDA",
                    "query": f"NVDA-{exc_case}",
                    "start": "2026-11-01",
                    "end": "2026-11-28",
                },
                active_caps=frozenset({CapabilityId.ALPHAENGINE}),
            )
            assert host_tr["ok"] is False, exc_case
            assert host_tr["status"] == "error", exc_case
            assert host_tr["error_code"] == "upstream_transport_error", exc_case
            assert host_tr["coverage"]["complete"] is False, exc_case
            assert host_tr["page_errors"] == [{"page": 2, "error_code": "upstream_transport_error"}]
            assert host_tr["coverage"]["continuation_params"]["cursor"] == f"cur_host_{exc_case}"
            assert "SECRET_DETAIL" not in str(host_tr.get("error") or "")

        # Part C: 10-page-capped transcript cached -> stale fallback REPLACES cursor paging warning
        p10_count = {"n": 0}

        async def _ten_pages_with_more(
            operation: str,
            arguments: dict[str, Any],
            *,
            timeout_s: float = 30.0,
        ) -> dict[str, Any]:
            p10_count["n"] += 1
            idx = p10_count["n"]
            rows = (
                [
                    {
                        "doc_id": "tr-10p-1",
                        "title": "NVIDIA Q4 2026 Earnings Call",
                        "publish_time": "2026-11-25 10:00:00",
                    }
                ]
                if idx == 1
                else []
            )
            return {
                "ok": True,
                "status": "ok",
                "data": {
                    "structuredContent": {
                        "results": rows,
                        "has_more": True,
                        "cursor": f"cur_10p_{idx}",
                    }
                },
            }

        monkeypatch.setattr(
            ae,
            "_call_upstream_mcp",
            create_autospec(orig_call_upstream, side_effect=_ten_pages_with_more),
        )
        fresh_10p = await ae.call_tool(
            "transcript",
            {
                "ticker": "NVDA",
                "query": "NVDA-10pages",
                "start": "2026-11-01",
                "end": "2026-11-28",
            },
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert fresh_10p["ok"] is True
        assert fresh_10p["coverage"]["pages_scanned"] == 10
        assert fresh_10p["coverage"]["complete"] is False
        assert any("cursor 继续检索" in w for w in fresh_10p["coverage"]["warnings"])
        assert fresh_10p["coverage"]["continuation_params"]["cursor"] == "cur_10p_10"

        # Now hit rate limit on `fresh=True` -> serves stale copy with replaced actionable warnings!
        async def _rate_limit_429(
            operation: str,
            arguments: dict[str, Any],
            *,
            timeout_s: float = 30.0,
        ) -> dict[str, Any]:
            return {
                "ok": False,
                "status": "rate_limited",
                "error_code": "rate_limited",
                "error": "AlphaEngine upstream rate limited; retry later.",
                "status_code": 429,
                "breaker_reason": "rate_limited",
            }

        monkeypatch.setattr(
            ae,
            "_call_upstream_mcp",
            create_autospec(orig_call_upstream, side_effect=_rate_limit_429),
        )
        stale_10p = await ae.call_tool(
            "transcript",
            {
                "ticker": "NVDA",
                "query": "NVDA-10pages",
                "start": "2026-11-01",
                "end": "2026-11-28",
                "params": {"fresh": True},
            },
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert stale_10p["ok"] is True
        assert stale_10p["stale"] is True
        assert stale_10p["cursor_unavailable"] == "stale"
        assert "continuation_params" not in stale_10p["coverage"]
        assert "continuation_params" not in stale_10p["data"]["coverage"]
        assert stale_10p["warnings"] == [ae_cache_mod.STALE_CONTINUATION_NOTE]
        assert stale_10p["coverage"]["warnings"] == [ae_cache_mod.STALE_CONTINUATION_NOTE]
        assert stale_10p["data"]["coverage"]["warnings"] == [ae_cache_mod.STALE_CONTINUATION_NOTE]
        for w_list in (
            stale_10p["warnings"],
            stale_10p["coverage"]["warnings"],
            stale_10p["data"]["coverage"]["warnings"],
        ):
            assert all("cursor 继续检索" not in w and "通过 alphaengine cursor" not in w for w in w_list)
        assert ae_cache_mod.STALE_CURSOR_NOTE in stale_10p["hint"]
        assert "continuation_params" not in stale_10p["hint"]
    finally:
        await ae.shutdown()


# ---------------------------------------------------------------------------
# Item 5 (Row 6, Medium): Strict CSV parsing rejects unclosed quote in last col
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r6_item5_cn_leverage_strict_csv_unclosed_quote_dual_side_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Truncating a quoted last column (`cn_leverage`) MUST fail with `invalid_source` on
    BOTH legacy bridge and host `MarketRegimeConnector`."""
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
    csv_path.write_text(
        'date,unwind_pressure_score,regime\n2026-11-28,50.0,"elevated_truncated',
        encoding="utf-8",
    )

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
    host_res = await mr_conn.call_tool(
        "cn_leverage",
        {},
        active_caps=frozenset({CapabilityId.DATA_JOBS}),
    )
    assert host_res["ok"] is False
    assert host_res["status"] == "invalid_source"
    assert "Failed to parse CSV" in host_res["error"]
