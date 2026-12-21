"""Unit tests for AlphaEngine host-side exact search cache, ledger/report, and per-request caller identity."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

SCRIPTS_DALTON = Path(__file__).resolve().parents[3] / "scripts" / "dalton"
if str(SCRIPTS_DALTON) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DALTON))

import alphaengine_search_cache as ae_cache  # noqa: E402
import alphaengine_usage_report as usage_report  # noqa: E402
from harness.agent.backends.sandbox import SandboxBackend  # noqa: E402
from harness.agent.tools.bash import create_execute_bash_tool  # noqa: E402
from harness.core.sandbox import Sandbox, mcp_client_runtime as mcr  # noqa: E402
from harness.core.sandbox.jobs.runner import Ended, JobHandle, JobOutcome  # noqa: E402
from harness.core.sandbox.supervisor_runtime import daemon as sup_daemon  # noqa: E402
from harness.core.sandbox.supervisor_runtime import protocol as sup_proto  # noqa: E402
from src.dalton.sandbox_caller_identity import caller_env  # noqa: E402


def _ae_results_payload(
    count: int,
    *,
    has_more: bool = False,
    cursor: str | None = None,
    total_upstream: int | None = None,
    prefix: str = "9900",
) -> dict[str, Any]:
    items = [
        {
            "doc_id": f"{prefix}{i:04d}",
            "title": f"Report {i}",
            "publish_time": "2026-11-10",
            "source_name": "Broker",
        }
        for i in range(1, count + 1)
    ]
    return {
        "ok": True,
        "data": {
            "structuredContent": {
                "results": items,
                "returned": len(items),
                "has_more": has_more,
                "cursor": cursor,
                "total_upstream": total_upstream if total_upstream is not None else len(items),
                "filters": {},
            }
        },
    }


def _transcript_payload(count: int, *, complete: bool = True, pages_scanned: int = 2) -> dict[str, Any]:
    items = [
        {
            "doc_id": f"tr_{i}",
            "title": f"Earnings Call {i}",
            "publish_time": "2026-11-01",
            "kind": "company_call",
            "company_name": "Meta",
        }
        for i in range(1, count + 1)
    ]
    return {
        "ok": True,
        "status": "ok" if complete else "partial",
        "data": {
            "source": "alphaengine",
            "transcripts": items,
            "coverage": {
                "complete": complete,
                "pages_scanned": pages_scanned,
                "records_scanned": len(items),
                "warnings": [],
            },
        },
    }


def test_key_normalization_case_nfkc_whitespace_order_filters_fresh_timeout() -> None:
    p1 = ae_cache.prepare_alphaengine_search_request(
        {
            "route": "alphaengine",
            "operation": "search_library",
            "query": "  ＮＶＤＡ\tＱ４   CapEx  ",
            "start": "2026-10-01",
            "end": "2026-11-01",
            "limit": 10,
            "timeout": 30,
            "params": {"type_ids": [2, 1, 2], "fresh": True},
        },
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    p2 = ae_cache.prepare_alphaengine_search_request(
        {
            "route": "alphaengine",
            "operation": "search_library",
            "query": "NVDA Q4 CapEx",
            "start": "2026-10-01",
            "end": "2026-11-01",
            "limit": 10,
            "timeout": 120,
            "params": {"type_ids": [1, 2], "sort": "relevance"},
        },
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    assert p1.cache_key == p2.cache_key
    assert p1.base_key == p2.base_key
    assert p1.fresh is True
    assert p2.fresh is False
    # `fresh` is stripped from upstream arguments
    assert "fresh" not in (p1.upstream_arguments.get("params") or {})

    # v4 lowercases query in cache_key while preserving caller case in upstream_arguments and v3 legacy key
    p_lower = ae_cache.prepare_alphaengine_search_request(
        {
            "route": "alphaengine",
            "operation": "search_library",
            "query": "nvda q4 capex",
            "start": "2026-10-01",
            "end": "2026-11-01",
            "limit": 10,
            "params": {"type_ids": [1, 2], "sort": "relevance"},
        },
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    assert p_lower.cache_key == p1.cache_key
    assert p_lower.legacy_cache_key != p1.legacy_cache_key
    assert p1.upstream_arguments["query"] == "NVDA Q4 CapEx"
    assert p_lower.upstream_arguments["query"] == "nvda q4 capex"

    # Word order matters -> different key
    p_reordered = ae_cache.prepare_alphaengine_search_request(
        {
            "route": "alphaengine",
            "operation": "search_library",
            "query": "CapEx NVDA Q4",
            "start": "2026-10-01",
            "end": "2026-11-01",
            "limit": 10,
            "params": {"type_ids": [1, 2]},
        },
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    assert p_reordered.cache_key != p1.cache_key

    # Filter params differ -> different key; v4 sorts & dedups keyword/name filter arrays too
    p_filter_diff = ae_cache.prepare_alphaengine_search_request(
        {
            "route": "alphaengine",
            "operation": "search_library",
            "query": "NVDA Q4 CapEx",
            "start": "2026-10-01",
            "end": "2026-11-01",
            "limit": 10,
            "params": {"type_ids": [1, 3]},
        },
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    assert p_filter_diff.cache_key != p1.cache_key

    p_order_a = ae_cache.prepare_alphaengine_search_request(
        {
            "route": "alphaengine",
            "query": "nvda",
            "params": {"company_names": ["Alpha", "Beta"]},
        },
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    p_order_b = ae_cache.prepare_alphaengine_search_request(
        {
            "route": "alphaengine",
            "query": "nvda",
            "params": {"company_names": ["Beta", "Alpha"]},
        },
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    assert p_order_a.cache_key == p_order_b.cache_key
    assert p_order_a.legacy_cache_key != p_order_b.legacy_cache_key


def test_ttl_tiers_empty_and_beijing_midnight_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 2026-11-15T15:59:00+00:00 -> 2026-11-15 23:59 BJT (today = 2026-11-15)
    # 2026-11-15T16:01:00+00:00 -> 2026-11-16 00:01 BJT (today = 2026-11-16)
    today_box = ["2026-11-15"]
    now_box = [1000.0]

    assert ae_cache.compute_ttl_seconds("", result_count=5, today_str="2026-11-16") == 2 * 3600
    assert ae_cache.compute_ttl_seconds("", result_count=0, today_str="2026-11-16") == 30 * 60
    assert ae_cache.compute_ttl_seconds("2026-11-16", result_count=5, today_str="2026-11-16") == 2 * 3600
    assert ae_cache.compute_ttl_seconds("2026-11-16", result_count=0, today_str="2026-11-16") == 30 * 60
    assert ae_cache.compute_ttl_seconds("2026-11-15", result_count=0, today_str="2026-11-16") == 12 * 3600
    assert ae_cache.compute_ttl_seconds("2026-11-09", result_count=1, today_str="2026-11-16") == 12 * 3600
    assert ae_cache.compute_ttl_seconds("2026-11-08", result_count=1, today_str="2026-11-16") == 7 * 86400

    # Beijing midnight flip changes 2026-11-15 from today (2h/30m) to recent-7d (12h)
    assert ae_cache.compute_ttl_seconds("2026-11-15", result_count=3, today_str="2026-11-15") == 2 * 3600
    assert ae_cache.compute_ttl_seconds("2026-11-15", result_count=3, today_str="2026-11-16") == 12 * 3600

    # Hit does NOT extend expires_at
    db_path = tmp_path / "ttl.sqlite3"
    cache = ae_cache.AlphaEngineSearchCache(
        db_path,
        today_fn=lambda: today_box[0],
        now_fn=lambda: now_box[0],
    )
    fetched_at, expires_at = cache.put_sync(
        cache_key="k1",
        base_key="b1",
        op=ae_cache.OP_SEARCH_LIBRARY,
        user_scope="team",
        req_limit=10,
        result_count=0,
        has_more=False,
        payload=_ae_results_payload(0),
        date_to="2026-11-15",
    )
    assert expires_at - fetched_at == 30 * 60

    now_box[0] = 1000.0 + 1000.0
    hit, degraded = cache.get_sync("k1", "b1", 10, op=ae_cache.OP_SEARCH_LIBRARY)
    assert not degraded and hit is not None
    assert hit.expires_at == expires_at  # hit did NOT extend expires_at!

    now_box[0] = expires_at + 1.0
    expired_hit, _ = cache.get_sync("k1", "b1", 10, op=ae_cache.OP_SEARCH_LIBRARY)
    assert expired_hit is None


def test_supervisor_strips_caller_env_and_forwards_per_request_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. _start_supervisor strips DALTON_CALLER_* from the daemon's environment
    spawned_envs: list[dict[str, str]] = []

    orig_popen_cls = subprocess.Popen

    def _fake_popen(*args: Any, **kwargs: Any) -> Any:
        spawned_envs.append(dict(kwargs["env"]))
        proc = create_autospec(orig_popen_cls, instance=True)
        proc.pid = 12345
        return proc

    monkeypatch.setattr(mcr.subprocess, "Popen", create_autospec(orig_popen_cls, side_effect=_fake_popen))
    monkeypatch.setattr(mcr, "_WORK_DIR", str(tmp_path))
    monkeypatch.setattr(mcr, "_INTERNAL_ROOT", str(tmp_path / "_internal"))
    sup_dir = tmp_path / mcr._LAYOUT["INTERNAL_SRC_DIR"] / mcr._SUPERVISOR_PACKAGE
    sup_dir.mkdir(parents=True)
    (sup_dir / "daemon.py").write_text("# stub\n")
    alive_checks = iter([False, True])
    monkeypatch.setattr(mcr, "_socket_alive", create_autospec(mcr._socket_alive, side_effect=lambda _p: next(alive_checks, True)))
    monkeypatch.setenv("DALTON_CALLER_USER", "leaked_user")
    monkeypatch.setenv("DALTON_CALLER_WORKSPACE", "leaked_ws")
    monkeypatch.setenv("DALTON_CALLER_THREAD", "leaked_thread")

    assert mcr._start_supervisor(str(tmp_path / "s.sock")) is True
    assert len(spawned_envs) == 1
    for k in ("DALTON_CALLER_USER", "DALTON_CALLER_WORKSPACE", "DALTON_CALLER_THREAD"):
        assert k not in spawned_envs[0]

    # 2. Same running Supervisor serves two callers -> HTTP requests carry each caller's own X-Dalton-* headers
    #    even if supervisor process env happens to have stale DALTON_CALLER_*!
    captured_http_headers: list[dict[str, str]] = []

    def _make_fake_resp(body_bytes: bytes) -> Any:
        resp_mock = create_autospec(orig_resp_cls, instance=True)
        resp_mock.status_code = 200
        resp_mock.headers = {"content-type": "application/json"}
        resp_mock.iter_bytes.side_effect = lambda: iter([body_bytes])
        resp_mock.raise_for_status.return_value = None
        return contextlib.nullcontext(resp_mock)

    def _fake_stream(
        method: str,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        import json as _json

        if (json or {}).get("method") == "tools/call":
            captured_http_headers.append(dict(headers or {}))
            body = {
                "jsonrpc": "2.0",
                "id": json["id"],
                "result": {"content": [{"type": "text", "text": '{"ok": true}'}], "isError": False},
            }
        else:
            body = {
                "jsonrpc": "2.0",
                "id": (json or {}).get("id", 1),
                "result": {"supportedVersions": [mcr._MODERN_VERSIONS[0]]},
            }
        return _make_fake_resp(_json.dumps(body).encode("utf-8"))

    orig_client_cls = httpx.Client
    orig_resp_cls = httpx.Response
    client_factory = create_autospec(orig_client_cls)

    def _new_client(*args: Any, **kwargs: Any) -> Any:
        c = create_autospec(orig_client_cls, instance=True)
        c.__enter__.return_value = c
        c.__exit__.return_value = False
        c.stream.side_effect = _fake_stream
        return c

    client_factory.side_effect = _new_client
    monkeypatch.setattr(
        mcr,
        "_SERVER_CONFIGS",
        {"researchdata": mcr._normalize("researchdata", {"transport": "http", "untrusted": False, "url": "http://127.0.0.1:8960/mcp"})},
    )
    monkeypatch.setattr(mcr, "_PROTO", {})
    monkeypatch.setattr(mcr.httpx, "Client", client_factory)

    # Build Supervisor backed by ClientBackend(mcr) and drive two requests
    # from different callers over AF_UNIX socketpairs (works inside Seatbelt sandbox).
    cfg_dir = tmp_path / ".agents" / "tools"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = str(cfg_dir / "mcp_client_config.json")
    Path(cfg_path).write_text(
        json.dumps({"workspace_id": "ws-shared", "servers": {"researchdata": {}}}),
        encoding="utf-8",
    )

    supervisor = sup_daemon.Supervisor(
        str(tmp_path / "unused.sock"),
        sup_daemon.ClientBackend(mcr),
        root=str(tmp_path),
        idle_window_s=1e12,
        heartbeat_s=3600.0,
        log=lambda _m: None,
    )
    try:
        # Leave stale DALTON_CALLER_* in supervisor process env to prove raw_tool_reply ignores it!
        monkeypatch.setenv("DALTON_CALLER_USER", "stale-daemon-env")
        for req_id, who in (
            (1, {"user": "alice", "workspace": "ws1", "thread": "th1"}),
            (2, {"user": "bob", "workspace": "ws2", "thread": "th2"}),
        ):
            srv_sock, cli_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            srv_sock.settimeout(5.0)
            cli_sock.settimeout(5.0)
            srv_thread = threading.Thread(
                target=supervisor._serve_conn, args=(srv_sock,), daemon=True
            )
            srv_thread.start()
            try:
                req = sup_proto.call_request(
                    req_id,
                    server="researchdata",
                    tool="research",
                    args={"route": "alphaengine"},
                    workspace_id="ws-shared",
                    config_path=cfg_path,
                    caller=who,
                )
                cli_sock.sendall(sup_proto.encode(req))
                buf = b""
                while True:
                    chunk = cli_sock.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                    if b'"type": "reply"' in buf or b'"type":"reply"' in buf:
                        break
            finally:
                cli_sock.close()
                srv_thread.join(timeout=5.0)

        assert len(captured_http_headers) == 2
        assert captured_http_headers[0]["X-Dalton-User"] == "alice"
        assert captured_http_headers[0]["X-Dalton-Workspace"] == "ws1"
        assert captured_http_headers[0]["X-Dalton-Thread"] == "th1"
        assert captured_http_headers[0]["X-Dalton-Caller-Scope"] == "per-request"
        assert captured_http_headers[1]["X-Dalton-User"] == "bob"
        assert captured_http_headers[1]["X-Dalton-Workspace"] == "ws2"
        assert captured_http_headers[1]["X-Dalton-Thread"] == "th2"
        assert captured_http_headers[1]["X-Dalton-Caller-Scope"] == "per-request"
    finally:
        supervisor.close()


@pytest.mark.asyncio
async def test_bash_tool_binds_caller_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
    captured_caller_env: dict[str, str] = {}

    async def _fake_start_bash(
        command: str,
        *,
        working_dir: str | None = None,
        wait_s: float = 0.0,
        context: Any = None,
        until: Any = None,
    ) -> JobOutcome:
        captured_caller_env.update(caller_env())
        return Ended(JobHandle("cmd-1", 0), 0, "ok", [])

    backend = create_autospec(SandboxBackend, instance=True)
    backend.provider = "daytona"
    backend.channel = "default"
    backend.working_dir = str(tmp_path)
    sandbox = create_autospec(Sandbox, instance=True)
    sandbox.call_filer = None
    backend.sandbox = sandbox
    backend.config_folder.return_value = None
    backend.settled_livefs.return_value = None
    backend.start_bash_job.side_effect = _fake_start_bash

    tool = create_execute_bash_tool(
        backend,
        thread_id="thread-fallback",
        hand_off=None,
    )
    await tool.ainvoke(
        {"name": tool.name, "args": {"command": "echo hi"}, "id": "call-bash-1", "type": "tool_call"},
        config={"configurable": {"user_id": "u-bash", "workspace_id": "ws-bash", "thread_id": "th-bash"}},
    )
    assert captured_caller_env == {
        "DALTON_CALLER_USER": "u-bash",
        "DALTON_CALLER_WORKSPACE": "ws-bash",
        "DALTON_CALLER_THREAD": "th-bash",
    }


def test_r2_11_old_supervisor_replaced_or_fallback_without_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcr, "_supervisor_unavailable", False)
    monkeypatch.setattr(mcr, "_WORK_DIR", str(tmp_path))
    monkeypatch.setattr(mcr, "_INTERNAL_ROOT", str(tmp_path / "_internal"))
    monkeypatch.setattr(mcr, "_workspace_view", create_autospec(mcr._workspace_view, return_value={}))
    monkeypatch.delenv("MCP_SUPERVISOR", raising=False)
    monkeypatch.setenv("DALTON_CALLER_USER", "alice")

    # Part A: Live daemon supports caller_identity -> forwards caller without invoking --retire
    seen_call_requests: list[dict[str, Any]] = []

    def _exchange_supported(path: str, req: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        if req.get("op") == "health":
            return "result", {"type": "result", "data": {"ok": True, "caller_identity": True}}
        seen_call_requests.append(dict(req))
        return "reply", {"type": "reply", "reply": {"result": {"ok": True}}}

    sub_run = create_autospec(subprocess.run)
    orig_exchange = mcr._supervisor_exchange
    exchange_mock = create_autospec(orig_exchange, side_effect=_exchange_supported)
    monkeypatch.setattr(mcr, "_socket_alive", create_autospec(mcr._socket_alive, return_value=True))
    monkeypatch.setattr(mcr, "_supervisor_exchange", exchange_mock)
    monkeypatch.setattr(mcr.subprocess, "run", sub_run)

    reply = mcr._supervisor_reply("researchdata", "research", {"route": "alphaengine"})
    assert reply == {"result": {"ok": True}}
    assert sub_run.call_count == 0
    assert seen_call_requests[0]["caller"]["user"] == "alice"

    # Part B: Legacy daemon without caller_identity -> strips caller and calls without failing
    seen_call_requests.clear()

    def _exchange_old_forever(path: str, req: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        if req.get("op") == "health":
            return "result", {"type": "result", "data": {"ok": True}}
        seen_call_requests.append(dict(req))
        return "reply", {"type": "reply", "reply": {"result": {"ok": "old-still-works"}}}

    exchange_mock.side_effect = _exchange_old_forever

    reply_old = mcr._supervisor_reply("researchdata", "research", {"route": "alphaengine"})
    assert reply_old == {"result": {"ok": "old-still-works"}}
    assert len(seen_call_requests) == 1
    assert "caller" not in seen_call_requests[0]

    # Supervisor.health() itself advertises caller_identity: True
    backend = sup_daemon.ClientBackend(mcr)
    sup = sup_daemon.Supervisor(str(tmp_path / "s.sock"), backend, log=lambda _m: None)
    try:
        assert sup.health()["caller_identity"] is True
    finally:
        sup.close()


def test_r3_5_old_supervisor_no_auto_replace_strips_caller_on_every_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcr, "_supervisor_unavailable", False)
    monkeypatch.setattr(mcr, "_WORK_DIR", str(tmp_path))
    monkeypatch.setattr(mcr, "_INTERNAL_ROOT", str(tmp_path / "_internal"))
    monkeypatch.setattr(mcr, "_workspace_view", create_autospec(mcr._workspace_view, return_value={}))
    monkeypatch.delenv("MCP_SUPERVISOR", raising=False)
    monkeypatch.setenv("DALTON_CALLER_USER", "alice")

    sup_dir = tmp_path / mcr._LAYOUT["INTERNAL_SRC_DIR"] / mcr._SUPERVISOR_PACKAGE
    sup_dir.mkdir(parents=True, exist_ok=True)
    (sup_dir / "daemon.py").write_text("# daemon\n", encoding="utf-8")

    # Never invoke subprocess.run(--retire) for auto-replacement
    sub_run = create_autospec(subprocess.run)
    monkeypatch.setattr(mcr.subprocess, "run", sub_run)
    monkeypatch.setattr(mcr, "_socket_alive", create_autospec(mcr._socket_alive, return_value=True))

    upgraded = {"ok": False}
    seen_calls: list[dict[str, Any]] = []

    def _exchange(path: str, req: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        if req.get("op") == "health":
            return "result", {
                "type": "result",
                "data": {"ok": True, **({"caller_identity": True} if upgraded["ok"] else {})},
            }
        seen_calls.append(dict(req))
        return "reply", {"type": "reply", "reply": {"result": {"ok": True}}}

    monkeypatch.setattr(
        mcr, "_supervisor_exchange", create_autospec(mcr._supervisor_exchange, side_effect=_exchange)
    )

    # First two calls against legacy daemon: BOTH must strip caller, neither spawns replacement
    r1 = mcr._supervisor_reply("researchdata", "research", {"route": "alphaengine"})
    r2 = mcr._supervisor_reply("researchdata", "research", {"route": "alphaengine"})
    assert r1 == {"result": {"ok": True}}
    assert r2 == {"result": {"ok": True}}
    assert sub_run.call_count == 0
    assert "caller" not in seen_calls[0]
    assert "caller" not in seen_calls[1]

    # Once daemon restarts with caller_identity capability, subsequent call forwards caller immediately
    upgraded["ok"] = True
    r3 = mcr._supervisor_reply("researchdata", "research", {"route": "alphaengine"})
    assert r3 == {"result": {"ok": True}}
    assert seen_calls[2]["caller"]["user"] == "alice"


@pytest.mark.asyncio
async def test_r4_2_legacy_supervisor_http_bypasses_daemon_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Part A: legacy supervisor daemon (no `caller_identity` capability) on HTTP server
    # is bypassed via in-process `_call_mcp_tool_http`, never leaking stale daemon env.
    monkeypatch.setattr(mcr, "_supervisor_unavailable", False)
    monkeypatch.setattr(mcr, "_WORK_DIR", str(tmp_path))
    monkeypatch.setattr(mcr, "_INTERNAL_ROOT", str(tmp_path / "_internal"))
    monkeypatch.setattr(mcr, "_WORKSPACE_VIEW_CACHE", {"view": {"workspace_id": "ws1", "servers": {"researchdata": {}}}})
    monkeypatch.setattr(
        mcr,
        "_SERVER_CONFIGS",
        {"researchdata": mcr._normalize("researchdata", {"transport": "http", "untrusted": False, "url": "http://127.0.0.1:8960/mcp"})},
    )
    monkeypatch.delenv("MCP_SUPERVISOR", raising=False)
    monkeypatch.setenv("DALTON_CALLER_USER", "stale-daemon-alice")
    monkeypatch.setattr(mcr, "_socket_alive", create_autospec(mcr._socket_alive, return_value=True))

    legacy_calls: list[dict[str, Any]] = []

    def _legacy_exchange(path: str, req: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        if req.get("op") == "health":
            return "result", {"type": "result", "data": {"ok": True}}
        legacy_calls.append(dict(req))
        return "reply", {"type": "reply", "reply": {"result": {"ok": True}}}

    monkeypatch.setattr(
        mcr, "_supervisor_exchange", create_autospec(mcr._supervisor_exchange, side_effect=_legacy_exchange)
    )
    inproc_callers: list[dict[str, str] | None] = []

    def _fake_http_exchange(
        server_name: str, tool_name: str, arguments: dict[str, Any], *, caller: dict[str, str] | None = None
    ) -> dict[str, Any]:
        inproc_callers.append(dict(caller or {}))
        return {"result": {"content": [{"type": "text", "text": json.dumps({"ok": True})}]}}

    monkeypatch.setattr(
        mcr, "_http_exchange", create_autospec(mcr._http_exchange, side_effect=_fake_http_exchange)
    )

    # Caller with no DALTON_CALLER_* env -> supervisor NOT used for HTTP, in-process caller is empty
    monkeypatch.delenv("DALTON_CALLER_USER", raising=False)
    res_anon = mcr._call_mcp_tool_dispatch("researchdata", "research", {"route": "alphaengine"})
    assert res_anon == {"ok": True}
    assert legacy_calls == []
    assert inproc_callers == [{}]


def test_r4_3_query_normalization_preserves_case_in_upstream_and_v3_lowercases_v4() -> None:
    p_full = ae_cache.prepare_alphaengine_search_request(
        {"route": "alphaengine", "operation": "search_library", "query": "  ＮＶＤＡ\tＡＩ  "},
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    p_ascii = ae_cache.prepare_alphaengine_search_request(
        {"route": "alphaengine", "operation": "search_library", "query": "NVDA AI"},
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    p_lower = ae_cache.prepare_alphaengine_search_request(
        {"route": "alphaengine", "operation": "search_library", "query": "nvda ai"},
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    assert p_full.upstream_arguments["query"] == "NVDA AI"
    assert p_full.cache_key == p_ascii.cache_key
    assert p_lower.cache_key == p_ascii.cache_key
    assert p_lower.legacy_cache_key != p_ascii.legacy_cache_key
    assert p_lower.upstream_arguments["query"] == "nvda ai"


def test_r4_5_slice_updates_both_structured_content_and_content_text_json() -> None:
    items = [
        {"doc_id": f"doc_{i}", "title": f"Item {i}", "publish_time": "2026-11-15"}
        for i in range(10)
    ]
    inner_body = {
        "ok": True,
        "results": items,
        "returned": 10,
        "has_more": False,
        "cursor": "cur-10",
    }
    dual_payload = {
        "ok": True,
        "data": {
            "structuredContent": json.loads(json.dumps(inner_body)),
            "content": [{"type": "text", "text": json.dumps(inner_body, ensure_ascii=False)}],
        },
    }
    sliced = ae_cache.slice_cached_payload(dual_payload, op=ae_cache.OP_SEARCH_LIBRARY, target_limit=3)
    sc = sliced["data"]["structuredContent"]
    tb = json.loads(sliced["data"]["content"][0]["text"])
    for rep in (sc, tb):
        assert len(rep["results"]) == 3
        assert rep["returned"] == 3
        assert rep["has_more"] is True
        assert rep["cursor"] is None


def test_r4_7_capability_probe_cached_per_instance_and_reprobes_on_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcr, "_supervisor_unavailable", False)
    monkeypatch.setattr(mcr, "_supervisor_caller_cap_cache", {})
    monkeypatch.setattr(mcr, "_WORK_DIR", str(tmp_path))
    monkeypatch.setattr(mcr, "_INTERNAL_ROOT", str(tmp_path / "_internal"))
    monkeypatch.setattr(mcr, "_workspace_view", create_autospec(mcr._workspace_view, return_value={}))
    monkeypatch.setattr(mcr, "_SERVER_CONFIGS", {})
    monkeypatch.delenv("MCP_SUPERVISOR", raising=False)
    monkeypatch.setenv("DALTON_CALLER_USER", "alice")

    sock_path = Path(mcr._supervisor_socket_path())
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    sock_path.write_text("sock-v1", encoding="utf-8")

    monkeypatch.setattr(mcr, "_socket_alive", create_autospec(mcr._socket_alive, return_value=True))
    monkeypatch.setattr(mcr.time, "sleep", create_autospec(mcr.time.sleep, return_value=None))

    health_probes = 0
    call_ids: list[int] = []
    transient_health_fail = {"fail": False}
    retry_first_call = {"pending": True}

    def _exchange(path: str, req: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        nonlocal health_probes
        if req.get("op") == "health":
            health_probes += 1
            if transient_health_fail["fail"]:
                raise mcr._SupervisorBroke(OSError("transient"), acked=False)
            return "result", {"type": "result", "data": {"ok": True, "pid": 1001, "caller_identity": True}}
        call_ids.append(int(req["id"]))
        if retry_first_call["pending"]:
            retry_first_call["pending"] = False
            return "error", {"type": "error", "code": "queue_timeout", "message": "busy"}
        return "reply", {"type": "reply", "reply": {"ok": True, "caller": req.get("caller")}}

    monkeypatch.setattr(
        mcr, "_supervisor_exchange", create_autospec(mcr._supervisor_exchange, side_effect=_exchange)
    )

    # 1. Call 1 (with 1 pre-ack retry) + Call 2 against same daemon instance -> only 1 health probe total,
    #    and call IDs remain strictly consecutive (+1) without being consumed by health probes.
    r1 = mcr._supervisor_reply("alpha", "one", {})
    r2 = mcr._supervisor_reply("alpha", "two", {})
    assert r1 == {"ok": True, "caller": {"user": "alice"}}
    assert r2 == {"ok": True, "caller": {"user": "alice"}}
    assert health_probes == 1
    assert call_ids[1] == call_ids[0] + 1
    assert call_ids[2] == call_ids[1] + 1

    # 2. Daemon restarts/replaces socket (new inode + mtime via atomic replace): re-probes ONCE,
    #    and if that probe fails transiently, does NOT cache the failure (next call re-probes).
    tmp_sock = sock_path.with_suffix(".new")
    tmp_sock.write_text("sock-v2", encoding="utf-8")
    os.replace(tmp_sock, sock_path)
    transient_health_fail["fail"] = True
    r3 = mcr._supervisor_reply("alpha", "three", {})
    assert r3 == {"ok": True, "caller": None}
    assert health_probes == 2

    transient_health_fail["fail"] = False
    r4 = mcr._supervisor_reply("alpha", "four", {})
    assert r4 == {"ok": True, "caller": {"user": "alice"}}
    assert health_probes == 3
    r5 = mcr._supervisor_reply("alpha", "five", {})
    assert r5 == {"ok": True, "caller": {"user": "alice"}}
    assert health_probes == 3


def test_r4c_own_reservations_any_nonempty_value_is_personal() -> None:
    """Upstream reads own_reservations_only with Boolean(), so even "false" is personal."""
    from scripts.dalton.alphaengine_search_cache import _is_personal_scope_request

    for val in (True, "true", "false", "0", 1, "yes"):
        assert _is_personal_scope_request({"own_reservations_only": val}), val
    for val in (None, False, "", 0):
        assert not _is_personal_scope_request({"own_reservations_only": val}), val


def test_r4c_array_cursor_is_forwarded_unchanged() -> None:
    """An array cursor must reach upstream as an array, not its Python repr."""
    from scripts.dalton.alphaengine_search_cache import OP_SEARCH_LIBRARY, prepare_alphaengine_search_request

    cursor = ["2026-11-01", "doc-1"]
    plan = prepare_alphaengine_search_request(
        {"query": "NVDA", "params": {"cursor": cursor, "limit": 10}},
        op=OP_SEARCH_LIBRARY,
    )
    assert plan.cacheable is False
    assert plan.upstream_arguments["params"]["cursor"] == cursor


def test_p2_usage_report_failures_by_day_caller_ranking_hit_rate_and_breaker_trips(
    capsys: pytest.CaptureFixture[str],
) -> None:
    entries = [
        # 2026-11-17 (BJT): ws-heavy has 2 fails (1 quota + breaker trip, 1 upstream), 1 miss ok
        {
            "ts": "2026-11-17T06:00:00+00:00",
            "op": "search",
            "operation": "search_library",
            "ok": False,
            "error_category": "权限或额度",
            "cache": "miss",
            "upstream": True,
            "workspace": "ws-heavy",
            "user": "u1",
            "breaker_tripped": True,
        },
        {
            "ts": "2026-11-17T06:01:00+00:00",
            "op": "search",
            "operation": "search_library",
            "ok": False,
            "error_category": "上游不可用",
            "cache": "miss",
            "upstream": True,
            "workspace": "ws-heavy",
            "user": "u1",
        },
        {
            "ts": "2026-11-17T06:02:00+00:00",
            "op": "search",
            "operation": "search_library",
            "ok": True,
            "error_category": "",
            "cache": "hit",
            "upstream": False,
            "workspace": "ws-heavy",
            "user": "u1",
        },
        # ws-light has 1 coalesced ok + 1 bypass (excluded from cacheable hit rate) + 1 personal_scope
        {
            "ts": "2026-11-17T07:00:00+00:00",
            "op": "search",
            "operation": "search_library",
            "ok": True,
            "error_category": "",
            "cache": "coalesced",
            "upstream": False,
            "workspace": "",
            "user": "u2",
        },
        {
            "ts": "2026-11-17T07:05:00+00:00",
            "op": "search",
            "operation": "search_library",
            "ok": True,
            "error_category": "",
            "cache": "bypass",
            "upstream": True,
            "workspace": "",
            "user": "u2",
        },
        {
            "ts": "2026-11-17T07:06:00+00:00",
            "op": "search",
            "operation": "search_library",
            "ok": True,
            "error_category": "",
            "cache": "stale",
            "upstream": False,
            "workspace": "",
            "user": "u2",
            "personal_scope": True,
        },
    ]
    summary = usage_report.summarize(entries)
    assert summary["breaker_trips"] == 1
    assert summary["failures_by_day"]["2026-11-17"] == {"权限或额度": 1, "上游不可用": 1}
    # Cacheable searches: ws-heavy (miss, miss, hit) + u2 (coalesced) = 4; hits = hit + coalesced = 2 -> 0.5
    assert summary["cacheable_search_stats"]["total"] == 4
    assert summary["cacheable_search_stats"]["hits"] == 2
    assert summary["cacheable_search_hit_rate"] == pytest.approx(0.5)

    ranking = summary["caller_search_ranking"]
    assert ranking[0]["caller"] == "ws-heavy"
    assert ranking[0]["searches"] == 3
    assert ranking[0]["failures"] == 2
    assert ranking[0]["fail_rate"] == pytest.approx(round(2 / 3, 4))
    assert ranking[1]["caller"] == "u2"
    assert ranking[1]["searches"] == 3
    assert ranking[1]["failures"] == 0

    usage_report._print_report(summary)
    out = capsys.readouterr().out
    assert "可缓存检索命中率 50.0%" in out
    assert "熔断触发 1 次" in out
    assert "失败分布：上游不可用=1，权限或额度=1" in out
    assert "ws-heavy [workspace]: 检索=3 失败=2 失败率=66.7%" in out


def test_p2_r3_space_rule_no_keywords_and_description_length() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    ds_json = json.loads(
        (repo_root / "scripts/dalton/research_runtime/config/data_sources.json").read_text(
            encoding="utf-8"
        )
    )
    ae_entry = next(r for r in ds_json["routes"] if r["id"] == "alphaengine")
    ae_rules_text = "\n".join(ae_entry["rules"])
    assert "AlphaEngine 按实际向上游请求的页数计检索额度，命中短时缓存不计" in ae_rules_text
    assert "每页至少请求 20 条" in ae_rules_text
    assert "先用 `limit` 20 以内" in ae_rules_text
    assert "用空格隔开写在同一个查询里" in ae_rules_text
    assert "keywords" not in ae_rules_text


def test_p2_r3_usage_report_pages_scanned_and_definitions(
    capsys: pytest.CaptureFixture[str],
) -> None:
    entries = [
        # Transcript multi-page scan: counts as 5 search quota units
        {
            "ts": "2026-11-18T02:00:00+00:00",
            "op": "search",
            "operation": "transcript",
            "ok": True,
            "cache": "miss",
            "upstream": True,
            "pages_scanned": 5,
            "workspace": "ws1",
        },
        # Regular upstream search without pages_scanned: counts as 1
        {
            "ts": "2026-11-18T02:01:00+00:00",
            "op": "search",
            "operation": "search_library",
            "ok": True,
            "cache": "miss",
            "upstream": True,
            "workspace": "ws1",
        },
        # Cached hit: 0 quota units consumed, 1 saved
        {
            "ts": "2026-11-18T02:02:00+00:00",
            "op": "search",
            "operation": "search_library",
            "ok": True,
            "cache": "hit",
            "upstream": False,
            "pages_scanned": 5,
            "workspace": "ws1",
        },
    ]
    summary = usage_report.summarize(entries)
    assert summary["search_calls"] == 3
    assert summary["search_upstream_calls"] == 6
    assert summary["search_cache_saved"] == 1
    assert summary["by_day"]["2026-11-18"]["search.upstream"] == 6

    usage_report._print_report(summary)
    out = capsys.readouterr().out
    assert "检索次数=3" in out
    assert "检索消耗额度=6" in out
    assert "pages_scanned" in out


def test_p2_r3_strict_company_recognition() -> None:
    # Lowercase pure-ASCII ticker must NOT match; ambiguous bare words must NOT match
    assert ae_cache.extract_companies_from_search("AI APP 商业化") == []
    assert ae_cache.extract_companies_from_search("nvda Blackwell capex") == []
    assert ae_cache.extract_companies_from_search("meta-analysis on ad spend") == []
    assert ae_cache.extract_companies_from_search("META NOW UBER SNOW PATH") == []
    assert ae_cache.extract_companies_from_search("ON ALL CAN CARS FAST REAL LOVE") == []
    assert ae_cache.extract_companies_from_search("OPEN PLAY TEAM BOX LIFE ARM FUN") == []

    # Uppercase non-ambiguous tickers and explicit ticker forms MUST match
    assert ae_cache.extract_companies_from_search("NVDA Blackwell capex") == ["NVDA"]
    assert ae_cache.extract_companies_from_search("$APP 财报") == ["APP"]
    assert ae_cache.extract_companies_from_search("APP US 营收") == ["APP"]
    assert ae_cache.extract_companies_from_search("APP.O 指引") == ["APP"]
    assert ae_cache.extract_companies_from_search("AppLovin APP 业绩") == ["APP"]
    assert ae_cache.extract_companies_from_search("Meta Platforms META") == ["META"]
    assert ae_cache.extract_companies_from_search("$META 业绩") == ["META"]
    assert ae_cache.extract_companies_from_search("Uber Technologies 业绩") == ["UBER"]
    assert ae_cache.extract_companies_from_search("$NOW Q3") == ["NOW"]
    assert ae_cache.extract_companies_from_search("APP", ticker="APP") == ["APP"]


def test_p2_r3_date_precision_day_vs_utc_iso() -> None:
    # Pure dates -> day precision
    assert ae_cache.normalize_date_param("2026-11-01") == "2026-11-01"
    assert ae_cache.normalize_date_param("2026/11/1") == "2026-11-01"
    assert ae_cache.normalize_date_param("20261101") == "2026-11-01"

    # Datetimes with time/tz -> canonical UTC ISO
    assert ae_cache.normalize_date_param("2026-11-01T00:00:00Z") == "2026-11-01T00:00:00Z"
    assert ae_cache.normalize_date_param("2026-11-01T08:00:00+08:00") == "2026-11-01T00:00:00Z"
    assert ae_cache.normalize_date_param("2026-11-01 23:59:59") == "2026-11-01T23:59:59Z"

    p_utc = ae_cache.prepare_alphaengine_search_request(
        {"query": "TSMC", "start": "2026-11-01T00:00:00Z", "end": "2026-11-10T00:00:00Z"},
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    p_bjt_equiv = ae_cache.prepare_alphaengine_search_request(
        {"query": "TSMC", "start": "2026-11-01T08:00:00+08:00", "end": "2026-11-10T08:00:00+08:00"},
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    p_different_time = ae_cache.prepare_alphaengine_search_request(
        {"query": "TSMC", "start": "2026-11-01T23:59:59Z", "end": "2026-11-10T00:00:00Z"},
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    p_day_only = ae_cache.prepare_alphaengine_search_request(
        {"query": "TSMC", "start": "2026-11-01", "end": "2026-11-10"},
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    assert p_utc.cache_key == p_bjt_equiv.cache_key
    assert p_utc.cache_key != p_different_time.cache_key
    assert p_utc.cache_key != p_day_only.cache_key


def test_p2_r4_gateway_page_error_json_is_flattened_for_breaker() -> None:
    import importlib.util

    gw_path = (
        Path(__file__).resolve().parents[3]
        / "scripts"
        / "dalton"
        / "research_runtime"
        / "scripts"
        / "data_gateway.py"
    )
    spec = importlib.util.spec_from_file_location("test_dg_r4_flatten", gw_path)
    assert spec is not None and spec.loader is not None
    dg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dg)

    flat_429 = dg._page_error_text(json.dumps({"ok": False, "status_code": 429, "error": "upstream busy"}))
    assert "429" in flat_429 or "upstream busy" in flat_429
    flat_quota = dg._page_error_text(json.dumps({"ok": False, "error": "E_UPSTREAM_API: 无查看权限或额度已达上限"}))
    assert "无查看权限或额度已达上限" in flat_quota
    assert dg._page_error_text("plain text error") == "plain text error"


def test_p2_r5_gateway_long_escaped_json_error_parsed_before_truncation() -> None:
    import importlib.util

    gw_path = (
        Path(__file__).resolve().parents[3]
        / "scripts"
        / "dalton"
        / "research_runtime"
        / "scripts"
        / "data_gateway.py"
    )
    spec = importlib.util.spec_from_file_location("test_dg_r5_long", gw_path)
    assert spec is not None and spec.loader is not None
    dg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dg)

    raw = json.dumps(
        {"ok": False, "error": "E_UPSTREAM_API: 无查看权限或额度已达上限", "detail": "x" * 400}
    )
    assert len(raw) > 300
    flat = dg._page_error_text(raw)
    assert "无查看权限或额度已达上限" in flat


def test_a_page_with_a_cursor_older_than_the_mcp_keeps_it_is_a_miss(tmp_path: Path) -> None:
    """Regression (2026-11-20): a cached first page handed back a cursor the MCP had
    already dropped (15-minute TTL), so page 2 failed with E_CURSOR_EXPIRED."""
    now_box = [1000.0]
    cache = ae_cache.AlphaEngineSearchCache(
        tmp_path / "cursor.sqlite3", today_fn=lambda: "2026-11-20", now_fn=lambda: now_box[0]
    )
    common = dict(op=ae_cache.OP_SEARCH_LIBRARY, user_scope="team", req_limit=50, date_to="2026-11-20")
    cache.put_sync(cache_key="more", base_key="b-more", result_count=50, has_more=True,
                   payload=_ae_results_payload(50, has_more=True, cursor="ae1:abc"), **common)
    cache.put_sync(cache_key="last", base_key="b-last", result_count=5, has_more=False,
                   payload=_ae_results_payload(5), **common)

    now_box[0] += ae_cache.CURSOR_SAFE_AGE_S - 1
    assert cache.get_sync("more", "b-more", 50, op=ae_cache.OP_SEARCH_LIBRARY)[0] is not None

    now_box[0] += 2
    miss, degraded = cache.get_sync("more", "b-more", 50, op=ae_cache.OP_SEARCH_LIBRARY)
    assert miss is None and not degraded
    # A complete page (no more results, no cursor) still serves from cache.
    assert cache.get_sync("last", "b-last", 50, op=ae_cache.OP_SEARCH_LIBRARY)[0] is not None


def test_a_stale_copy_never_carries_a_cursor_and_says_why() -> None:
    payload = _ae_results_payload(3, has_more=True, cursor="ae1:abc")
    assert ae_cache.payload_has_live_cursor(payload, op=ae_cache.OP_SEARCH_LIBRARY)
    stripped = ae_cache.strip_cursor(payload, op=ae_cache.OP_SEARCH_LIBRARY)
    assert not ae_cache.payload_has_live_cursor(stripped, op=ae_cache.OP_SEARCH_LIBRARY)
    assert ae_cache.STALE_CURSOR_NOTE in json.dumps(stripped, ensure_ascii=False)
    assert ae_cache.payload_has_live_cursor(payload, op=ae_cache.OP_SEARCH_LIBRARY)  # original untouched


def test_a_transcript_continuation_cursor_counts_and_is_stripped(tmp_path: Path) -> None:
    now_box = [1000.0]
    cache = ae_cache.AlphaEngineSearchCache(
        tmp_path / "t.sqlite3", today_fn=lambda: "2026-11-20", now_fn=lambda: now_box[0]
    )
    payload = {"ok": True, "data": {"structuredContent": {"results": [{"doc_id": "1"}], "returned": 1,
               "coverage": {"complete": False, "continuation_params": {"cursor": "ae1:xyz", "query": "q"}}}}}
    cache.put_sync(cache_key="t", base_key="bt", op=ae_cache.OP_TRANSCRIPT, user_scope="team",
                   req_limit=50, result_count=1, has_more=True, payload=payload, date_to="2026-11-20")
    assert ae_cache.payload_has_live_cursor(payload, op=ae_cache.OP_TRANSCRIPT)
    now_box[0] += ae_cache.CURSOR_SAFE_AGE_S + 1
    assert cache.get_sync("t", "bt", 50, op=ae_cache.OP_TRANSCRIPT)[0] is None
    stripped = ae_cache.strip_cursor(payload, op=ae_cache.OP_TRANSCRIPT)
    assert not ae_cache.payload_has_live_cursor(stripped, op=ae_cache.OP_TRANSCRIPT)


def test_a_sliced_old_hit_without_a_cursor_still_serves(tmp_path: Path) -> None:
    """Slicing a large page already clears its cursor, so an old large page can still
    answer a smaller request from cache."""
    now_box = [1000.0]
    cache = ae_cache.AlphaEngineSearchCache(
        tmp_path / "s.sqlite3", today_fn=lambda: "2026-11-20", now_fn=lambda: now_box[0]
    )
    cache.put_sync(cache_key="k50", base_key="b", op=ae_cache.OP_SEARCH_LIBRARY, user_scope="team",
                   req_limit=50, result_count=50, has_more=True,
                   payload=_ae_results_payload(50, has_more=True, cursor="ae1:abc"), date_to="2026-11-20")
    now_box[0] += ae_cache.CURSOR_SAFE_AGE_S + 60
    hit, _ = cache.get_sync("k10", "b", 10, op=ae_cache.OP_SEARCH_LIBRARY)
    assert hit is not None
    assert not ae_cache.payload_has_live_cursor(hit.payload, op=ae_cache.OP_SEARCH_LIBRARY)


def test_cursorless_pages_say_why_and_complete_pages_say_nothing() -> None:
    op = ae_cache.OP_SEARCH_LIBRARY
    stale = ae_cache.strip_cursor(_ae_results_payload(3, has_more=True, cursor="ae1:x"), op=op)
    assert ae_cache.cursor_unavailable_reason(stale) == "stale"
    complete = ae_cache.strip_cursor(_ae_results_payload(3), op=op)
    assert ae_cache.cursor_unavailable_reason(complete) == ""
    assert ae_cache.STALE_CURSOR_NOTE not in json.dumps(complete, ensure_ascii=False)


def test_a_stale_transcript_drops_its_continuation_and_keeps_its_warnings() -> None:
    payload = {"ok": True, "data": {"coverage": {"complete": False, "warnings": ["后续检索页失败，当前结果不完整"],
               "continuation_params": {"cursor": "ae1:xyz", "query": "q"}}}}
    stripped = ae_cache.strip_cursor(payload, op=ae_cache.OP_TRANSCRIPT)
    cov = stripped["data"]["coverage"]
    assert "continuation_params" not in cov
    assert cov["warnings"] == ["后续检索页失败，当前结果不完整", ae_cache.STALE_CONTINUATION_NOTE]
    assert ae_cache.cursor_unavailable_reason(stripped) == "stale"


def test_a_complete_stale_transcript_is_not_called_incomplete() -> None:
    payload = {"ok": True, "data": {"coverage": {"complete": True, "warnings": []}, "transcripts": [{"doc_id": "1"}]}}
    stripped = ae_cache.strip_cursor(payload, op=ae_cache.OP_TRANSCRIPT)
    assert ae_cache.cursor_unavailable_reason(stripped) == ""
    assert ae_cache.STALE_CURSOR_NOTE not in json.dumps(stripped, ensure_ascii=False)


def test_a_sliced_page_replaces_the_upstream_paging_note() -> None:
    payload = _ae_results_payload(50, has_more=True, cursor="ae1:x")
    payload["data"]["structuredContent"]["pagination_note"] = "继续使用 cursor，直到 has_more=false"
    sliced = ae_cache.slice_cached_payload(payload, op=ae_cache.OP_SEARCH_LIBRARY, target_limit=10)
    assert sliced["data"]["structuredContent"]["pagination_note"] == ae_cache.SLICED_CACHE_NOTE
    assert not ae_cache.payload_has_live_cursor(sliced, op=ae_cache.OP_SEARCH_LIBRARY)


def _make_clock_double(initial: float) -> tuple[list[float], Any]:
    box = [float(initial)]

    def _now() -> float:
        return box[0]

    return box, create_autospec(_now, side_effect=_now)


def test_ae_tracker_bounded_memory_dedup_sigs_and_prune_on_failed_or_no_session() -> None:
    mono_box, clock_double = _make_clock_double(1000.0)
    tracker = ae_cache.AlphaEngineCompanySearchTracker(
        window_s=1800.0,
        max_entries=4,
        now_fn=clock_double,
    )
    caller_a = {"user": "u1", "workspace": "ws1", "thread": "th-mem-a"}
    caller_b = {"user": "u2", "workspace": "ws2", "thread": "th-mem-b"}

    # 1. Repeated same signature under (session, company) keeps ONE timestamp entry (no list growth)
    for step in range(5):
        mono_box[0] += 10.0
        tracker.record_and_evaluate(
            caller_identity=caller_a,
            query="NVDA CapEx",
            result_count=2,
            returned_docs=[{"doc_id": f"doc_{step}", "title": "T", "date": "2026-11-10"}],
        )
    sig_map = tracker._records[("thread:th-mem-a", "NVDA")]
    assert isinstance(sig_map, dict)
    assert len(sig_map) == 1
    assert sig_map["nvda capex||"] == mono_box[0]

    # 2. Each record kind is capped at max_entries=4 across all sessions; oldest evicted first.
    #    Session A already has 1 sig ("nvda capex||"); add 2 more for Session A (=3), then 2 for Session B (=5 > 4).
    for q in ("NVDA Blackwell", "英伟达 算力"):
        mono_box[0] += 10.0
        tracker.record_and_evaluate(
            caller_identity=caller_a,
            query=q,
            result_count=1,
            returned_docs=[{"doc_id": f"a_{q}", "title": "T", "date": "2026-11-10"}],
        )
    for idx, q in enumerate(("TSMC CoWoS", "台积电 2nm")):
        mono_box[0] += 10.0
        tracker.record_and_evaluate(
            caller_identity=caller_b,
            query=q,
            result_count=1,
            returned_docs=[{"doc_id": f"b_{idx}", "title": "T", "date": "2026-11-10"}],
        )
    total_sig_records = sum(len(m) for m in tracker._records.values())
    total_doc_records = sum(len(v) for v in tracker._company_docs.values())
    assert total_sig_records == 4
    assert len(tracker._query_history) == 4
    assert total_doc_records == 4
    # Oldest entry from Session A ("nvda capex||") was evicted by newer Session B entries
    assert "nvda capex||" not in tracker._records[("thread:th-mem-a", "NVDA")]
    assert ("thread:th-mem-a", "nvda capex||") not in tracker._query_history
    assert ("thread:th-mem-b", "TSM") in tracker._records

    # 3. Expiration pruning runs even on sessionless or failed calls
    mono_box[0] += 1801.0
    tracker.record_and_evaluate(caller_identity=None, query="anything", ok=False)
    assert tracker._records == {}
    assert tracker._query_history == {}
    assert tracker._company_docs == {}


def test_alphaengine_wal_recovery_and_quick_check_timing_fields(
    tmp_path: Path,
) -> None:
    """wal_recover_and_check_sync reports timing fields, supports deferring quick_check,
    and quick_check_sync runs read-only without holding cache._lock."""
    db_path = tmp_path / "ae_cache.db"
    cache = ae_cache.AlphaEngineSearchCache(db_path=db_path)
    cache.set_lock_check(lambda: True)

    rec_full = cache.wal_recover_and_check_sync()
    assert rec_full["ok"] is True
    assert rec_full["quick_check"] == "ok"
    assert isinstance(rec_full["quick_check_ms"], int) and rec_full["quick_check_ms"] >= 0
    assert isinstance(rec_full["wal_checkpoint_ms"], int) and rec_full["wal_checkpoint_ms"] >= 0

    rec_deferred = cache.wal_recover_and_check_sync(include_quick_check=False)
    assert rec_deferred["ok"] is True
    assert rec_deferred["quick_check"] == "deferred"
    assert rec_deferred["quick_check_ms"] is None
    assert isinstance(rec_deferred["wal_checkpoint_ms"], int) and rec_deferred["wal_checkpoint_ms"] >= 0

    with cache._lock:
        qc = cache.quick_check_sync()
    assert qc["ok"] is True
    assert qc["quick_check"] == "ok"
    assert isinstance(qc["quick_check_ms"], int) and qc["quick_check_ms"] >= 0


def _make_owned_alphaengine_connector(tmp_path: Path) -> Any:
    from scripts.dalton.research_runtime.host_connectors.alphaengine import AlphaEngineConnector

    ownership_file = tmp_path / "handoff-journal.json"
    ownership_file.write_text(
        json.dumps({"alphaengine_target_owner": "research_host_8951", "operation_id": "test-op"}),
        encoding="utf-8",
    )
    connector = AlphaEngineConnector(
        cache_db=tmp_path / "alphaengine_search_cache.sqlite3",
        usage_file=tmp_path / "bridge-usage.json",
        alphaengine_usage_file=tmp_path / "alphaengine_usage.jsonl",
        query_log_dir=tmp_path / "alphaengine_search_queries",
        ownership_file=ownership_file,
    )
    assert connector.initialize_from_ownership(timeout_s=2.0) is True
    return connector


@pytest.mark.asyncio
async def test_personal_meeting_variants_always_bypass_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real `AlphaEngineConnector` bypasses cache across Alice, Bob, and anonymous callers for all personal-meeting variants."""
    from src.dalton.capabilities import CapabilityId
    from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY, CallerIdentity

    connector = _make_owned_alphaengine_connector(tmp_path)
    upstream_calls = 0

    async def _fake_upstream(
        tool_name: str,
        arguments: dict[str, Any],
        *,
        timeout_s: float,
    ) -> dict[str, Any]:
        nonlocal upstream_calls
        del tool_name, arguments, timeout_s
        upstream_calls += 1
        return {
            "ok": True,
            "status": "ok",
            "results": [{"doc_id": f"doc_{upstream_calls}", "title": f"Personal Note {upstream_calls}"}],
            "count": 1,
            "has_more": False,
        }

    monkeypatch.setattr(
        connector,
        "_call_upstream_mcp",
        create_autospec(connector._call_upstream_mcp, side_effect=_fake_upstream),
    )

    personal_variants = [
        {"meeting_scope": "personal"},
        {"own_reservations_only": True},
        {"document_categories": ["personal_meetings"]},
        {"document_codes": ["personalMeeting"]},
        {"type_ids": ["personalMeeting"]},
    ]
    active_caps = frozenset({CapabilityId.ALPHAENGINE})
    expected_calls = 0
    caller_tok = CURRENT_CALLER_IDENTITY.set(
        CallerIdentity(verified=True, user="alice", tier="internal")
    )
    try:
        for params_item in personal_variants:
            args_personal = {
                "query": "1on1 notes",
                "params": dict(params_item),
            }
            # Authenticated Alice x2 + Bob + Anonymous -> all bypass, zero shared/persisted cache!
            r_a1 = await connector.call_tool(
                "search_library", dict(args_personal), active_caps=active_caps, caller_key="alice"
            )
            r_a2 = await connector.call_tool(
                "search_library", dict(args_personal), active_caps=active_caps, caller_key="alice"
            )
            r_b1 = await connector.call_tool(
                "search_library", dict(args_personal), active_caps=active_caps, caller_key="bob"
            )
            r_anon = await connector.call_tool(
                "search_library", dict(args_personal), active_caps=active_caps, caller_key="anonymous"
            )
            expected_calls += 4
            seen_ids = set()
            for resp in (r_a1, r_a2, r_b1, r_anon):
                assert resp["ok"] is True
                assert "_bridge_cache" not in resp
                seen_ids.add(resp["results"][0]["doc_id"])
            assert len(seen_ids) == 4
        import sqlite3

        with sqlite3.connect(str(connector.cache.db_path)) as conn:
            row_count = conn.execute("SELECT COUNT(*) FROM ae_search_cache").fetchone()[0]
        assert row_count == 0
    finally:
        CURRENT_CALLER_IDENTITY.reset(caller_tok)
        connector.release_owner_lock()

    assert upstream_calls == expected_calls


