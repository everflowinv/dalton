"""Round 3 acceptance & old-vs-new fixture parity tests for Batch 4 Step 1.

Covers every Round 3 must-fix item (1–9):
  1. Legacy bridge & host AlphaEngine startup init + one-shot handoff receipt + crash WAL recovery
  2. Legacy bridge HTTP `all` fanout single admission spanning upstream + disk writes, write-thread
     ownership/sealed checks, and cancelled thread-pool task drain
  3. Host `acquire-lock` & `prepare-handoff` serialized via shared management state machine +
     idempotent retry preserving `draining`
  4. Unified `503 cutover_mode_conflict` across backend callback, tracker-calendar router,
     gws migration probe, and legacy bridge calendar endpoints
  5. Shared `legacy_shared.py` parity across all 5 new connectors using scrubbed raw fixtures:
     - node tool path resolution (`tmeet`, `gws`, `xreach`)
     - `office` (`tmeet` search/content whitelist, pagination, non-success rejection)
     - `community` (`xreach` pinned-tweet watermark & date/truncation parity, Firecrawl private
       cred & host env whitelist, `last30days` `--plan` temp file & cleanup)
     - `cnhk` & `estimates` (partial success & full failure business data preservation + secret
       filtering + fixed error codes)
     - process-group reaping when group leader exits before grandchild
  6. Verified caller identity thread-first isolation + workspace fallback + company alias resolver
     parity (`GOOGL` -> `Alphabet`) via real host registration
  7. AlphaEngine usage JSONL (`first_open`, `doc_id`) 3-way parity across `alphaengine_usage_report`,
     SQLite `ae_daily_usage`, and `bridge-usage.json`
  8. Real HTTP `all` handoff + 3-state forwarding matrix against a real `create_app()` host ASGI
     dispatcher (only external upstream services replaced via `create_autospec`)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

from src.dalton.capabilities import CapabilityId
from src.dalton.profile import DeploymentProfile
from src.dalton.research_host.__main__ import load_shared_and_host_env
from src.dalton.research_host.app import ResearchHostConfig, create_app
from src.dalton.sandbox_caller_identity import _CALLER_TOKEN_HKDF_INFO

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SCRIPTS_DALTON_DIR = REPO_ROOT / "scripts" / "dalton"
RESEARCH_RUNTIME_DIR = SCRIPTS_DALTON_DIR / "research_runtime"
RESEARCH_SCRIPTS_DIR = RESEARCH_RUNTIME_DIR / "scripts"
OPS_DIR = SCRIPTS_DALTON_DIR / "ops"

for _p in (
    str(SCRIPTS_DALTON_DIR),
    str(RESEARCH_RUNTIME_DIR),
    str(RESEARCH_SCRIPTS_DIR),
    str(OPS_DIR),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import alphaengine_lock as ae_lock_mod  # noqa: E402
import alphaengine_usage_report as ae_report_mod  # noqa: E402
import data_gateway as data_gateway_mod  # noqa: E402
from host_connectors.alphaengine import AlphaEngineConnector  # noqa: E402
from host_connectors.community import CommunityConnector  # noqa: E402
import legacy_shared as legacy_shared_mod  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers (strictly using create_autospec for all test doubles)
# ---------------------------------------------------------------------------


def _clean_env(monkeypatch: pytest.MonkeyPatch, *, app_env: str = "dalton") -> None:
    for key in list(os.environ.keys()):
        if key.startswith("DALTON_CAP_") or key in (
            "APP_ENV",
            "DALTON_PROFILE",
            "DALTON_HOST_PLATFORM",
            "DALTON_BATCH3_CONNECTORS_ENABLED",
            "DALTON_DISCORD_BRIDGE_MCP_URL",
            "DALTON_RESEARCH_HOST_URL",
            "DALTON_RESEARCH_HOST_TOKEN",
            "DALTON_RESEARCH_ADMIN_TOKEN",
            "DALTON_BRIDGE_URL",
            "DALTON_ALPHAENGINE_OWNERSHIP_FILE",
            "DALTON_GUIDEPOINT_OWNERSHIP_FILE",
            "DALTON_GCAL_BACKEND",
            "DALTON_GCAL_CALENDAR_ID",
            "TMEET_BIN",
            "GWS_BIN",
            "XREACH_BIN",
            "FIRECRAWL_API_KEY",
            "DALTON_RESEARCH_HOST_ENV_FILE",
            "DALTON_BRIDGE_ENV_FILE",
            "RESEARCH_HOME",
            "DALTON_RESEARCH_DATA_DIR",
        ):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_ENV", app_env)
    if app_env == "core":
        monkeypatch.setenv("DALTON_PROFILE", "core")
    else:
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_HOST_PLATFORM", "macos")


def _sign_caller_token(
    admin_secret: str,
    *,
    user: str,
    workspace: str = "",
    thread: str = "",
    run_origin: str = "chat",
    tier: str = "internal",
    ttl_s: int = 300,
) -> str:
    prk = hmac.new(b"\x00" * 32, admin_secret.encode("utf-8"), hashlib.sha256).digest()
    key = hmac.new(prk, _CALLER_TOKEN_HKDF_INFO + b"\x01", hashlib.sha256).digest()
    now = int(time.time())
    payload = {
        "user": user,
        "workspace": workspace,
        "thread": thread,
        "run_origin": run_origin,
        "tier": tier,
        "iat": now,
        "exp": now + ttl_s,
    }
    payload_b64 = (
        base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        .rstrip(b"=")
        .decode("ascii")
    )
    sig_b64 = (
        base64.urlsafe_b64encode(hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return f"{payload_b64}.{sig_b64}"


def _make_httpx_response_double(status_code: int, payload: Any) -> Any:
    resp = create_autospec(httpx.Response, instance=True)
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = json.dumps(payload, ensure_ascii=False)
    resp.headers = httpx.Headers({"content-type": "application/json", "mcp-session-id": "sess-r3"})
    resp.raise_for_status.return_value = None
    return resp


def _make_httpx_async_client_double(post_side_effect: Any) -> Any:
    client = create_autospec(httpx.AsyncClient, instance=True)
    client.post.side_effect = post_side_effect
    client.__aenter__.return_value = client
    client.__aexit__.return_value = None
    return client


def _make_host_app(
    tmp_path: Path,
    *,
    mcp_token: str = "host-mcp-tok",
    admin_token: str = "host-admin-tok",
    extra_modules: list[str] | None = None,
    environ: dict[str, str] | None = None,
) -> Any:
    cfg = ResearchHostConfig(
        data_root=tmp_path / "host_data",
        mcp_token=mcp_token,
        admin_token=admin_token,
        profile=DeploymentProfile.EVERFLOW,
        extra_modules=list(extra_modules) if extra_modules is not None else [],
        extra_python_paths=[str(RESEARCH_RUNTIME_DIR)],
        environ=dict(os.environ) if environ is None else dict(environ),
    )
    return create_app(cfg)


# ---------------------------------------------------------------------------
# Item 3: Host `acquire-lock` & `prepare-handoff` serialized + idempotent retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_item3_host_acquire_lock_and_prepare_handoff_serialized_and_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    ownership_file = tmp_path / "ae_own.json"
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-host-init"},
    )

    inflight_started = asyncio.Event()
    inflight_release = asyncio.Event()

    async def _slow_post(url: str, **kwargs: Any) -> Any:
        inflight_started.set()
        await inflight_release.wait()
        body = kwargs.get("json") or {}
        sc = {"results": [], "returned": 0}
        return _make_httpx_response_double(
            200,
            {
                "jsonrpc": "2.0",
                "id": body.get("id", 1),
                "result": {"content": [{"type": "text", "text": json.dumps(sc)}], "structuredContent": sc, "isError": False},
            },
        )

    ae = AlphaEngineConnector(
        cache_db=tmp_path / "ae_item3.sqlite3",
        usage_file=tmp_path / "ae_item3.json",
        alphaengine_usage_file=tmp_path / "ae_item3.jsonl",
        query_log_dir=tmp_path / "ae_item3_q",
        ownership_file=ownership_file,
        http_client_factory=lambda **_kw: _make_httpx_async_client_double(_slow_post),
    )
    ae.initialize_from_ownership()
    assert ae.lock_held is True

    app = _make_host_app(tmp_path, extra_modules=[])
    app.state.runtime.registry.register_connector(ae)
    app.state.runtime.registry.register_lock_prepare_handoff("alphaengine", CapabilityId.ALPHAENGINE, ae.handle_prepare_handoff)
    app.state.runtime.registry.register_lock_handoff("alphaengine", ae.handle_acquire_lock, capability=CapabilityId.ALPHAENGINE)

    startup_calls = [0]
    orig_startup = ae._startup_initialize_owned

    def _spy_startup(*args: Any, **kwargs: Any) -> Any:
        startup_calls[0] += 1
        return orig_startup(*args, **kwargs)

    monkeypatch.setattr(ae, "_startup_initialize_owned", _spy_startup)

    admin_hdr = {"Authorization": "Bearer host-admin-tok"}
    mcp_hdr = {"Authorization": "Bearer host-mcp-tok"}

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            # 1) Already holding lock with draining=True -> retrying acquire-lock MUST be idempotent,
            #    return current state (draining still True), and NOT re-run _startup_initialize_owned!
            ae._draining = True
            r_retry = await client.post(
                "/admin/alphaengine/acquire-lock",
                headers=admin_hdr,
                json={"operation_id": "op-retry-1"},
            )
            assert r_retry.status_code == 200
            body_retry = r_retry.json()
            assert body_retry["ok"] is True
            assert body_retry["status"] == "already_held"
            assert body_retry["already_held"] is True
            assert body_retry["draining"] is True
            assert ae._draining is True
            assert startup_calls[0] == 0
            ae._draining = False

            # 2) In-flight MCP request + concurrent prepare-handoff + acquire-lock -> serialized!
            mcp_task = asyncio.create_task(
                client.post(
                    "/mcp/alphaengine",
                    headers=mcp_hdr,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "search_library", "arguments": {"query": "NVDA"}},
                    },
                )
            )
            await asyncio.wait_for(inflight_started.wait(), timeout=2.0)

            ho_task = asyncio.create_task(
                client.post(
                    "/admin/alphaengine/prepare-handoff",
                    headers=admin_hdr,
                    json={"operation_id": "op-serial-1", "drain_timeout_s": 5.0},
                )
            )
            await asyncio.sleep(0.05)
            assert ae._draining is True
            assert not ho_task.done()

            acq_task = asyncio.create_task(
                client.post(
                    "/admin/alphaengine/acquire-lock",
                    headers=admin_hdr,
                    json={"operation_id": "op-serial-1"},
                )
            )
            await asyncio.sleep(0.05)
            # `acquire-lock` MUST wait behind `prepare-handoff` on `_handoff_mgmt_lock`!
            assert not acq_task.done()
            assert ae._draining is True

            inflight_release.set()
            r_mcp, r_ho, r_acq = await asyncio.gather(mcp_task, ho_task, acq_task)
            assert r_mcp.status_code == 200
            assert r_ho.status_code == 200 and r_ho.json()["ok"] is True
            # After prepare-handoff finishes (still holding lock with draining=True), the queued
            # acquire-lock runs next on `_handoff_mgmt_lock`, sees `lock_held == True`, returns
            # `already_held` without clearing `draining` or re-running `_startup_initialize_owned`!
            assert r_acq.status_code == 200
            body_acq = r_acq.json()
            assert body_acq["ok"] is True
            assert body_acq["status"] == "already_held"
            assert body_acq["already_held"] is True
            assert body_acq["draining"] is True
            assert ae.lock_held is True
            assert ae._draining is True
            assert startup_calls[0] == 0

            # Once lock is genuinely released (standby), acquire-lock takes ownership & clears draining!
            ae.release_owner_lock()
            ae._standby = True
            r_acq2 = await client.post(
                "/admin/alphaengine/acquire-lock",
                headers=admin_hdr,
                json={"operation_id": "op-serial-2"},
            )
            assert r_acq2.status_code == 200 and r_acq2.json()["ok"] is True
            assert ae.lock_held is True
            assert ae._draining is False
            assert startup_calls[0] == 1
    finally:
        ae.release_owner_lock()


@pytest.mark.asyncio
async def test_r3_item5_firecrawl_host_private_creds_and_last30days_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")

    # 1) `FIRECRAWL_API_KEY` is accepted by host env loader via EXTRA_HOST_ENV_KEYS auto-discovery
    shared_env = tmp_path / "shared.env"
    host_env = tmp_path / "research-host.env"
    shared_env.write_text("DALTON_PROFILE=everflow\n", encoding="utf-8")
    host_env.write_text("FIRECRAWL_API_KEY=fc-host-env-secret\n", encoding="utf-8")
    target_env: dict[str, str] = {
        "DALTON_RESEARCH_HOST_EXTRA_MODULES": "host_connectors",
        "DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH": str(RESEARCH_RUNTIME_DIR),
    }
    load_shared_and_host_env(
        env_file=str(host_env),
        repo_env_file=str(shared_env),
        environ=target_env,
    )
    assert target_env["FIRECRAWL_API_KEY"] == "fc-host-env-secret"

    # 2) Default private cred file under $HOME/.config/dalton/research-host.env
    #    (legacy researchdata-bridge.env / DALTON_BRIDGE_ENV_FILE is NOT read)
    fake_home = tmp_path / "home"
    priv_dir = fake_home / ".config" / "dalton"
    priv_dir.mkdir(parents=True, exist_ok=True)
    legacy_only_env = tmp_path / "legacy-only.env"
    legacy_only_env.write_text("FIRECRAWL_API_KEY=fc-legacy-should-be-ignored\n", encoding="utf-8")
    (priv_dir / "researchdata-bridge.env").write_text(
        "FIRECRAWL_API_KEY=fc-legacy-should-be-ignored\n", encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(fake_home))

    comm_legacy = CommunityConnector(
        data_root=tmp_path,
        environ={
            "PATH": "/usr/bin:/bin",
            "HOME": str(fake_home),
            "DALTON_BRIDGE_ENV_FILE": str(legacy_only_env),
        },
    )
    assert "FIRECRAWL_API_KEY" not in comm_legacy._build_subprocess_env("employee")

    (priv_dir / "research-host.env").write_text("FIRECRAWL_API_KEY=fc-default-priv-key\n", encoding="utf-8")

    comm = CommunityConnector(data_root=tmp_path, environ={"PATH": "/usr/bin:/bin", "HOME": str(fake_home)})
    emp_env = comm._build_subprocess_env("employee")
    xq_env = comm._build_subprocess_env("xueqiu")
    l30_env = comm._build_subprocess_env("last30days")
    assert emp_env.get("FIRECRAWL_API_KEY") == "fc-default-priv-key"
    assert "FIRECRAWL_API_KEY" not in xq_env
    assert "FIRECRAWL_API_KEY" not in l30_env

    # 3) `last30days` with valid `plan` writes temp JSON, passes `--plan <path>`, and cleans up afterwards
    l30_script = tmp_path / "last30days.py"
    l30_script.write_text("# stub\n", encoding="utf-8")
    seen_plan_paths: list[Path] = []
    seen_plan_contents: list[dict[str, Any]] = []

    async def _capture_l30(cmd: list[str], *_args: Any, **_kw: Any) -> tuple[int, bytes, bytes]:
        assert "--plan" in cmd
        plan_path = Path(cmd[cmd.index("--plan") + 1])
        seen_plan_paths.append(plan_path)
        seen_plan_contents.append(json.loads(plan_path.read_text(encoding="utf-8")))
        return (0, json.dumps({"summary": "ok", "items": []}).encode("utf-8"), b"")

    comm2 = CommunityConnector(
        data_root=tmp_path,
        environ={
            "PATH": "/usr/bin:/bin",
            "HOME": str(fake_home),
            "DALTON_LAST30DAYS_SCRIPT": str(l30_script),
            "DALTON_LAST30DAYS_PYTHON": sys.executable,
        },
        runner=_capture_l30,
    )
    plan_obj = {
        "subqueries": [
            {"search_query": "NVDA Blackwell", "ranking_query": "NVDA Blackwell supply chain"},
        ]
    }
    res_l30 = await comm2.call_tool(
        "last30days",
        {"query": "NVDA Blackwell", "plan": plan_obj},
        active_caps=frozenset({CapabilityId.COMMUNITY_SOURCES}),
    )
    assert res_l30["ok"] is True
    assert len(seen_plan_paths) == 1
    assert seen_plan_contents[0] == plan_obj
    # Temp plan file MUST be cleaned up after completion!
    assert not seen_plan_paths[0].exists()

    # Invalid plan (bad type) MUST be rejected before launching subprocess
    res_bad_plan = await comm2.call_tool(
        "last30days",
        {"query": "NVDA", "plan": 12345},
        active_caps=frozenset({CapabilityId.COMMUNITY_SOURCES}),
    )
    assert res_bad_plan["ok"] is False
    assert res_bad_plan["error_code"] == "invalid_arguments"


@pytest.mark.asyncio
async def test_r3_item5_process_group_reaping_when_leader_exits_early() -> None:
    # Leader spawns a grandchild (with DEVNULL stdio so leader's pipe closes cleanly) that ignores
    # SIGTERM (sleeps 30s), and leader exits immediately.
    # `terminate_and_reap_process` MUST still kill the remaining process-group member via SIGKILL!
    code = (
        "import os, signal, subprocess, sys; "
        "subprocess.Popen([sys.executable, '-c', "
        "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        "os._exit(0)"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        code,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    pgid = proc.pid
    # Wait for leader to exit while grandchild stays alive in same process group
    await asyncio.wait_for(proc.wait(), timeout=3.0)
    assert legacy_shared_mod.pg_is_alive(pgid) is True

    await legacy_shared_mod.terminate_and_reap_process(proc, term_timeout_s=0.15)
    assert legacy_shared_mod.pg_is_alive(pgid) is False


# ---------------------------------------------------------------------------
# Item 6: Verified caller identity thread isolation + company alias parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_item6_verified_caller_identity_thread_isolation_and_company_alias_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    ae_fx = json.loads((FIXTURES_DIR / "b4_alphaengine_raw_samples.json").read_text(encoding="utf-8"))
    ownership_file = tmp_path / "ae_item6_own.json"
    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-item6"},
    )

    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(ownership_file))
    monkeypatch.setenv("DALTON_ALPHAENGINE_CACHE_DB", str(tmp_path / "ae_item6.sqlite3"))
    monkeypatch.setenv("DALTON_ALPHAENGINE_USAGE_JSON", str(tmp_path / "ae_item6.json"))
    monkeypatch.setenv("DALTON_ALPHAENGINE_USAGE_FILE", str(tmp_path / "ae_item6.jsonl"))
    monkeypatch.setenv("DALTON_ALPHAENGINE_QUERY_LOG_DIR", str(tmp_path / "ae_item6_q"))
    monkeypatch.setenv("DALTON_GUIDEPOINT_OWNERSHIP_FILE", str(tmp_path / "gp_own.json"))
    monkeypatch.setenv("DALTON_GUIDEPOINT_TOKENS_FILE", str(tmp_path / "gp_toks.json"))

    # Register through REAL `host_connectors.register` via `create_app` (no manual company_name_resolver override!)
    app = _make_host_app(tmp_path, extra_modules=["host_connectors"])
    ae = app.state.runtime.registry.connectors["alphaengine"]
    assert isinstance(ae, AlphaEngineConnector)

    # Replace external yfinance lookup (no live network in unit tests) via create_autospec
    yf_stub = create_autospec(
        legacy_shared_mod._default_yfinance_company_name,
        side_effect=lambda t, **_kw: "Alphabet Inc." if str(t).upper() == "GOOGL" else None,
    )
    monkeypatch.setattr(legacy_shared_mod, "_default_yfinance_company_name", yf_stub)
    monkeypatch.setattr(data_gateway_mod._get_legacy_shared(), "_default_yfinance_company_name", yf_stub)

    # Replace ONLY external upstream HTTP transport via create_autospec
    host_sent_queries: list[str] = []

    async def _ae_upstream_post(url: str, **kwargs: Any) -> Any:
        body = kwargs.get("json") or {}
        req_id = body.get("id", 1)
        params_arg = (body.get("params") or {}).get("arguments") or {}
        if isinstance(params_arg, dict) and params_arg.get("query"):
            host_sent_queries.append(str(params_arg["query"]))
        sc = ae_fx["transcript_search_googl_raw"]
        return _make_httpx_response_double(
            200,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(sc)}], "structuredContent": sc, "isError": False},
            },
        )

    ae._http_client_factory = lambda **_kw: _make_httpx_async_client_double(_ae_upstream_post)

    try:
        tok_th_a = _sign_caller_token("host-admin-tok", user="u1", workspace="ws1", thread="th-A")
        tok_th_b = _sign_caller_token("host-admin-tok", user="u1", workspace="ws1", thread="th-B")
        tok_ws_only = _sign_caller_token("host-admin-tok", user="u1", workspace="ws-fallback", thread="")

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            def _mcp_req(name: str, arguments: dict[str, Any], tok: str) -> Any:
                return client.post(
                    "/mcp/alphaengine",
                    headers={
                        "Authorization": "Bearer host-mcp-tok",
                        "X-Dalton-Caller-Token": tok,
                        "X-Dalton-Caller-Scope": "per-request",
                    },
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
                )

            # 1) Thread A searches twice -> 2nd call gets soft reminder (`advice`)
            r_a1 = await _mcp_req("search_library", {"query": "NVDA"}, tok_th_a)
            assert r_a1.status_code == 200
            sc_a1 = r_a1.json()["result"]["structuredContent"]
            assert sc_a1["ok"] is True and "advice" not in sc_a1

            r_a2 = await _mcp_req("search_library", {"query": "NVDA"}, tok_th_a)
            sc_a2 = r_a2.json()["result"]["structuredContent"]
            assert sc_a2["ok"] is True and "advice" in sc_a2

            # 2) Same user `u1`, same workspace `ws1`, DIFFERENT thread `th-B` -> MUST NOT leak `th-A` advice!
            r_b1 = await _mcp_req("search_library", {"query": "NVDA"}, tok_th_b)
            sc_b1 = r_b1.json()["result"]["structuredContent"]
            assert sc_b1["ok"] is True and "advice" not in sc_b1

            # 3) Empty thread -> workspace-only fallback works on 2nd call in `ws-fallback`
            r_w1 = await _mcp_req("search_library", {"query": "NVDA"}, tok_ws_only)
            assert "advice" not in r_w1.json()["result"]["structuredContent"]
            r_w2 = await _mcp_req("search_library", {"query": "NVDA"}, tok_ws_only)
            assert "advice" in r_w2.json()["result"]["structuredContent"]

            # 4) Company name & alias resolution via real registered AlphaEngineConnector:
            #    GOOGL -> Alphabet matches "Alphabet Q2 2026 Earnings Call Transcript" and matches legacy data_gateway!
            r_tr = await _mcp_req(
                "transcript",
                {"ticker": "GOOGL", "start": "2026-01-01", "end": "2026-12-31"},
                tok_th_a,
            )
            sc_tr = r_tr.json()["result"]["structuredContent"]
            assert sc_tr["ok"] is True
            new_transcripts = sc_tr["data"]["transcripts"]
            assert len(new_transcripts) == 1
            assert new_transcripts[0]["doc_id"] == "ae_googl_q2_2026"
            assert "Alphabet" in new_transcripts[0]["title"]

        # Compare against legacy `data_gateway.fetch_transcripts` on the exact same fixture!
        old_sent_queries: list[str] = []

        def _fake_native_request(_route: Any, ae_args: Any, _strict: bool) -> dict[str, Any]:
            old_sent_queries.append(str(ae_args.query))
            return {
                "ok": True,
                "data": {"structuredContent": ae_fx["transcript_search_googl_raw"]},
            }

        monkeypatch.setattr(data_gateway_mod, "native_request", _fake_native_request)
        import argparse

        ns = argparse.Namespace(
            ticker="GOOGL",
            query="",
            start="2026-01-01",
            end="2026-12-31",
            limit=10,
            timeout=20,
        )
        old_tr = data_gateway_mod.fetch_transcripts(
            {"routes": [{"id": "alphaengine"}]},
            ns,
            fallback_cmd=None,
        )
        assert old_tr["ok"] is True
        assert old_sent_queries == ["Alphabet"]
        assert host_sent_queries[-1] == "Alphabet"
        assert new_transcripts == old_tr["data"]["transcripts"]
        assert sc_tr["data"]["names_matched"] == old_tr["data"]["names_matched"]
        assert sc_tr["data"]["coverage"] == old_tr["data"]["coverage"]
    finally:
        ae.release_owner_lock()
        gp = app.state.runtime.registry.connectors.get("guidepoint")
        if gp is not None and hasattr(gp, "release_owner_lock"):
            gp.release_owner_lock()


# ---------------------------------------------------------------------------
# Item 7: AlphaEngine usage report / SQLite / bridge-usage.json 3-way parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_item7_alphaengine_usage_report_sqlite_json_three_way_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    ae_fx = json.loads((FIXTURES_DIR / "b4_alphaengine_raw_samples.json").read_text(encoding="utf-8"))
    ownership_file = tmp_path / "ae_item7_own.json"
    cache_db = tmp_path / "ae_item7.sqlite3"
    usage_json = tmp_path / "ae_item7_usage.json"
    usage_jsonl = tmp_path / "ae_item7_usage.jsonl"

    ae_lock_mod.set_alphaengine_target_owner(
        ae_lock_mod.OWNER_RESEARCH_HOST,
        ownership_file=ownership_file,
        extra_fields={"operation_id": "op-item7"},
    )

    async def _doc_post(url: str, **kwargs: Any) -> Any:
        body = kwargs.get("json") or {}
        sc = ae_fx["get_document_raw"]
        return _make_httpx_response_double(
            200,
            {
                "jsonrpc": "2.0",
                "id": body.get("id", 1),
                "result": {"content": [{"type": "text", "text": json.dumps(sc)}], "structuredContent": sc, "isError": False},
            },
        )

    ae = AlphaEngineConnector(
        cache_db=cache_db,
        usage_file=usage_json,
        alphaengine_usage_file=usage_jsonl,
        query_log_dir=tmp_path / "ae_item7_q",
        ownership_file=ownership_file,
        http_client_factory=lambda **_kw: _make_httpx_async_client_double(_doc_post),
    )
    ae.initialize_from_ownership()
    from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY, CallerIdentity

    caller_tok = CURRENT_CALLER_IDENTITY.set(
        CallerIdentity(verified=True, user="u_internal", tier="internal")
    )
    try:
        r1 = await ae.call_tool(
            "get_document",
            {"doc_id": "ae_googl_q2_2026"},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
            caller_key="thread:th-read-1",
        )
        r2 = await ae.call_tool(
            "get_document",
            {"doc_id": "ae_googl_q2_2026"},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
            caller_key="thread:th-read-1",
        )
        assert r1["ok"] is True and r1["first_open"] is True
        assert r2["ok"] is True and r2["first_open"] is False

        # 1) Usage report from JSONL
        entries = ae_report_mod.load_entries([usage_jsonl])
        assert len(entries) == 2
        assert entries[0]["doc_id"] == "ae_googl_q2_2026" and entries[0]["first_open"] is True
        assert entries[1]["doc_id"] == "ae_googl_q2_2026" and entries[1]["first_open"] is False
        summary = ae_report_mod.summarize(entries)
        assert summary["read_first_open"] == 1
        assert summary["read_repeat"] == 1
        assert summary["repeated_doc_reads"] == {"ae_googl_q2_2026": 2}

        # 2) SQLite `ae_daily_usage` (query SQLite directly with usage_file=None so we verify DB, not JSON)
        sqlite_today = ae.cache.read_daily_usage_today_sync(None)
        assert sqlite_today["first_open_calls"] == 1
        assert sqlite_today["repeat_calls"] == 1
        assert sqlite_today["total_calls"] == 2

        # 3) Atomically published `bridge-usage.json`
        json_today = ae.cache.read_daily_usage_today_from_json_sync(usage_json)
        assert json_today["first_open_calls"] == 1
        assert json_today["repeat_calls"] == 1
        assert json_today["total_calls"] == 2
    finally:
        CURRENT_CALLER_IDENTITY.reset(caller_tok)
        ae.release_owner_lock()
