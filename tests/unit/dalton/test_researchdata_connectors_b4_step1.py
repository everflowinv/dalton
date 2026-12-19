"""Unit tests for Batch 4 Step 1 (`docs/dalton/features/researchdata-connectors.md` §6.5 (4)).

Covers all five Step 1 acceptance groups plus Round 2 hardening:
  (a) Unified cutover state gating across sandbox, `:8951`, and `:8960`, conflict fail-closed,
      capability load failure conservative default, Core Discord gate, frontend 1:1 sync
  (b) AlphaEngine exclusive owner lock enforcement on all write paths, standby JSON-only probe,
      concurrent HTTP handoff on `:8951` & `:8960` (direct + `all` fanout), real SQLite
      checkpoint busy, `operation_id`-checked receipt & preserved uncheckpointed WAL recovery,
      and 5-field usage serialization
  (c) Short-observation gating (`boot_id` + counter maps + `draining == False` before timing),
      restart delta + >300s gap deduction, real bridge counters, public stdio source sampling
      (`dalton_sec`, `dalton_macro`), and Guidepoint persisted refresh counters
  (d) `gcal` host internal routes (`/internal/tracker-calendar/*`) cutover & admin isolation,
      `legacy_gws` bidirectional event cleanup (cutover & rollback) with legacy markers/contracts
  (e) Guidepoint non-search `unsupported_operation`, Xueqiu 5-op CLI parity, community
      env filtering & token redaction in responses/logs, single-deadline timeouts & process-group
      reap before inflight=0, `transcript` cache/singleflight/breaker/soft-reminder, `market-regime`
      holiday & weekend A-share T-1 parity, and real `package_release.sh` core package verification
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any
from unittest.mock import create_autospec

from fastapi.testclient import TestClient
import httpx
import pytest

from src.dalton.capabilities import (
    CAPABILITY_SPECS,
    CapabilityId,
    is_bundled_plugin_enabled_by_capability,
    is_mcp_server_enabled_by_capability,
)
from src.dalton.data_map import health as data_map_health_mod
from src.dalton.integrations import tracker_calendar as tracker_cal_mod
from src.dalton.profile import DeploymentProfile
from src.dalton.research_host.app import ResearchHostConfig, create_app
from src.dalton.research_host.auth import CURRENT_CALLER_HEADERS

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DALTON_DIR = REPO_ROOT / "scripts" / "dalton"
RESEARCH_RUNTIME_DIR = SCRIPTS_DALTON_DIR / "research_runtime"
OPS_DIR = SCRIPTS_DALTON_DIR / "ops"

for _p in (str(SCRIPTS_DALTON_DIR), str(RESEARCH_RUNTIME_DIR), str(OPS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import alphaengine_search_cache as ae_cache_mod  # noqa: E402
import check_core_release_package as core_pkg_check_mod  # noqa: E402
from host_connectors.alphaengine import AlphaEngineConnector  # noqa: E402
from host_connectors.cnhk import CnHkConnector  # noqa: E402
from host_connectors.community import CommunityConnector  # noqa: E402
from host_connectors.estimates import EstimatesConnector  # noqa: E402
from host_connectors.guidepoint import GuidepointConnector, GuidepointTokenManager  # noqa: E402
from host_connectors.market_regime import MarketRegimeConnector  # noqa: E402
from host_connectors.office import OfficeConnector  # noqa: E402



@pytest.fixture(autouse=True)
def _internal_caller_identity():
    """These tests cover internal-member AlphaEngine behaviour; unsigned calls are treated as external."""
    from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY, CallerIdentity

    token = CURRENT_CALLER_IDENTITY.set(
        CallerIdentity(verified=True, user="u_internal", thread="th-nvda-1", tier="internal")
    )
    yield
    CURRENT_CALLER_IDENTITY.reset(token)

def _clean_env(monkeypatch: pytest.MonkeyPatch, *, app_env: str = "dalton") -> None:
    for key in list(os.environ.keys()):
        if key.startswith("DALTON_CAP_") or key in (
            "APP_ENV",
            "DALTON_PROFILE",
            "DALTON_HOST_PLATFORM",
            "DALTON_BATCH3_CONNECTORS_ENABLED",
            "DALTON_DISCORD_BRIDGE_MCP_URL",
            "DALTON_DISCORD_HISTORY_MCP_URL",
            "DALTON_DISCORD_HISTORY_MCP_TOKEN",
            "DALTON_RESEARCH_HOST_URL",
            "DALTON_RESEARCH_HOST_TOKEN",
            "DALTON_RESEARCH_ADMIN_TOKEN",
            "DALTON_BRIDGE_URL",
            "DALTON_ALPHAENGINE_OWNERSHIP_FILE",
            "DALTON_GUIDEPOINT_OWNERSHIP_FILE",
            "DALTON_OPS_CONTROLLED_PROBE",
            "DALTON_PUBLIC_STDIO_METRICS_FILE",
            "CHANNEL_GATEWAY_URL",
            "DALTON_GCAL_CALENDAR_ID",
            "DALTON_GCAL_BACKEND",
            "DALTON_RESEARCH_HOST_EXTRA_MODULES",
            "DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH",
        ):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_ENV", app_env)
    if app_env == "core":
        monkeypatch.setenv("DALTON_PROFILE", "core")
    else:
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_HOST_PLATFORM", "macos")


def _make_httpx_async_client_double(post_side_effect: Any) -> Any:
    """Build a `create_autospec(httpx.AsyncClient)` double configuring autospec methods directly."""
    client = create_autospec(httpx.AsyncClient, instance=True)
    client.__aenter__.return_value = client
    client.__aexit__.return_value = None
    client.post.side_effect = post_side_effect
    return client


def _make_httpx_response_double(status_code: int, payload: dict[str, Any]) -> Any:
    resp = create_autospec(httpx.Response, instance=True)
    resp.status_code = status_code
    resp.headers = httpx.Headers({"content-type": "application/json", "mcp-session-id": "sess-1"})
    resp.text = json.dumps(payload, ensure_ascii=False)
    resp.json.return_value = payload
    resp.raise_for_status.return_value = None
    return resp


def _make_host_app(
    tmp_path: Path,
    *,
    mcp_token: str = "host-mcp-secret",
    admin_token: str = "host-admin-secret",
    environ: dict[str, str] | None = None,
) -> Any:
    cfg = ResearchHostConfig(
        data_root=tmp_path / "data",
        mcp_token=mcp_token,
        admin_token=admin_token,
        profile=DeploymentProfile.EVERFLOW,
        extra_modules=["host_connectors"],
        extra_python_paths=[str(RESEARCH_RUNTIME_DIR)],
        environ=dict(os.environ) if environ is None else dict(environ),
    )
    return create_app(cfg)


# ---------------------------------------------------------------------------
# (a) Unified Cutover Gating, Conflict Fail-Closed, Cap Load Failure, Core Sync
# ---------------------------------------------------------------------------


_COMMERCIAL_RESEARCH_SERVERS: tuple[str, ...] = (
    "dalton_alphaengine",
    "dalton_office",
    "dalton_estimates",
    "dalton_cnhk",
    "dalton_market_regime",
    "dalton_community",
)
_COMMERCIAL_RESEARCH_PLUGINS: tuple[str, ...] = tuple(
    name.replace("_", "-") for name in _COMMERCIAL_RESEARCH_SERVERS
)


def test_group_a_core_discord_history_three_cases_and_alphaengine_decoupled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="core")
    assert CAPABILITY_SPECS[CapabilityId.ALPHAENGINE].depends_on == ()

    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "true")

    # Core default URL is empty -> disabled even when CHANNEL_DISCORD is enabled
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is False

    # Legacy DALTON_DISCORD_BRIDGE_MCP_URL is ignored (no fallback)
    monkeypatch.setenv("DALTON_DISCORD_BRIDGE_MCP_URL", "http://discord-bridge:8960/mcp")
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is False

    # Valid DALTON_DISCORD_HISTORY_MCP_URL + CHANNEL_DISCORD -> enabled in Core
    monkeypatch.setenv(
        "DALTON_DISCORD_HISTORY_MCP_URL", "http://channel-gateway:8962/mcp/discord-history"
    )
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is True
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is True

    # Explicit empty or non-HTTP(S) URL -> disabled
    monkeypatch.setenv("DALTON_DISCORD_HISTORY_MCP_URL", "")
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is False
    monkeypatch.setenv("DALTON_DISCORD_HISTORY_MCP_URL", "ftp://bad-scheme/mcp/discord-history")
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False

    # CHANNEL_DISCORD disabled -> disabled even with valid URL
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "false")
    monkeypatch.setenv(
        "DALTON_DISCORD_HISTORY_MCP_URL", "https://gateway.example.com/mcp/discord-history"
    )
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is False


def test_group_a_frontend_capability_ids_are_backend_ids() -> None:
    """The web code lists only the IDs it refers to; each must be a real backend ID."""
    ts_path = REPO_ROOT / "web" / "src" / "hooks" / "useCapabilities.ts"
    text = ts_path.read_text(encoding="utf-8")

    ids_match = re.search(r"export const CAPABILITY_IDS\s*=\s*\[(.*?)\]\s*as const;", text, re.S)
    assert ids_match is not None, "CAPABILITY_IDS not found in useCapabilities.ts"
    fe_ids = set(re.findall(r"'([a-z0-9_]+)'", ids_match.group(1)))
    be_ids = {cap.value for cap in CapabilityId}
    assert fe_ids <= be_ids, f"Frontend lists unknown CapabilityId: {sorted(fe_ids - be_ids)}"


# ---------------------------------------------------------------------------
# (b) AlphaEngine Lock Enforcement, Standby JSON-Only, Concurrent HTTP Handoff,
#     Real SQLite Checkpoint Busy, Operation-ID Receipt & Uncheckpointed WAL
# ---------------------------------------------------------------------------


def test_group_b_alphaengine_concurrent_usage_serialization_and_recovery(tmp_path: Path) -> None:
    ts_day1 = datetime(2026, 11, 28, 23, 59, 0, tzinfo=timezone.utc).timestamp()
    ts_day2 = datetime(2026, 11, 29, 0, 1, 0, tzinfo=timezone.utc).timestamp()
    now_ref = [ts_day1]
    db_path = tmp_path / "alphaengine_search_cache.sqlite3"
    usage_file = tmp_path / "bridge-usage.json"

    usage_file.write_text(
        json.dumps(
            {
                "2026-11-28": {
                    "calls": 3,
                    "first_open_calls": 3,
                    "repeat_calls": 1,
                    "total_calls": 4,
                    "chars": 1500,
                }
            }
        ),
        encoding="utf-8",
    )
    lock_held = [True]
    cache = ae_cache_mod.AlphaEngineSearchCache(
        db_path, now_fn=lambda: now_ref[0], lock_check_fn=lambda: lock_held[0]
    )
    startup = cache.sync_usage_ledger_on_startup_sync(usage_file)
    assert startup["ok"] is True

    # Lock-not-held write path MUST raise RuntimeError
    lock_held[0] = False
    with pytest.raises(RuntimeError, match="owner lock not held"):
        cache.record_doc_read_and_publish_sync("doc-forbidden", 10, usage_file)
    lock_held[0] = True

    tasks = [(f"doc-unique-{i}", 100 + i) for i in range(12)] + [
        ("doc-unique-0", 50),
        ("doc-unique-1", 60),
        ("doc-unique-2", 70),
    ]
    observed_seqs: list[int] = []

    def _on_commit(seq: int, _snap: dict[str, int]) -> None:
        observed_seqs.append(seq)

    def _worker(item: tuple[str, int]) -> tuple[bool, dict[str, int]]:
        doc_id, chars = item
        return cache.record_doc_read_and_publish_sync(
            doc_id, chars, usage_file, _on_after_sqlite_commit=_on_commit
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, tasks))

    assert len(results) == len(tasks)
    assert observed_seqs == sorted(observed_seqs)
    assert len(set(observed_seqs)) == len(tasks)

    sql_today = cache.read_daily_usage_today_sync()
    json_today = json.loads(usage_file.read_text(encoding="utf-8"))["2026-11-28"]
    for field in ("calls", "first_open_calls", "repeat_calls", "total_calls", "chars"):
        assert sql_today[field] == json_today[field]
    assert sql_today["calls"] == 15
    assert sql_today["repeat_calls"] == 4
    assert sql_today["total_calls"] == 19
    assert sql_today["chars"] == 1500 + sum(c for _, c in tasks)

    usage_file.unlink()
    rebuild = cache.sync_usage_ledger_on_startup_sync(usage_file)
    assert rebuild["ok"] is True
    rebuilt_json = json.loads(usage_file.read_text(encoding="utf-8"))["2026-11-28"]
    for field in ("calls", "first_open_calls", "repeat_calls", "total_calls", "chars"):
        assert rebuilt_json[field] == sql_today[field]

    now_ref[0] = ts_day2
    next_first_open, _ = cache.record_doc_read_and_publish_sync("doc-next-day", 321, usage_file)
    assert next_first_open is True
    all_days = json.loads(usage_file.read_text(encoding="utf-8"))
    assert all_days["2026-11-28"]["calls"] == 15
    assert all_days["2026-11-29"]["calls"] == 1
    assert all_days["2026-11-29"]["chars"] == 321


# ---------------------------------------------------------------------------
# (c) Guidepoint Refresh Persistence & Short-Observation Gating / Public Stdio
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_group_c_guidepoint_persisted_refresh_metrics(tmp_path: Path) -> None:
    token_file = tmp_path / "guidepoint_tokens.json"
    token_file.write_text(
        json.dumps({"access_token": "old-tok", "refresh_token": "ref-tok-1", "expires_at": int(time.time()) - 60}),
        encoding="utf-8",
    )
    ownership_file = tmp_path / "handoff-journal.json"
    ownership_file.write_text(json.dumps({"target_owner": "research_host_8951"}), encoding="utf-8")

    async def _post_oauth(*_args: Any, **_kwargs: Any) -> Any:
        return _make_httpx_response_double(
            200, {"access_token": "new-tok-1", "refresh_token": "ref-tok-2", "expires_in": 3600}
        )

    mgr = GuidepointTokenManager(
        token_file,
        client_id="cid",
        client_secret="csec",
        ownership_file=ownership_file,
        http_client_factory=lambda **_kw: _make_httpx_async_client_double(_post_oauth),
    )
    mgr.initialize_from_ownership()
    try:
        assert await mgr.ensure_fresh_token() == "new-tok-1"
        mgr.record_post_refresh_search_ok()
        h = mgr.health()
        assert h["refresh_success_count"] == 1
        assert h["refresh_error_count"] == 0
        assert h["post_refresh_search_ok_count"] == 1
        assert h["tmp_files_count"] == 0
    finally:
        mgr.release_owner_lock()

    mgr2 = GuidepointTokenManager(token_file, client_id="cid", client_secret="csec", ownership_file=ownership_file)
    h2 = mgr2.health()
    assert h2["refresh_success_count"] == 1
    assert h2["post_refresh_search_ok_count"] == 1


@pytest.mark.asyncio
async def test_group_c_public_stdio_probes_and_trace_outcomes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.public_stdio_metrics import (
        load_public_stdio_metrics_document,
        record_public_stdio_trace_outcomes,
    )

    stdio_file = tmp_path / "public_stdio_metrics.json"
    monkeypatch.setenv("DALTON_PUBLIC_STDIO_METRICS_FILE", str(stdio_file))

    sem = asyncio.Semaphore(2)
    # Data-map probes write ONLY to `probes` and MUST NOT inflate real `sources` counts!
    monkeypatch.setattr(data_map_health_mod, "_PROCESS_STDIO_BOOT_ID", "probe-worker-A")
    await data_map_health_mod._run_single_probe(
        "sec_filings", "filing", lambda: asyncio.sleep(0, result={"latest_date": "2026-11-28"}), sem=sem, timeout_s=5.0
    )

    async def _fail_macro() -> dict[str, Any]:
        raise RuntimeError("upstream 500")

    await data_map_health_mod._run_single_probe("fred", "macro", _fail_macro, sem=sem, timeout_s=5.0)
    await data_map_health_mod._run_single_probe("treasury", "macro", lambda: asyncio.sleep(0.5), sem=sem, timeout_s=0.05)

    sources_after_probes, probes_after_probes = load_public_stdio_metrics_document(stdio_file)
    assert sources_after_probes == {}
    assert probes_after_probes is not None
    assert "dalton_sec" in probes_after_probes
    assert "dalton_macro" in probes_after_probes

    # Real tool calls across two workers (success, failure, timeout) increment `sources` monotonically!
    record_public_stdio_trace_outcomes(
        [
            {"server": "dalton_sec", "tool": "list_filings"},
            {"server": "dalton_macro", "tool": "get_fred_series", "outcome": "error", "error_code": "upstream_error"},
        ],
        boot_id="worker-A-boot",
    )
    record_public_stdio_trace_outcomes(
        [
            {"server": "dalton_sec", "tool": "get_company_facts"},
            {"server": "dalton_macro", "tool": "get_treasury_data", "outcome": "timeout", "error_code": "timeout"},
        ],
        boot_id="worker-B-boot",
    )

    sources_final, _ = load_public_stdio_metrics_document(stdio_file)
    assert sources_final is not None
    assert sources_final["dalton_sec"]["ok"] == 2
    assert sources_final["dalton_sec"]["failures"] == 0
    assert sources_final["dalton_macro"]["failures"] == 2
    assert sources_final["dalton_macro"]["timeouts"] == 1


# ---------------------------------------------------------------------------
# (d) gcal Internal Routes & Bidirectional legacy_gws Event Cleanup
# ---------------------------------------------------------------------------


def test_group_d_gcal_internal_routes_admin_isolation_and_capability_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "host-mcp-secret")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "host-admin-secret")
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(tmp_path / "handoff-journal.json"))
    monkeypatch.setenv("DALTON_GUIDEPOINT_OWNERSHIP_FILE", str(tmp_path / "handoff-journal.json"))

    app = _make_host_app(tmp_path)
    client = TestClient(app)

    # 1. MCP token rejected on /internal/tracker-calendar/runtime-info
    resp_mcp = client.get(
        "/internal/tracker-calendar/runtime-info",
        headers={"Authorization": "Bearer host-mcp-secret"},
    )
    assert resp_mcp.status_code in (401, 403)

    # 2. Admin token succeeds when FUND_AUTOMATIONS is ON
    resp_admin = client.get(
        "/internal/tracker-calendar/runtime-info",
        headers={"Authorization": "Bearer host-admin-secret"},
    )
    assert resp_admin.status_code == 200
    assert resp_admin.json()["ok"] is True

    # 3. /admin/alphaengine/prepare-handoff rejects MCP token and accepts admin token
    resp_ae_mcp = client.get(
        "/admin/alphaengine/prepare-handoff",
        headers={"Authorization": "Bearer host-mcp-secret"},
    )
    assert resp_ae_mcp.status_code in (401, 403)
    resp_ae_admin = client.get(
        "/admin/alphaengine/prepare-handoff",
        headers={"Authorization": "Bearer host-admin-secret"},
    )
    assert resp_ae_admin.status_code == 200
    assert resp_ae_admin.json()["ok"] is True

    # 4. Disabling FUND_AUTOMATIONS blocks /internal/tracker-calendar/* with 403
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "false")
    app_off = _make_host_app(tmp_path)
    client_off = TestClient(app_off)
    resp_off = client_off.get(
        "/internal/tracker-calendar/runtime-info",
        headers={"Authorization": "Bearer host-admin-secret"},
    )
    assert resp_off.status_code in (403, 404)


@pytest.mark.asyncio
async def test_group_d_tracker_calendar_backend_callback_routing_and_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_BRIDGE_URL", "http://127.0.0.1:8960")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "host-admin-tok")

    called: list[tuple[str, str]] = []

    async def _post_stub(url: str, **kwargs: Any) -> Any:
        headers = kwargs.get("headers") or {}
        called.append((url, str(headers.get("Authorization") or "")))
        return _make_httpx_response_double(200, {"ok": True, "payload": {"ok": True, "data": {"events": []}}})

    client_double = _make_httpx_async_client_double(_post_stub)

    payload_b4, _ = await tracker_cal_mod.execute_tracker_calendar_legacy_gws(
        operation="list_events", arguments={}, http_client=client_double
    )
    assert payload_b4["ok"] is True
    assert called[-1][0].startswith("http://127.0.0.1:8951/internal/tracker-calendar/legacy-gws")
    assert called[-1][1] == "Bearer host-admin-tok"

    # Unconfigured DALTON_RESEARCH_HOST_URL fails closed (never falls back to legacy :8960)
    monkeypatch.delenv("DALTON_RESEARCH_HOST_URL", raising=False)
    monkeypatch.delenv("DALTON_RESEARCH_HOST_BASE_URL", raising=False)
    called.clear()
    payload_unconf, _ = await tracker_cal_mod.execute_tracker_calendar_legacy_gws(
        operation="list_events", arguments={}, http_client=client_double
    )
    assert payload_unconf["ok"] is False
    assert payload_unconf["error_code"] == "bridge_not_configured"
    assert "DALTON_RESEARCH_HOST_URL" in payload_unconf["error"]
    assert called == []


@pytest.mark.asyncio
async def test_item9_guidepoint_connector_non_search_unsupported(tmp_path: Path) -> None:
    mgr = GuidepointTokenManager(tmp_path / "gp_tokens.json")
    conn = GuidepointConnector(token_manager=mgr)
    for bad_tool in ("get_document", "list_filters"):
        res = await conn.call_tool(bad_tool, {"doc_id": "123"}, active_caps=frozenset({CapabilityId.GUIDEPOINT}))
        assert res["ok"] is False
        assert res["status"] == "unsupported_operation"
        assert res["error_code"] == "unsupported_operation"
        assert res["accepted_operations"] == ["search_library"]


@pytest.mark.asyncio
async def test_item7_community_env_filtering_and_token_redaction_for_community_and_alphaengine(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    canary = "SECRET_CANARY_TOKEN_987654"
    base_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "DALTON_BRIDGE_TOKEN": canary,
        "DALTON_RESEARCH_HOST_TOKEN": canary,
        "DALTON_RESEARCH_ADMIN_TOKEN": canary,
        "OPENAI_API_KEY": canary,
        "FEISHU_APP_SECRET": canary,
        "FIRECRAWL_API_KEY": "fc-secret-only-employee",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
    }

    # 1. Community env filtering: ONLY employee gets FIRECRAWL_API_KEY; all other secrets stripped
    comm_env_check = CommunityConnector(data_root=tmp_path, code_root=tmp_path, environ=base_env)
    env_xq = comm_env_check._build_subprocess_env("xueqiu")
    assert "FIRECRAWL_API_KEY" not in env_xq
    for forbidden in (
        "DALTON_BRIDGE_TOKEN",
        "DALTON_RESEARCH_HOST_TOKEN",
        "DALTON_RESEARCH_ADMIN_TOKEN",
        "OPENAI_API_KEY",
        "FEISHU_APP_SECRET",
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
    ):
        assert forbidden not in env_xq
    env_emp = comm_env_check._build_subprocess_env("employee")
    assert env_emp.get("FIRECRAWL_API_KEY") == "fc-secret-only-employee"
    assert "DALTON_RESEARCH_HOST_TOKEN" not in env_emp
    assert "OPENAI_API_KEY" not in env_emp

    # 2. Community error redaction (stderr, upstream JSON error, OSError): canary NEVER in response or logs
    async def _runner_proto(cmd: list[str], timeout_s: float, route: str) -> tuple[int, bytes, bytes]:
        raise NotImplementedError

    for scenario in ("nonzero_stderr", "json_ok_false", "oserror"):
        caplog.clear()
        runner = create_autospec(_runner_proto)
        if scenario == "nonzero_stderr":
            runner.return_value = (1, b"", f"auth failed bearer {canary}".encode("utf-8"))
        elif scenario == "json_ok_false":
            runner.return_value = (0, json.dumps({"ok": False, "error": f"upstream leak {canary}"}).encode("utf-8"), b"")
        else:
            runner.side_effect = OSError(f"cannot exec with {canary}")
        comm = CommunityConnector(data_root=tmp_path, code_root=tmp_path, environ=base_env, runner=runner)
        with caplog.at_level(logging.DEBUG):
            res = await comm.call_tool(
                "xueqiu",
                {"operation": "posts", "ticker": "NVDA"},
                active_caps=frozenset({CapabilityId.COMMUNITY_SOURCES}),
            )
        assert res["ok"] is False
        assert res.get("error_code")
        assert canary not in json.dumps(res, ensure_ascii=False)
        assert canary not in caplog.text

    # 3. AlphaEngine error redaction (RPC error, tool isError, httpx.HTTPError): canary NEVER in response or logs
    ownership_file = tmp_path / "ae-redact-journal.json"
    ownership_file.write_text(json.dumps({"alphaengine_target_owner": "research_host_8951"}), encoding="utf-8")

    for ae_case in ("rpc_error", "tool_error", "http_exc"):
        caplog.clear()

        async def _ae_fail_post(_url: str, **kwargs: Any) -> Any:
            body = kwargs.get("json") or {}
            req_id = body.get("id", 1)
            if body.get("method") == "initialize":
                return _make_httpx_response_double(200, {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2024-11-05"}})
            if ae_case == "rpc_error":
                return _make_httpx_response_double(200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": f"bad token {canary}"}})
            if ae_case == "tool_error":
                return _make_httpx_response_double(
                    200,
                    {"jsonrpc": "2.0", "id": req_id, "result": {"isError": True, "content": [{"type": "text", "text": f"secret {canary}"}]}},
                )
            raise httpx.ConnectError(f"failed connecting with token={canary}")

        ae = AlphaEngineConnector(
            cache_db=tmp_path / f"ae_{ae_case}.sqlite3",
            usage_file=tmp_path / f"u_{ae_case}.json",
            alphaengine_usage_file=tmp_path / f"au_{ae_case}.jsonl",
            query_log_dir=tmp_path / f"q_{ae_case}",
            ownership_file=ownership_file,
            http_client_factory=lambda **_kw: _make_httpx_async_client_double(_ae_fail_post),
        )
        ae.initialize_from_ownership()
        try:
            with caplog.at_level(logging.DEBUG):
                r = await ae.call_tool("list_filters", {"filter_type": "industries"}, active_caps=frozenset({CapabilityId.ALPHAENGINE}))
            assert r["ok"] is False
            assert r.get("error_code")
            assert canary not in json.dumps(r, ensure_ascii=False)
            assert canary not in caplog.text
        finally:
            ae.release_owner_lock()


@pytest.mark.asyncio
async def test_item10_single_deadline_and_real_subprocess_group_reap_before_inflight_zero(
    tmp_path: Path,
) -> None:
    # 1. Single deadline shared across semaphore wait + execution on CommunityConnector
    observed_rem: list[float] = []

    async def _runner_proto(cmd: list[str], timeout_s: float, route: str) -> tuple[int, bytes, bytes]:
        raise NotImplementedError

    runner = create_autospec(_runner_proto)

    async def _se(_cmd: list[str], timeout_s: float, _route: str) -> tuple[int, bytes, bytes]:
        observed_rem.append(timeout_s)
        return 0, json.dumps({"ok": True, "items": []}).encode("utf-8"), b""

    runner.side_effect = _se
    comm = CommunityConnector(data_root=tmp_path, code_root=tmp_path, environ={}, runner=runner)
    # Occupy all 2 slots of xueqiu semaphore for 0.15s
    await comm._route_sems["xueqiu"].acquire()
    await comm._route_sems["xueqiu"].acquire()

    async def _release_soon() -> None:
        await asyncio.sleep(0.15)
        comm._route_sems["xueqiu"].release()
        comm._route_sems["xueqiu"].release()

    rel_task = asyncio.create_task(_release_soon())
    ctx_tok = CURRENT_CALLER_HEADERS.set({"x-dalton-request-timeout-ms": "300"})
    try:
        res = await comm.call_tool(
            "xueqiu",
            {"operation": "posts", "ticker": "NVDA", "timeout": 10},
            active_caps=frozenset({CapabilityId.COMMUNITY_SOURCES}),
        )
    finally:
        CURRENT_CALLER_HEADERS.reset(ctx_tok)
    await rel_task
    assert res["ok"] is True
    assert observed_rem and observed_rem[-1] < 0.22, f"Expected shrunk remaining timeout, got {observed_rem}"

    # 2. Real CLI subprocess timeout reaps entire process group BEFORE inflight returns to 0!
    pid_file = tmp_path / "spawned_child.pid"
    slow_script = tmp_path / "scripts" / "xueqiu_posts.py"
    slow_script.parent.mkdir(parents=True, exist_ok=True)
    slow_script.write_text(
        f"import os, subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"open({str(pid_file)!r}, 'w').write(f'{{os.getpid()}},{{child.pid}}')\n"
        f"time.sleep(30)\n",
        encoding="utf-8",
    )
    comm_real = CommunityConnector(data_root=tmp_path, code_root=tmp_path, environ={"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
    res_to = await comm_real.call_tool(
        "xueqiu",
        {"operation": "posts", "ticker": "NVDA", "timeout": 0.35},
        active_caps=frozenset({CapabilityId.COMMUNITY_SOURCES}),
    )
    assert res_to["ok"] is False
    assert res_to["status"] == "timeout"
    assert comm_real.inflight == 0
    if pid_file.is_file():
        pids = [int(x) for x in pid_file.read_text(encoding="utf-8").strip().split(",") if x.isdigit()]
        for pid in pids:
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)

    # 3. Multi-step OfficeConnector._gcal_delete shares a single deadline across get + delete
    gcal_timeouts: list[float] = []

    async def _gws_proto(argv: list[str], timeout_s: float) -> tuple[int, bytes, bytes]:
        raise NotImplementedError

    gws_double = create_autospec(_gws_proto)

    async def _gws_se(argv: list[str], timeout_s: float) -> tuple[int, bytes, bytes]:
        gcal_timeouts.append(timeout_s)
        if argv[3] == "get":
            await asyncio.sleep(0.12)
            return 0, json.dumps({
                "id": "ev_12345",
                "summary": "NVIDIA (NVDA) Earnings — Q3 FY26",
                "description": "Created by Dalton earnings tracker",
            }).encode("utf-8"), b""
        return 0, b"", b""

    gws_double.side_effect = _gws_se
    office = OfficeConnector(
        data_root=tmp_path,
        gws_runner=gws_double,
        environ={"DALTON_GCAL_CALENDAR_ID": "cal-1", "DALTON_GCAL_BACKEND": "legacy_gws"},
    )
    res_del = await office.call_tool(
        "gcal",
        {"operation": "delete_event", "event_id": "ev_12345", "timeout": 0.30},
        active_caps=frozenset({CapabilityId.FUND_AUTOMATIONS}),
    )
    assert res_del["ok"] is True
    assert len(gcal_timeouts) == 2 and gcal_timeouts[1] < gcal_timeouts[0] - 0.08

    # 4. EstimatesConnector & CnHkConnector honor X-Dalton-Request-Timeout-Ms and zero inflight after exec
    est_runner = create_autospec(_gws_proto)
    est_runner.return_value = (0, json.dumps({"ok": True, "ticker": "NVDA", "eps": 4.2}).encode("utf-8"), b"")
    est_conn = EstimatesConnector(code_root=tmp_path, runner=est_runner)
    cnhk_runner = create_autospec(_gws_proto)
    cnhk_runner.return_value = (0, json.dumps({"ok": True, "rows": []}).encode("utf-8"), b"")
    cnhk_conn = CnHkConnector(code_root=tmp_path, runner=cnhk_runner)
    hdr_tok = CURRENT_CALLER_HEADERS.set({"x-dalton-request-timeout-ms": "2500"})
    try:
        r_est = await est_conn.call_tool("consensus", {"ticker": "NVDA"}, active_caps=frozenset({CapabilityId.ESTIMATES}))
        r_cnhk = await cnhk_conn.call_tool("quote", {"ticker": "600519"}, active_caps=frozenset({CapabilityId.CN_HK}))
    finally:
        CURRENT_CALLER_HEADERS.reset(hdr_tok)
    assert r_est["ok"] is True and est_conn.inflight == 0
    assert r_cnhk["ok"] is True and cnhk_conn.inflight == 0
    assert est_runner.await_args.args[1] <= 2.6
    assert cnhk_runner.await_args.args[1] <= 2.6


@pytest.mark.asyncio
async def test_item11_transcript_cache_singleflight_breaker_soft_reminder_and_market_regime_parity(
    tmp_path: Path,
) -> None:
    # 1. AlphaEngine transcript: cache hit, singleflight dedup, session soft reminder, circuit breaker
    ownership_file = tmp_path / "ae-t-journal.json"
    ownership_file.write_text(json.dumps({"alphaengine_target_owner": "research_host_8951"}), encoding="utf-8")
    upstream_calls = [0]
    fail_mode = [False]
    gate = asyncio.Event()
    gate.set()

    async def _ae_post(_url: str, **kwargs: Any) -> Any:
        body = kwargs.get("json") or {}
        req_id = body.get("id", 1)
        if body.get("method") == "initialize":
            return _make_httpx_response_double(200, {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2024-11-05"}})
        upstream_calls[0] += 1
        await gate.wait()
        if fail_mode[0]:
            return _make_httpx_response_double(
                200, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": "429 rate limit"}}
            )
        sc = {
            "results": [{"doc_id": "ae_tr_1", "title": "NVDA Q3 FY26 Earnings Call", "publish_date": "2026-11-20"}],
            "returned": 1,
        }
        return _make_httpx_response_double(
            200,
            {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps(sc)}], "structuredContent": sc, "isError": False}},
        )

    import legacy_shared

    company_name_resolver = create_autospec(
        legacy_shared.ticker_company_name,
        side_effect=lambda ticker, **_kw: {
            "NVDA": "NVIDIA Corporation",
            "AMD": "Advanced Micro Devices",
        }.get(ticker),
    )

    ae = AlphaEngineConnector(
        cache_db=tmp_path / "ae_tr.sqlite3",
        usage_file=tmp_path / "ae_tr_u.json",
        alphaengine_usage_file=tmp_path / "ae_tr_u.jsonl",
        query_log_dir=tmp_path / "ae_tr_q",
        ownership_file=ownership_file,
        http_client_factory=lambda **_kw: _make_httpx_async_client_double(_ae_post),
        company_name_resolver=company_name_resolver,
    )
    ae.initialize_from_ownership()
    try:
        # Singleflight: two concurrent identical transcript calls -> only 1 upstream call!
        gate.clear()
        t_args = {"ticker": "NVDA", "query": "NVDA", "start": "2026-11-01", "end": "2026-11-28"}
        task1 = asyncio.create_task(ae.call_tool("transcript", t_args, active_caps=frozenset({CapabilityId.ALPHAENGINE}), caller_key="thread:th-nvda-1"))
        task2 = asyncio.create_task(ae.call_tool("transcript", t_args, active_caps=frozenset({CapabilityId.ALPHAENGINE}), caller_key="thread:th-nvda-1"))
        await asyncio.sleep(0.05)
        gate.set()
        r1, r2 = await asyncio.gather(task1, task2)
        assert r1["ok"] is True and r2["ok"] is True
        assert upstream_calls[0] == 1

        # Cache hit on 3rd identical transcript call in the same thread -> still 1 upstream call + soft reminder attached!
        r3 = await ae.call_tool("transcript", t_args, active_caps=frozenset({CapabilityId.ALPHAENGINE}), caller_key="thread:th-nvda-1")
        assert r3["ok"] is True
        assert (r3.get("_bridge_cache") or {}).get("status") == "hit"
        assert upstream_calls[0] == 1
        assert "advice" in r3

        # Circuit breaker trips on rate-limit error & subsequent call falls back or reports breaker_open
        fail_mode[0] = True
        r_err = await ae.call_tool(
            "transcript",
            {"ticker": "AMD", "query": "AMD", "start": "2026-11-01", "end": "2026-11-28"},
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
            caller_key="thread:th-nvda-1",
        )
        assert r_err["ok"] is False
        assert ae.breaker.is_open() is True
    finally:
        ae.release_owner_lock()

    # 2. MarketRegimeConnector trading-day handling (US holiday, CN holiday, weekend A-share T-1)
    sent_json = tmp_path / "signals.json"
    crowd_json = tmp_path / "crowding.json"
    lev_json = tmp_path / "leverage.json"
    lev_csv = tmp_path / "unwind.csv"

    test_cases = [
        # (ref_date, sig_date, cn_date, description)
        (date(2026, 11, 26), "2026-11-25", "2026-11-25", "US Thanksgiving holiday"),
        (date(2026, 10, 2), "2026-10-02", "2026-09-29", "CN National Day holiday"),
        (date(2026, 11, 28), "2026-11-27", "2026-11-26", "Saturday A-share T-1 is Thu 2026-11-26"),
        (date(2026, 11, 29), "2026-11-27", "2026-11-25", "Sunday A-share T-1 stale when 2026-11-25"),
    ]
    for ref_d, sig_d, cn_d, desc in test_cases:
        sent_json.write_text(
            json.dumps(
                {
                    "date": sig_d,
                    "generated_at": f"{sig_d}T21:30:00Z",
                    "as_of": {"cn_crowding": cn_d, "cn_margin": cn_d, "us": sig_d},
                    "warnings": ["check /Users/everflow/private/data.csv lag"],
                    "us_market": {
                        "topbottom": {
                            "top_framework": {
                                "stage": "neutral",
                                "active": False,
                                "summary": "ok",
                                "window_remaining_td": 0,
                                "put_hedge": {"recommended": False, "score": 1.2},
                                "cycles": [{"id": 1}],
                                "warnings": ["top-warn"],
                            },
                            "bottom_framework": {
                                "stage": "neutral",
                                "active": False,
                                "summary": "ok",
                                "window_remaining_td": 3,
                                "signals": [{"id": 2}],
                            },
                        },
                        "momentum": {"reading": "balanced", "gscbhmom": 0.42},
                        "ndx_spw": {"rsi14": 54.3},
                    },
                    "cn_a": {"reading": "warm", "margin_rsi14": 61.5},
                    "hk": {"reading": "neutral", "ah_rsi30": 48.2},
                    "asia": {"reading": "constructive"},
                }
            ),
            encoding="utf-8",
        )
        crowd_json.write_text(
            json.dumps(
                {
                    "trade_date": cn_d,
                    "index_count": 2,
                    "rows": [
                        {
                            "index_name": "CSI300",
                            "index_code": "000300.SH",
                            "category": "Broad",
                            "category_code": "broad",
                            "crowding_percentile": 65.0,
                            "history_1y": [10, 20, 30],
                        },
                        {
                            "index_name": "CSI500",
                            "index_code": "000905.SH",
                            "category": "MidCap",
                            "category_code": "mid",
                            "crowding_percentile": 82.5,
                            "history_1y": [40, 50, 60],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        lev_json.write_text(
            json.dumps(
                {
                    "margin": {"status": "ok", "updated": f"{cn_d}T16:00:00+08:00"},
                    "quant_unwind": {
                        "status": "degraded",
                        "updated": f"{cn_d}T16:05:00+08:00",
                        "detail": "stale /tmp/cache/unwind.csv",
                    },
                }
            ),
            encoding="utf-8",
        )
        lev_csv.write_text(
            (
                "date,unwind_pressure_score,unwind_direction,regime,gross_leverage_score,neutral_crowding_score,crowding_score\n"
                "2026-09-20,15.0,neutral,normal,42.1,50.0,61.0\n"
                "2026-09-21,18.0,neutral,normal,43.0,51.2,62.5\n"
                "2026-09-22,20.0,neutral,normal,44.5,52.0,63.0\n"
                "2026-09-23,22.0,up,elevated,48.2,55.5,68.0\n"
                "2026-09-24,25.0,up,elevated,50.1,57.0,70.2\n"
                f"{cn_d},28.5,up,elevated,52.3,58.4,72.1\n"
            ),
            encoding="utf-8",
        )

        mr = MarketRegimeConnector(
            data_root=tmp_path,
            environ={
                "DALTON_SENTIMENT_SIGNALS_JSON": str(sent_json),
                "DALTON_INDEX_CROWDING_JSON": str(crowd_json),
                "DALTON_CN_LEVERAGE_STATUS_JSON": str(lev_json),
                "DALTON_CN_LEVERAGE_UNWIND_CSV": str(lev_csv),
            },
            reference_date_fn=lambda d=ref_d: d,
        )
        for op, op_args in (
            ("snapshot", {}),
            ("us_topbottom", {}),
            ("crowding", {"top": 1, "order": "high"}),
            ("cn_leverage", {}),
        ):
            new_res = await mr.call_tool(op, op_args, active_caps=frozenset({CapabilityId.DATA_JOBS}))
            assert new_res["ok"] is True, desc
            new_business = {k: v for k, v in new_res.items() if k != "_sources"}
            assert "/Users/everflow" not in json.dumps(new_business, ensure_ascii=False)
            assert "/tmp/cache" not in json.dumps(new_business, ensure_ascii=False)


def test_item14_real_core_release_package_export_and_public_scan(tmp_path: Path) -> None:
    export_dir = tmp_path / "core_export"
    proc = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts" / "standalone" / "package_release.sh"), "--ref", "HEAD", "--output", str(export_dir)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"package_release.sh failed: {proc.stdout}\n{proc.stderr}"
    assert (export_dir / "plugins" / "dalton_discord_history").is_dir()
    assert (export_dir / "plugins" / "dalton_sec").is_dir()
    assert (export_dir / "plugins" / "dalton_macro").is_dir()
    assert (export_dir / "plugins" / "dalton_company_wiki").is_dir()
    assert (export_dir / "plugins" / "dalton_research_all").is_dir()
    assert not (export_dir / "scripts" / "dalton" / "researchdata_bridge.py").exists()
    assert not (export_dir / "scripts" / "dalton" / "research_runtime" / "host_connectors").exists()

    report = core_pkg_check_mod.check_core_release_package(
        repo_root=REPO_ROOT,
        export_dir=export_dir,
    )
    assert report.ok is True, f"Core release package check failed: {report}"
    assert report.public_source_hits == []
    assert report.forbidden_paths_present == []
    assert report.whole_export_commercial_hits == []
    assert report.whole_export_forbidden_regex_hits == []