@pytest.mark.asyncio
async def test_p2_v4_key_normalization_and_v3_dual_read_write_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seeding only a v3 cache entry allows a v4 query on `AlphaEngineConnector` to hit without
    upstream, write back v4 preserving original `fetched_at`/`expires_at`, and serve subsequent
    lowercase queries directly from v4."""
    import sqlite3

    from src.dalton.capabilities import CapabilityId

    # 1. Case, fullwidth, whitespace, keyword list order/dups, and pure-date normalization
    p_a = ae_cache.prepare_alphaengine_search_request(
        {
            "route": "alphaengine",
            "operation": "search_library",
            "query": "  ＮＶＤＡ\tＢｌａｃｋｗｅｌｌ   CapEx  ",
            "start": "2026-11-01",
            "end": "2026-11-17",
            "limit": 10,
            "params": {
                "keywords": ["CoWoS", "  ＡＩ ", "cowos"],
                "company_names": ["Beta", "Alpha", "Beta"],
                "type_ids": [2, 1, 2],
            },
        },
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    p_b = ae_cache.prepare_alphaengine_search_request(
        {
            "route": "alphaengine",
            "operation": "search_library",
            "query": "nvda blackwell capex",
            "start": "2026/11/01",
            "end": "20261117",
            "limit": 10,
            "params": {
                "keywords": ["ai", "CoWoS"],
                "company_names": ["Alpha", "Beta"],
                "type_ids": [1, 2],
            },
        },
        op=ae_cache.OP_SEARCH_LIBRARY,
    )
    assert p_a.cache_key == p_b.cache_key
    assert p_a.base_key == p_b.base_key
    assert p_a.date_from == "2026-11-01"
    assert p_a.date_to == "2026-11-17"

    # 2. v3 fallback read + automatic v4 write-back preserving original timestamps
    connector = _make_owned_alphaengine_connector(tmp_path)
    active_caps = frozenset({CapabilityId.ALPHAENGINE})
    try:
        cache = connector.cache
        wall_box = [50_000.0]
        cache._now_fn = lambda: wall_box[0]
        cache._today_fn = lambda: "2026-11-18"
        await cache.initialize()

        v3_args = {
            "query": "TSMC CoWoS",
            "start": "2026-10-01",
            "end": "2026-11-10",
            "limit": 5,
            "params": {
                "query": "TSMC CoWoS",
                "date_from": "2026-10-01",
                "date_to": "2026-11-10",
                "limit": 5,
                "sort": "relevance",
            },
        }
        plan = ae_cache.prepare_alphaengine_search_request(
            {
                "query": "TSMC CoWoS",
                "ticker": "",
                "start": "2026-10-01",
                "end": "2026-11-10",
                "limit": 5,
                "params": dict(v3_args["params"]),
            },
            op=ae_cache.OP_SEARCH_LIBRARY,
            caller_user="alice",
        )
        assert plan.cache_key != plan.legacy_cache_key

        # Seed ONLY the v3 entry in SQLite
        put_res = await cache.put(
            cache_key=plan.legacy_cache_key,
            base_key=plan.legacy_base_key,
            op=plan.op,
            user_scope="team",
            req_limit=plan.req_limit,
            result_count=2,
            has_more=False,
            payload={
                "ok": True,
                "status": "ok",
                "results": [
                    {"doc_id": "v3_doc_1", "title": "V3 Note 1"},
                    {"doc_id": "v3_doc_2", "title": "V3 Note 2"},
                ],
                "count": 2,
                "has_more": False,
            },
            date_to=plan.date_to,
        )
        assert put_res is not None
        orig_fetched_at, orig_expires_at = put_res

        upstream_mock = create_autospec(connector._call_upstream_mcp)
        monkeypatch.setattr(connector, "_call_upstream_mcp", upstream_mock)

        # Query with original v3 query ("TSMC CoWoS") under v4:
        # v4 key misses, falls back to v3 key, hits without calling upstream, and writes v4 copy;
        # subsequent lowercase query ("tsmc cowos") then hits the migrated v4 entry directly!
        from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY, CallerIdentity

        caller_tok = CURRENT_CALLER_IDENTITY.set(
            CallerIdentity(verified=True, user="alice", tier="internal")
        )
        try:
            wall_box[0] += 100.0
            r_hit = await asyncio.wait_for(
                connector.call_tool(
                    "search_library",
                    dict(v3_args),
                    active_caps=active_caps,
                    caller_key="alice",
                ),
                timeout=5.0,
            )
            assert upstream_mock.call_count == 0
            assert r_hit["ok"] is True
            assert r_hit["_bridge_cache"]["status"] == "hit"
            assert r_hit["results"][0]["doc_id"].startswith("v3_")

            # Verify a v4 row was written into SQLite with the original fetched_at / expires_at
            with sqlite3.connect(str(cache.db_path)) as conn:
                v4_row = conn.execute(
                    "SELECT fetched_at, expires_at FROM ae_search_cache WHERE cache_key = ?",
                    (plan.cache_key,),
                ).fetchone()
            assert v4_row is not None
            assert v4_row[0] == pytest.approx(orig_fetched_at)
            assert v4_row[1] == pytest.approx(orig_expires_at)

            # Now lowercase query hits the migrated v4 entry directly without touching v3 or upstream
            r_hit_lower = await asyncio.wait_for(
                connector.call_tool(
                    "search_library",
                    {
                        "query": "tsmc cowos",
                        "start": "2026-10-01",
                        "end": "2026-11-10",
                        "limit": 5,
                    },
                    active_caps=active_caps,
                    caller_key="alice",
                ),
                timeout=5.0,
            )
            assert upstream_mock.call_count == 0
            assert r_hit_lower["ok"] is True
            assert r_hit_lower["_bridge_cache"]["status"] == "hit"
        finally:
            CURRENT_CALLER_IDENTITY.reset(caller_tok)
    finally:
        connector.release_owner_lock()


def test_user_daily_search_quota_ledger_beijing_rollover_and_14d_cleanup(tmp_path: Path) -> None:
    """`ae_user_daily_search_quota` enforces limits atomically, rolls over at 00:00 CST, and prunes >14d rows."""
    import sqlite3
    from datetime import datetime, timezone

    db_path = tmp_path / "quota_ledger.sqlite"
    # 2026-12-17 23:59:59 Asia/Shanghai == 2026-12-17 15:59:59 UTC
    ts_before_midnight = datetime(2026, 12, 17, 15, 59, 59, tzinfo=timezone.utc).timestamp()
    # 2026-12-18 00:00:00 Asia/Shanghai == 2026-12-17 16:00:00 UTC
    ts_after_midnight = datetime(2026, 12, 17, 16, 0, 0, tzinfo=timezone.utc).timestamp()

    clock = [ts_before_midnight]
    cache = ae_cache.AlphaEngineSearchCache(db_path, now_fn=lambda: clock[0])
    assert cache.initialize_sync() is True

    # Limit = 2: first two allowed, third denied
    r1 = cache.try_consume_user_search_quota_sync("u1", limit=2)
    r2 = cache.try_consume_user_search_quota_sync("u1", limit=2)
    r3 = cache.try_consume_user_search_quota_sync("u1", limit=2)
    assert (r1.allowed, r1.used, r1.beijing_date) == (True, 1, "2026-12-17")
    assert (r2.allowed, r2.used, r2.beijing_date) == (True, 2, "2026-12-17")
    assert (r3.allowed, r3.used, r3.beijing_date) == (False, 2, "2026-12-17")

    # Limit = 0 (paused): denied immediately without incrementing
    r_zero = cache.try_consume_user_search_quota_sync("u2", limit=0)
    assert (r_zero.allowed, r_zero.used, r_zero.limit) == (False, 0, 0)

    # Limit = None (unlimited): always allowed and records usage
    r_unlim = cache.try_consume_user_search_quota_sync("u1", limit=None)
    assert (r_unlim.allowed, r_unlim.used, r_unlim.limit) == (True, 3, None)

    # Crossing Beijing midnight resets to 2026-12-18
    clock[0] = ts_after_midnight
    r_next_day = cache.try_consume_user_search_quota_sync("u1", limit=2)
    assert (r_next_day.allowed, r_next_day.used, r_next_day.beijing_date) == (True, 1, "2026-12-18")

    # Seed a 15-day-old row (2026-12-03) and a 14-day-old row (2026-12-04) relative to 2026-12-18
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO ae_user_daily_search_quota (beijing_date, user_id, used_count, updated_at) VALUES (?, ?, ?, ?)",
            ("2026-12-03", "old-user", 9, ts_after_midnight - 15 * 86400),
        )
        conn.execute(
            "INSERT INTO ae_user_daily_search_quota (beijing_date, user_id, used_count, updated_at) VALUES (?, ?, ?, ?)",
            ("2026-12-04", "keep-user", 4, ts_after_midnight - 14 * 86400),
        )
        conn.commit()

    # Existing cleanup path (`initialize_sync` -> `_cleanup_conn`) removes rows older than 14 days
    assert cache.initialize_sync() is True
    with sqlite3.connect(str(db_path)) as conn:
        dates = {
            row[0]
            for row in conn.execute(
                "SELECT beijing_date FROM ae_user_daily_search_quota"
            ).fetchall()
        }
    assert "2026-12-03" not in dates
    assert {"2026-12-04", "2026-12-17", "2026-12-18"}.issubset(dates)

    # Beijing date is sampled AFTER acquiring the lock / BEGIN IMMEDIATE:
    # if a thread starts waiting before midnight and enters after midnight, it gets the new day.
    clock[0] = ts_before_midnight
    # Exhaust 2026-12-17 for u-waiter
    assert cache.try_consume_user_search_quota_sync("u-waiter", limit=1).allowed is True
    assert cache.try_consume_user_search_quota_sync("u-waiter", limit=1).allowed is False

    result_box: list[ae_cache.QuotaConsumeResult] = []
    started = threading.Event()

    def _waiter() -> None:
        started.set()
        result_box.append(cache.try_consume_user_search_quota_sync("u-waiter", limit=1))

    with cache._lock:
        t = threading.Thread(target=_waiter)
        t.start()
        started.wait(timeout=2.0)
        # Advance clock past Beijing midnight while lock is held
        clock[0] = ts_after_midnight
    t.join(timeout=5.0)
    assert len(result_box) == 1
    assert (result_box[0].allowed, result_box[0].used, result_box[0].beijing_date) == (
        True,
        1,
        "2026-12-18",
    )


def test_company_alias_index_is_owned_by_connector_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_src = (SCRIPTS_DALTON / "alphaengine_search_cache.py").read_text(encoding="utf-8")
    assert "plugins/dalton/skills" not in cache_src
    assert "plugins/dalton_data/data" not in cache_src
    assert '"plugins"' not in cache_src
    assert ae_cache._COMPANY_ALIASES_PATH == (
        SCRIPTS_DALTON / "research_runtime" / "config" / "alphaengine_company_aliases.json"
    )
    assert ae_cache._COMPANY_ALIASES_PATH.is_file()

    monkeypatch.setattr(ae_cache, "_CACHED_COMPANY_INDEX", None)
    idx = ae_cache._load_company_index()
    assert idx
    assert "300308" in ae_cache.extract_companies_from_search("中际旭创 业绩")
    assert "000333.SZ" in ae_cache.extract_companies_from_search("美的集团 业绩")
    assert "AFRM" in ae_cache.extract_companies_from_search("AFRM earnings")
    assert "NOW" in ae_cache.extract_companies_from_search("$NOW Q4")
    assert "NOW" not in ae_cache.extract_companies_from_search("buy now pay later")

    # Missing connector alias file still skips cleanly and retains core aliases
    monkeypatch.setattr(ae_cache, "_COMPANY_ALIASES_PATH", tmp_path / "missing_aliases.json")
    monkeypatch.setattr(ae_cache, "_CACHED_COMPANY_INDEX", None)
    fallback_idx = ae_cache._load_company_index()
    assert len(fallback_idx) > 0
    assert "NVDA" in ae_cache.extract_companies_from_search("NVDA earnings")
    assert "000333.SZ" not in ae_cache.extract_companies_from_search("美的集团 业绩")
    monkeypatch.setattr(ae_cache, "_CACHED_COMPANY_INDEX", None)

