"""Unit tests for DALTON_ALPHAENGINE_MCP_TOKEN resolution, proxy bypass, deploy health check, and caller forwarding."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import create_autospec
import urllib.request

import httpx
import pytest

from scripts.dalton.research_runtime import legacy_shared
from scripts.dalton.research_runtime.host_connectors import shared_runtime
from scripts.dalton.research_runtime.host_connectors.alphaengine import (
    AlphaEngineConnector,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNTIME_DIR = REPO_ROOT / "scripts" / "dalton" / "research_runtime"
DEPLOY_SCRIPT = REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "deploy_main.sh"


def _load_module(name: str, rel_path: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(str(RUNTIME_DIR))
    monkeypatch.syspath_prepend(str(RUNTIME_DIR / "scripts"))
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    return mod


def _make_fake_opener(captured: list[urllib.request.Request], payload: dict):
    opener = create_autospec(urllib.request.OpenerDirector, instance=True)

    def _open(req, timeout=None):
        captured.append(req)
        buf = io.BytesIO(json.dumps(payload).encode("utf-8"))
        buf.status = 200  # type: ignore[attr-defined]
        buf.__enter__ = lambda self=buf: self  # type: ignore[attr-defined]
        buf.__exit__ = lambda *args: False  # type: ignore[attr-defined]
        return buf

    opener.open.side_effect = _open
    return opener


def _install_noproxy_build_opener(
    monkeypatch: pytest.MonkeyPatch,
    captured: list[urllib.request.Request],
    payload: dict,
):
    opener = _make_fake_opener(captured, payload)
    proxy_handlers: list[urllib.request.ProxyHandler] = []

    def _build_opener(*handlers):
        for h in handlers:
            if isinstance(h, urllib.request.ProxyHandler):
                proxy_handlers.append(h)
        return opener

    monkeypatch.setattr(urllib.request, "build_opener", _build_opener)
    return proxy_handlers


def test_is_alphaengine_mcp_loopback_url_strict() -> None:
    assert legacy_shared.is_alphaengine_mcp_loopback_url("http://127.0.0.1:8950/mcp")
    assert legacy_shared.is_alphaengine_mcp_loopback_url("http://localhost:8950/mcp/")
    assert legacy_shared.is_alphaengine_mcp_loopback_url("http://[::1]:8950/mcp")
    assert not legacy_shared.is_alphaengine_mcp_loopback_url("http://example.com:8950/mcp")
    assert not legacy_shared.is_alphaengine_mcp_loopback_url("http://127.0.0.1:8951/mcp")
    assert not legacy_shared.is_alphaengine_mcp_loopback_url("http://127.0.0.1:8950/health")
    assert not legacy_shared.is_alphaengine_mcp_loopback_url("http://user@127.0.0.1:8950/mcp")
    assert not legacy_shared.is_alphaengine_mcp_loopback_url("ftp://127.0.0.1:8950/mcp")


def test_resolve_alphaengine_mcp_token_precedence_and_target_guard(tmp_path: Path) -> None:
    env_file = tmp_path / "research-host.env"
    env_file.write_text('DALTON_ALPHAENGINE_MCP_TOKEN="file-secret"\n', encoding="utf-8")

    # Env wins over file
    assert (
        legacy_shared.resolve_alphaengine_mcp_token(
            "http://127.0.0.1:8950/mcp",
            environ={
                "DALTON_ALPHAENGINE_MCP_TOKEN": "env-secret",
                "DALTON_RESEARCH_HOST_ENV_FILE": str(env_file),
            },
        )
        == "env-secret"
    )
    # File fallback
    assert (
        legacy_shared.resolve_alphaengine_mcp_token(
            "http://127.0.0.1:8950/mcp",
            environ={"DALTON_RESEARCH_HOST_ENV_FILE": str(env_file)},
        )
        == "file-secret"
    )
    # Non-loopback or non-8950 never receives token
    assert (
        legacy_shared.resolve_alphaengine_mcp_token(
            "http://evil.example.com:8950/mcp",
            environ={"DALTON_ALPHAENGINE_MCP_TOKEN": "env-secret"},
        )
        == ""
    )
    assert (
        legacy_shared.resolve_alphaengine_mcp_token(
            "http://127.0.0.1:9999/mcp",
            environ={"DALTON_ALPHAENGINE_MCP_TOKEN": "env-secret"},
        )
        == ""
    )


def test_token_excluded_from_research_host_process_env_allowlist() -> None:
    assert "DALTON_ALPHAENGINE_MCP_TOKEN" not in shared_runtime.EXTRA_HOST_ENV_KEYS
    core_main = (REPO_ROOT / "src" / "dalton" / "research_host" / "__main__.py").read_text(
        encoding="utf-8"
    )
    assert "DALTON_ALPHAENGINE_MCP_TOKEN" not in core_main


def test_alphaengine_connector_sends_token_from_env_file_only_to_loopback_8950(
    tmp_path: Path,
) -> None:
    env_file = tmp_path / "research-host.env"
    env_file.write_text('DALTON_ALPHAENGINE_MCP_TOKEN="tok-file-conn"\n', encoding="utf-8")
    captured: list[tuple[str, dict[str, str]]] = []

    class _FakeResponse:
        status_code = 200
        headers: dict[str, str] = {}
        text = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"ok": True}}})

        def json(self):
            return json.loads(self.text)

    trust_env_seen: list[bool] = []

    def _client_factory(*, timeout: float | httpx.Timeout | None = None, trust_env: bool = True) -> httpx.AsyncClient:
        _ = timeout
        trust_env_seen.append(trust_env)
        client = create_autospec(httpx.AsyncClient, instance=True)

        async def _aenter():
            return client

        async def _aexit(*_args):
            return False

        async def _post(url, json=None, headers=None):
            captured.append((url, dict(headers or {})))
            return _FakeResponse()

        client.__aenter__.side_effect = _aenter
        client.__aexit__.side_effect = _aexit
        client.post.side_effect = _post
        return client

    env = {"DALTON_RESEARCH_HOST_ENV_FILE": str(env_file)}
    conn_local = AlphaEngineConnector(
        cache_db=tmp_path / "c1.sqlite3",
        usage_file=tmp_path / "u1.json",
        alphaengine_usage_file=tmp_path / "au1.jsonl",
        query_log_dir=tmp_path / "q1",
        upstream_url="http://127.0.0.1:8950/mcp",
        http_client_factory=_client_factory,
        environ=env,
    )
    asyncio.run(conn_local._call_upstream_mcp("auth_status", {}, timeout_s=5.0))
    assert captured[-1][1].get("Authorization") == "Bearer tok-file-conn"
    assert trust_env_seen[-1] is False

    conn_remote = AlphaEngineConnector(
        cache_db=tmp_path / "c2.sqlite3",
        usage_file=tmp_path / "u2.json",
        alphaengine_usage_file=tmp_path / "au2.jsonl",
        query_log_dir=tmp_path / "q2",
        upstream_url="http://other.example.com:8950/mcp",
        http_client_factory=_client_factory,
        environ=env,
    )
    asyncio.run(conn_remote._call_upstream_mcp("auth_status", {}, timeout_s=5.0))
    assert "Authorization" not in captured[-1][1]
    assert trust_env_seen[-1] is False


def test_wechat_mp_sync_sends_token_only_to_loopback_8950(monkeypatch: pytest.MonkeyPatch) -> None:
    sync_mod = _load_module(
        "_test_wechat_mp_sync_tok",
        "scripts/dalton/research_runtime/extra_plugins/dalton-wechat-mp/sync.py",
        monkeypatch,
    )
    monkeypatch.setenv("DALTON_ALPHAENGINE_MCP_TOKEN", "tok-wx")
    captured: list[urllib.request.Request] = []
    proxy_handlers = _install_noproxy_build_opener(
        monkeypatch,
        captured,
        {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"status": "ready"}}},
    )

    sync_mod.mcp_call("auth_status", {}, mcp_url="http://127.0.0.1:8950/mcp", retry_delays=())
    assert captured[-1].get_header("Authorization") == "Bearer tok-wx"
    assert any(h.proxies == {} for h in proxy_handlers)

    sync_mod.mcp_call("auth_status", {}, mcp_url="http://other.example.com:8950/mcp", retry_delays=())
    assert captured[-1].get_header("Authorization") is None


def test_data_gateway_sends_alphaengine_token(monkeypatch: pytest.MonkeyPatch) -> None:
    dg_mod = _load_module(
        "_test_data_gateway_tok",
        "scripts/dalton/research_runtime/scripts/data_gateway.py",
        monkeypatch,
    )
    monkeypatch.setenv("DALTON_ALPHAENGINE_MCP_TOKEN", "tok-dg")
    captured: list[urllib.request.Request] = []
    proxy_handlers = _install_noproxy_build_opener(
        monkeypatch,
        captured,
        {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"status": "ready"}}},
    )

    route = {"id": "alphaengine", "operations": ["auth_status"]}
    args = argparse.Namespace(
        operation="auth_status",
        params_json="{}",
        query=None,
        start=None,
        end=None,
        limit=10,
        timeout=5.0,
    )
    dg_mod.native_request(route, args, execute_request=True)
    assert captured[-1].get_header("Authorization") == "Bearer tok-dg"
    assert any(h.proxies == {} for h in proxy_handlers)


def test_tmtb_alphaengine_sync_sends_token_without_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    tmtb_mod = _load_module(
        "_test_tmtb_sync_tok",
        "scripts/dalton/research_runtime/scripts/tmtb_alphaengine_sync.py",
        monkeypatch,
    )
    monkeypatch.setenv("DALTON_ALPHAENGINE_MCP_TOKEN", "tok-tmtb")
    captured: list[urllib.request.Request] = []
    proxy_handlers = _install_noproxy_build_opener(
        monkeypatch,
        captured,
        {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"status": "ready"}}},
    )

    tmtb_mod.mcp_call("auth_status", {})
    assert captured[-1].get_header("Authorization") == "Bearer tok-tmtb"
    assert proxy_handlers and all(h.proxies == {} for h in proxy_handlers)


def test_research_image_ingest_sends_token_without_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    ingest_mod = _load_module(
        "_test_image_ingest_tok",
        "scripts/dalton/research_runtime/scripts/research_image_ingest.py",
        monkeypatch,
    )
    monkeypatch.setenv("DALTON_ALPHAENGINE_MCP_TOKEN", "tok-img")
    captured: list[urllib.request.Request] = []
    proxy_handlers = _install_noproxy_build_opener(
        monkeypatch,
        captured,
        {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"status": "ready"}}},
    )

    ingest_mod.mcp("auth_status", {})
    assert captured[-1].get_header("Authorization") == "Bearer tok-img"
    assert proxy_handlers and all(h.proxies == {} for h in proxy_handlers)


def test_earnings_ai_scan_sends_token_only_to_local_8950_without_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.dalton.ai_finance import alphaengine_earnings_ai_scan as scan_mod

    monkeypatch.setenv("DALTON_ALPHAENGINE_MCP_TOKEN", "tok-scan")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "tok-host")

    cfg_local = scan_mod.resolve_alphaengine_transport_config(explicit_url="http://127.0.0.1:8950/mcp")
    assert cfg_local["bearer_token"] == "tok-scan"

    cfg_remote = scan_mod.resolve_alphaengine_transport_config(explicit_url="http://example.com:8950/mcp")
    assert cfg_remote["bearer_token"] == ""

    cfg_wrong_port = scan_mod.resolve_alphaengine_transport_config(explicit_url="http://127.0.0.1:9999/mcp")
    assert cfg_wrong_port["bearer_token"] == ""

    cfg_host = scan_mod.resolve_alphaengine_transport_config(
        explicit_url="http://127.0.0.1:8951/mcp/alphaengine"
    )
    assert cfg_host["bearer_token"] == "tok-host"

    captured: list[urllib.request.Request] = []
    proxy_handlers = _install_noproxy_build_opener(
        monkeypatch,
        captured,
        {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"status": "ready"}}},
    )
    rpc = scan_mod.rpc_from_transport("http://127.0.0.1:8950/mcp", timeout=5)
    rpc("auth_status", {})
    assert captured[-1].get_header("Authorization") == "Bearer tok-scan"
    assert proxy_handlers and all(h.proxies == {} for h in proxy_handlers)


@pytest.mark.parametrize(
    ("token_val", "port", "expect_auth_header"),
    [
        ("deploy-secret-token-xyz", "8950", True),
        ("", "8950", False),
        ("deploy-secret-token-xyz", "8959", False),
    ],
)
def test_deploy_main_wait_alphaengine_mcp_health_headers_and_xtrace(
    tmp_path: Path,
    token_val: str,
    port: str,
    expect_auth_header: bool,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl_log = tmp_path / "curl_calls.jsonl"
    curl_log.write_text("", encoding="utf-8")

    fake_curl = bin_dir / "curl"
    fake_curl.write_text(
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
hdr_stdin = sys.stdin.read() if "@-" in args else ""
with Path(os.environ["FAKE_CURL_LOG"]).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": args, "stdin": hdr_stdin}}) + "\\n")
if "-w" in args:
    print("401", end="")
else:
    print(json.dumps({{"jsonrpc": "2.0", "id": 1, "result": {{"tools": [{{"name": "search_library"}}]}} }}))
""",
        encoding="utf-8",
    )
    fake_curl.chmod(0o755)

    env_file = tmp_path / "research-host.env"
    if token_val:
        env_file.write_text(f'DALTON_ALPHAENGINE_MCP_TOKEN="{token_val}"\n', encoding="utf-8")

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "DALTON_DEPLOY_LIB_ONLY": "1",
        "DALTON_REPO_ROOT": str(REPO_ROOT),
        "DALTON_ALPHAENGINE_MCP_PORT": port,
        "DALTON_ALPHAENGINE_MCP_WAIT_TIMEOUT": "2",
        "DALTON_RESEARCH_HOST_ENV_FILE": str(env_file),
        "FAKE_CURL_LOG": str(curl_log),
    }
    env.pop("DALTON_ALPHAENGINE_MCP_TOKEN", None)

    script = (
        f'set -uo pipefail\n'
        f'source "{DEPLOY_SCRIPT}"\n'
        f'set -x\n'
        f'wait_alphaengine_mcp_health 2\n'
        f'echo AFTER_WAIT_TRACE_CHECK\n'
    )
    res = subprocess.run(
        ["bash", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "alphaengine-mcp health ok" in res.stdout
    assert "AFTER_WAIT_TRACE_CHECK" in res.stderr

    calls = [json.loads(line) for line in curl_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert calls
    first = calls[0]
    if expect_auth_header:
        assert f"Authorization: Bearer {token_val}" in first["stdin"]
        assert token_val not in " ".join(first["argv"])
        # Second call is unauthenticated 401 check
        assert len(calls) >= 2
        assert "Authorization:" not in calls[1]["stdin"]
    else:
        assert "Authorization:" not in first["stdin"]
        assert len(calls) == 1

    # Token must never leak into bash -x trace or stdout/stderr
    if token_val:
        assert token_val not in res.stdout
        assert token_val not in res.stderr
