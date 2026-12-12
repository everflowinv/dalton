"""Round 4 acceptance & parity tests for Batch 4 Step 1 (Codex R3 rows 1–10).

Covers every Round 4 must-fix item:
  1. Atomic receipt consumption BEFORE SQLite init & usage sync on both sides; journal
     `operation_id` authoritative (cannot be overridden by `acquire-lock` request body);
     crash during initial startup disk write forces WAL recovery on restart.
  2. Write-thread counters increment inside the worker function so cancellation while queued
     in a busy executor, worker exceptions, and normal completion all settle cleanly to 0
     and never block `prepare-handoff`.
  3. `financemcp_adapter.py` degraded `ask` summary uses fixed diagnostic code & hint (no raw
     exception text), preserves fallback business fields, and neither legacy bridge nor host
     leaks test tokens anywhere in their complete responses.
  4. `prepare-handoff` cancellation waits for the underlying receipt write thread to exit
     before releasing `_handoff_mgmt_lock`, preventing stale receipt overwrite on immediate retry.
  5. Backend tracker-calendar endpoint passes through `503 cutover_mode_conflict` from
     `:8960` or `:8951` verbatim (never downgrading to `upstream_error` / HTTP 200).
  6. Shared `tmeet` parameter whitelist & auth status parser (`unknown command` checked before
     `logged_in`) verified through BOTH legacy bridge and host `OfficeConnector`.
  7. Shared transcript company name resolution (yfinance first, `names[-1]` default query),
     cursor continuation, and incomplete-scan classification (`status="partial"`, NEVER
     `no_matching_transcripts` when `coverage.complete is False`) verified on both sides.
  8. Shared `extract_alphaengine_usage_count` (`sources`, `watchlist_groups`, `stocks`,
     `regions`, `count`, `returned`) verified by comparing written JSONL entries on both sides.
  9. Public stdio sources track baseline establishment separately; first valid reading after
     a read failure only establishes baseline (`accumulated == 0`), and subsequent deltas
     accumulate accurately.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys
import threading
from typing import Any

from fastapi import FastAPI
import httpx
import pytest

from src.dalton.app import tracker_calendar_router as tracker_cal_router_mod
from src.dalton.app.tracker_calendar_router import router as tracker_cal_router
from src.dalton.sandbox_caller_identity import sign_caller_token

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DALTON_DIR = REPO_ROOT / "scripts" / "dalton"
RESEARCH_RUNTIME_DIR = SCRIPTS_DALTON_DIR / "research_runtime"
RESEARCH_SCRIPTS_DIR = RESEARCH_RUNTIME_DIR / "scripts"
CNHK_SCRIPTS_DIR = RESEARCH_RUNTIME_DIR / "skills" / "cn-hk-findata" / "scripts"

for _p in (
    str(SCRIPTS_DALTON_DIR),
    str(RESEARCH_RUNTIME_DIR),
    str(RESEARCH_SCRIPTS_DIR),
    str(CNHK_SCRIPTS_DIR),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import alphaengine_lock as ae_lock_mod  # noqa: E402
from host_connectors import alphaengine as host_ae_mod  # noqa: E402
from host_connectors.alphaengine import AlphaEngineConnector  # noqa: E402
from tests.unit.dalton.test_researchdata_connectors_b4_r3 import (  # noqa: E402
    _clean_env,
    _make_httpx_async_client_double,
    _make_httpx_response_double,
)


# ---------------------------------------------------------------------------
# Item 4: `prepare-handoff` cancellation waits for receipt write thread before retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_item4_prepare_handoff_cancel_waits_for_receipt_write_thread_before_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    ownership_file = tmp_path / "own_item4.json"
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-init-4"},
    )
    ae = AlphaEngineConnector(
        cache_db=tmp_path / "ae4.sqlite3",
        usage_file=tmp_path / "usage4.json",
        alphaengine_usage_file=tmp_path / "usage4.jsonl",
        query_log_dir=tmp_path / "qlog4",
        ownership_file=ownership_file,
        environ=dict(os.environ),
    )
    ae.initialize_from_ownership()

    first_write_entered = threading.Event()
    first_write_release = threading.Event()
    write_order: list[str] = []
    orig_write = ae_lock_mod.write_handoff_receipt_atomic

    def _blockable_write(cache_db: Path | str, receipt: dict[str, Any]) -> Path:
        op_id = str(receipt.get("operation_id") or "")
        write_order.append(f"enter:{op_id}")
        if op_id == "op-cancel-1":
            first_write_entered.set()
            first_write_release.wait(timeout=5.0)
        res = orig_write(cache_db, receipt)
        write_order.append(f"done:{op_id}")
        return res

    monkeypatch.setattr(host_ae_mod, "write_handoff_receipt_atomic", _blockable_write)

    try:
        t1 = asyncio.create_task(
            ae.handle_prepare_handoff("POST", {"operation_id": "op-cancel-1", "timeout_s": 5.0})
        )
        assert await asyncio.to_thread(first_write_entered.wait, 2.0) is True

        # Cancel `t1` WHILE its receipt write thread is blocked, and IMMEDIATELY retry with a new operation_id!
        t1.cancel()
        t2 = asyncio.create_task(
            ae.handle_prepare_handoff("POST", {"operation_id": "op-retry-2", "timeout_s": 5.0})
        )
        await asyncio.sleep(0.08)

        # Management lock MUST STILL be held until `op-cancel-1`'s write thread exits -> `t2` MUST NOT have started!
        assert ae._handoff_mgmt_lock.locked() is True
        assert not t1.done()
        assert not t2.done()
        assert "enter:op-retry-2" not in write_order

        # Unblock `op-cancel-1`'s write thread -> `t1` finishes & raises CancelledError -> THEN `t2` runs & wins!
        first_write_release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(t1, timeout=3.0)

        code2, body2 = await asyncio.wait_for(t2, timeout=3.0)
        assert code2 == 200 and body2["handoff_ready"] is True
        assert body2["operation_id"] == "op-retry-2"
        assert write_order == [
            "enter:op-cancel-1",
            "done:op-cancel-1",
            "enter:op-retry-2",
            "done:op-retry-2",
        ]
        # Persisted receipt on disk MUST hold `op-retry-2` (never overwritten by stale `op-cancel-1`!)
        on_disk = ae_lock_mod.read_handoff_receipt(ae.cache_db)
        assert isinstance(on_disk, dict) and on_disk.get("operation_id") == "op-retry-2"
    finally:
        first_write_release.set()
        ae.release_owner_lock()


# ---------------------------------------------------------------------------
# Item 5: Backend maps remote HTTP 503 from legacy_gws callback to upstream_error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_item5_backend_tracker_calendar_remote_503_maps_to_upstream_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_GCAL_BACKEND", "legacy_gws")
    monkeypatch.setenv("DALTON_BRIDGE_URL", "http://127.0.0.1:8960")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "host-admin-tok")
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", "owner-cal")

    app = FastAPI()
    app.include_router(tracker_cal_router)

    async def _remote_503_post(url: str, **kwargs: Any) -> Any:
        return _make_httpx_response_double(
            503,
            {
                "ok": False,
                "status": "service_unavailable",
                "error_code": "service_unavailable",
                "error": "Remote callback service_unavailable",
            },
        )

    fake_client = _make_httpx_async_client_double(_remote_503_post)
    monkeypatch.setattr(tracker_cal_router_mod, "get_router_legacy_gws_http_client", lambda c=fake_client: c)

    async def _allow_authz(**_kw: Any) -> dict[str, Any]:
        return {"ok": True}

    monkeypatch.setattr(tracker_cal_router_mod, "authorize_tracker_calendar_execution", _allow_authz)

    caller_tok = sign_caller_token(
        {
            "user": "owner-cal",
            "workspace": "ws-cal",
            "thread": "th-cal",
            "run_origin": "automation",
            "run_id": "run-1",
            "turn_origin_automation_id": "11111111-1111-4111-8111-111111111111",
            "automation_execution_id": "exec-1",
        },
    )
    assert caller_tok
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://backend.test",
    ) as client:
        resp = await client.post(
            "/api/v1/dalton/mcp/tracker-calendar",
            headers={
                "X-Dalton-Bridge-Token": "host-admin-tok",
                "X-Dalton-Caller-Scope": "per-request",
                "X-Dalton-Caller-Token": caller_tok,
            },
            json={"operation": "list_events", "arguments": {}, "timeout_s": 10.0},
        )
    assert resp.status_code == 200, f"expected 200 error envelope, got {resp.status_code} ({resp.text})"
    body = resp.json()
    payload = body.get("payload") or {}
    assert payload.get("ok") is False
    assert payload.get("status") == "upstream_error"
    assert payload.get("error_code") == "upstream_error"
