"""Batch 4 Step 2 acceptance & prerequisite regression test suite.

Covers:
1. Everflow (dedicated connectors) vs Core (public fallback) behavior across:
   - `connector_transport.py` (dedicated servers, fail-closed when missing)
   - `alphaengine_earnings_ai_scan.py` endpoint resolution & envelope unwrapping
   - `wiki_ingest.py`, `tmeet_minutes.py`, `cn_price_fallback.py`
   - `content_assembly.py` (skills, `dalton-evidence.md`, JS workflows incl. `modeling_stages.js`)
   - Built-in MCP server capability gating (`is_mcp_server_enabled_by_capability`)
2. Tiered `call_timeout_s` in `agent_config.dalton.yaml`, data map (`sources.yaml` incl. `tmeet`,
   `builder.py`, `health.py`), `cnhk.py` probe, and `tool_guide.md.j2` + `loader.py`.
3. Prereq Item 3 (`public_stdio_metrics.py` & `export_ops_status.py` missing `first_sample_at`).
4. Prereq Item 4 (`export_ops_status.py` `PermissionError` on stdio zero-baseline init).
5. Prereq Item 5 (`data_gateway.py` `http.client.IncompleteRead` on truncated HTTP error body).
"""

from __future__ import annotations

import asyncio
import http.client
import importlib.util
import io
import json
import re
import sys
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DALTON = REPO_ROOT / "scripts" / "dalton"
RESEARCH_RUNTIME_SCRIPTS = SCRIPTS_DALTON / "research_runtime" / "scripts"

for _p in (str(SCRIPTS_DALTON), str(RESEARCH_RUNTIME_SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from src.dalton import capabilities as cap_mod
from src.dalton import content_assembly as ca_mod
from src.dalton import public_stdio_metrics as psm_mod
from src.dalton.autonomy.probes import cnhk as cnhk_probe
from src.dalton.capabilities import (
    CapabilityId,
    effective_capabilities,
)
from src.dalton.data_map import builder as dm_builder
from src.dalton.data_map import health as dm_health
from harness.agent.prompts.loader import PromptLoader


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _set_profile_env(monkeypatch: pytest.MonkeyPatch, profile: str = "everflow") -> None:
    """Configure environment variables for Everflow or Core profile."""
    for key in (
        "APP_ENV",
        "DALTON_PROFILE",
        "DALTON_HOST_PLATFORM",
        "DALTON_RESEARCH_HOST_URL",
        "DALTON_RESEARCH_HOST_BASE_URL",
        "DALTON_RESEARCH_HOST_TOKEN",
        "DALTON_RESEARCH_ADMIN_TOKEN",
        "DALTON_DISCORD_BRIDGE_MCP_URL",
        "DALTON_DISCORD_HISTORY_MCP_URL",
        "DALTON_EXTRA_PLUGINS_DIR",
    ):
        monkeypatch.delenv(key, raising=False)

    if profile == "core":
        monkeypatch.setenv("APP_ENV", "core")
        monkeypatch.setenv("DALTON_PROFILE", "core")
        return

    if profile != "everflow":
        raise ValueError(f"Unknown profile: {profile}")

    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_HOST_PLATFORM", "macos")
    monkeypatch.setenv(
        "DALTON_EXTRA_PLUGINS_DIR",
        str(SCRIPTS_DALTON / "research_runtime" / "extra_plugins"),
    )
    monkeypatch.setenv("DALTON_RESEARCH_HOST_BASE_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "test-host-token-redacted")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "test-admin-token-redacted")
    monkeypatch.setenv(
        "DALTON_DISCORD_HISTORY_MCP_URL", "http://host.docker.internal:8962/mcp/discord-history"
    )


# ---------------------------------------------------------------------------
# 1. Config timeouts, Data Map (incl. tmeet), cnhk probe, tool_guide.md.j2
# ---------------------------------------------------------------------------


def test_agent_config_dalton_yaml_batch4_tiered_timeouts() -> None:
    """Verify exact tiered `call_timeout_s` values in `agent_config.dalton.yaml` (§6.5)."""
    cfg = yaml.safe_load((REPO_ROOT / "agent_config.dalton.yaml").read_text(encoding="utf-8"))
    servers = {srv["name"]: srv for srv in (cfg.get("mcp") or {}).get("servers") or []}
    expected = {
        "dalton_alphaengine": 625,
        "dalton_office": 205,
        "dalton_estimates": 265,
        "dalton_cnhk": 265,
        "dalton_market_regime": 65,
        "dalton_community": 625,
        "dalton_discord_history": 90,
    }
    assert "researchdata" not in servers
    for srv_name, timeout_s in expected.items():
        assert srv_name in servers, f"Missing MCP server in agent_config.dalton.yaml: {srv_name}"
        assert servers[srv_name].get("call_timeout_s") == timeout_s, (
            f"{srv_name} expected call_timeout_s={timeout_s}, got {servers[srv_name].get('call_timeout_s')}"
        )


def test_sources_yaml_builder_and_health_probe_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Data map includes `tmeet`, maps dedicated Batch 4 servers, and never probes `:8960`."""
    from src.dalton.plugin_loader import load_plugin_index

    plugin_idx = load_plugin_index(
        environ={"DALTON_EXTRA_PLUGINS_DIR": str(REPO_ROOT / "scripts/dalton/research_runtime/extra_plugins")}
    )
    expected_caps = {
        "tmeet": ("fund_automations",),
        "estimates": ("estimates",),
        "cn-hk": ("cn_hk",),
        "market-regime": ("data_jobs",),
        "xueqiu": ("community_sources",),
        "employee": ("community_sources",),
        "last30days": ("community_sources",),
        "x-timeline": ("community_sources",),
    }
    for route_id, caps in expected_caps.items():
        pair = plugin_idx.get_data_map_entry(route_id)
        assert pair is not None, f"Missing PluginIndex data_map entry for {route_id}"
        assert pair[0].capabilities == caps, route_id

    # All routes probe dedicated targets (`research_host` / `dalton_macro` / `dalton_sec`), never legacy `bridge`
    _set_profile_env(monkeypatch, "everflow")
    for route_id in ("alphaengine", "transcript", "tmeet", "estimates", "cn-hk", "market-regime", "xueqiu", "employee", "last30days", "x-timeline"):
        assert dm_health.resolve_route_probe_target(route_id) == "research_host", (
            f"{route_id} must probe research_host"
        )
    ae_pair = plugin_idx.get_data_map_entry("alphaengine")
    assert ae_pair is not None and ae_pair[0].research_connector is not None
    assert ae_pair[0].research_connector.route_id == "alphaengine"
    cnhk_pair = plugin_idx.get_data_map_entry("cn-hk")
    assert cnhk_pair is not None and cnhk_pair[0].research_connector is not None
    assert cnhk_pair[0].research_connector.route_id == "cnhk"
    md_rendered = dm_builder.render_static_data_map_markdown(team_memory_enabled=False)
    assert "`tmeet`" in md_rendered
    assert "dalton_alphaengine" in md_rendered
    assert "dalton_cnhk" in md_rendered
    assert "dalton_market_regime" in md_rendered
    assert "researchdata" not in md_rendered


def test_tool_guide_prompt_renders_everflow_and_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`tool_guide.md.j2` + `loader.py` points market-regime to `dalton_market_regime` in Everflow and omits it in Core."""
    loader = PromptLoader()
    dm_builder.set_turn_data_map(None)

    _set_profile_env(monkeypatch, "everflow")
    p_ef = loader.get_system_prompt(role="analyst")
    assert "dalton_market_regime.snapshot()" in p_ef
    assert 'macro(route="market-regime", operation="snapshot")' not in p_ef
    assert "提供卖方、专家、管理层原话和内部笔记" in p_ef
    assert "提供已启用的研究资料与内部知识库" not in p_ef

    _set_profile_env(monkeypatch, "core")
    p_core = loader.get_system_prompt(role="analyst")
    assert "dalton_market_regime" not in p_core
    assert "researchdata" not in p_core
    assert "提供已启用的研究资料与内部知识库" in p_core
    assert "提供卖方、专家、管理层原话和内部笔记" not in p_core


@pytest.mark.asyncio
async def test_cnhk_probe_transport_everflow_and_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`src/dalton/autonomy/probes/cnhk.py` routes to `:8951/mcp/cnhk` when `CapabilityId.CN_HK` is enabled and URL configured, else disabled."""
    _set_profile_env(monkeypatch, "everflow")
    mode, url, tok = cnhk_probe._resolve_cnhk_probe_transport()
    assert mode == "research_host"
    assert url.endswith("/mcp/cnhk")
    assert tok == "test-host-token-redacted"
    tool_b4, args_b4 = cnhk_probe.build_cnhk_filings_request(
        ticker="00700", start="2026-10-01", end="2026-10-20"
    )
    assert tool_b4 == "filings"
    assert "route" not in args_b4
    assert args_b4["ticker"] == "00700"

    # Unconfigured research-host URL -> disabled (no fallback to legacy :8960)
    monkeypatch.setenv("DALTON_BRIDGE_MCP_URL", "http://127.0.0.1:8960/mcp/test-tok")
    monkeypatch.delenv("DALTON_RESEARCH_HOST_URL", raising=False)
    monkeypatch.delenv("DALTON_RESEARCH_HOST_BASE_URL", raising=False)
    mode_unconf, url_unconf, tok_unconf = cnhk_probe._resolve_cnhk_probe_transport()
    assert (mode_unconf, url_unconf, tok_unconf) == ("disabled", "", "")

    # Core default (`CapabilityId.CN_HK` defaults off) -> disabled
    _set_profile_env(monkeypatch, "core")
    assert cnhk_probe._resolve_cnhk_probe_transport() == ("disabled", "", "")

    # Explicit `DALTON_CAP_CN_HK=false` in Everflow -> disabled & fails closed as bridge_unconfigured
    _set_profile_env(monkeypatch, "everflow")
    monkeypatch.setenv("DALTON_CAP_CN_HK", "false")
    assert cnhk_probe._resolve_cnhk_probe_transport() == ("disabled", "", "")
    res_disabled = await cnhk_probe._query_bridge_cnhk_filings(
        ticker="00700",
        start="2026-10-01",
        end="2026-10-20",
        allow_network=True,
    )
    assert res_disabled["ok"] is False
    assert res_disabled["error"] == "bridge_unconfigured"


# ---------------------------------------------------------------------------
# 2. connector_transport.py, skill scripts, content_assembly.py, reconnect
# ---------------------------------------------------------------------------


def test_connector_transport_dedicated_highest_priority_and_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dedicated Batch 4 servers route directly; absent dedicated server fails closed."""
    ct = _load_module(
        "_test_ct_b4_s2",
        REPO_ROOT / "plugins/dalton/skills/dalton-conventions/scripts/connector_transport.py",
    )
    b4_cfg = tmp_path / "mcp_b4.json"
    b4_cfg.write_text(
        json.dumps(
            {
                "servers": {
                    "dalton_alphaengine": {
                        "enabled": True,
                        "tools": {
                            "search_library": {"parameters": ["query", "start", "end", "limit", "params"]},
                            "transcript": {"parameters": ["ticker", "query", "start", "end", "limit"]},
                            "auth_status": {"parameters": []},
                        },
                    },
                    "dalton_office": {
                        "enabled": True,
                        "tools": {
                            "tmeet": {"parameters": ["operation", "query", "params"]},
                        },
                    },
                    "dalton_estimates": {
                        "enabled": True,
                        "tools": {"consensus": {"parameters": ["ticker", "params"]}},
                    },
                    "dalton_cnhk": {
                        "enabled": True,
                        "tools": {
                            "filings": {"parameters": ["ticker", "start", "end", "limit"]},
                            "ask": {"parameters": ["query", "limit"]},
                            "quote": {"parameters": ["ticker"]},
                        },
                    },
                    "dalton_market_regime": {
                        "enabled": True,
                        "tools": {
                            "snapshot": {"parameters": []},
                            "us_topbottom": {"parameters": []},
                            "crowding": {"parameters": ["top", "order"]},
                            "cn_leverage": {"parameters": []},
                        },
                    },
                    "dalton_community": {
                        "enabled": True,
                        "tools": {
                            "xueqiu": {"parameters": ["operation", "ticker", "query", "pages"]},
                            "employee": {"parameters": ["operation", "company", "pages"]},
                            "last30days": {"parameters": ["operation", "query", "days"]},
                            "x_timeline": {"parameters": ["operation", "handle", "query", "since", "until", "count"]},
                        },
                    },
                    "dalton_discord_history": {
                        "enabled": True,
                        "tools": {
                            "research": {"parameters": ["route", "operation", "channel_id", "after", "limit"]},
                        },
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(b4_cfg))

    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _fake_call(server: str, tool: str, args: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        calls.append((server, tool, dict(args)))
        return False, {"ok": True, "status": "ok", "data": {"items": []}}

    fake_mcp = type(sys)("mcp_client")
    fake_mcp.call_mcp_tool_with_error_flag = _fake_call  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mcp_client", fake_mcp)

    expected_routes = [
        ("alphaengine", "dalton_alphaengine"),
        ("transcript", "dalton_alphaengine"),
        ("tmeet", "dalton_office"),
        ("estimates", "dalton_estimates"),
        ("cn-hk", "dalton_cnhk"),
        ("market-regime", "dalton_market_regime"),
        ("xueqiu", "dalton_community"),
        ("employee", "dalton_community"),
        ("last30days", "dalton_community"),
        ("x-timeline", "dalton_community"),
        ("discord-history", "dalton_discord_history"),
    ]
    for route_id, expected_server in expected_routes:
        t = ct.resolve_connector_transport(route_id)
        assert t["mode"] == "dedicated", f"{route_id} must resolve dedicated"
        assert t["server"] == expected_server

    # Exercise Batch 4 call helpers
    assert ct.call_finance_route("estimates", "consensus", {"ticker": "NVDA"})["ok"] is True
    assert calls[-1][:2] == ("dalton_estimates", "consensus")
    assert ct.call_finance_route("cn-hk", "quote", {"ticker": "00700"})["ok"] is True
    assert calls[-1][:2] == ("dalton_cnhk", "quote")
    assert ct.call_community_route("x-timeline", "tweets", {"handle": "foo"})["ok"] is True
    assert calls[-1][:2] == ("dalton_community", "x_timeline")
    assert ct.call_office_route("tmeet", "auth_status")["ok"] is True
    assert calls[-1][:2] == ("dalton_office", "tmeet")
    assert ct.call_market_regime_route("snapshot")["ok"] is True
    assert calls[-1][:2] == ("dalton_market_regime", "snapshot")
    assert ct.call_discord_history({"channel_id": "123"}, operation="list_messages")["ok"] is True
    assert calls[-1][:2] == ("dalton_discord_history", "research")
    assert calls[-1][2]["route"] == "discord-history"

    # Dedicated server absent (only retired `researchdata` mounted) -> fails closed, never falls back to legacy
    b3b_cfg = tmp_path / "mcp_b3b.json"
    b3b_cfg.write_text(json.dumps({"servers": {"researchdata": {"enabled": True}}}), encoding="utf-8")
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(b3b_cfg))
    t_missing = ct.resolve_connector_transport("alphaengine")
    assert t_missing["mode"] is None
    assert t_missing["server"] is None
    assert "dalton_alphaengine" in t_missing["error"]


def test_wiki_tmeet_and_cnhk_skill_scripts_use_dedicated_connectors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`wiki_ingest.py`, `tmeet_minutes.py`, `cn_price_fallback.py` use Batch 4 connectors."""
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _record(server: str, tool: str, args: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        calls.append((server, tool, dict(args)))
        return False, {"ok": True, "status": "ok", "data": {"messages": [], "has_more": False, "price": 400.0}}

    cfg_path = tmp_path / "mcp_b4.json"
    cfg_path.write_text(
        json.dumps(
            {
                "servers": {
                    "dalton_discord_history": {
                        "enabled": True,
                        "tools": {"research": {"parameters": ["route", "operation", "channel_id", "limit"]}},
                    },
                    "dalton_office": {
                        "enabled": True,
                        "tools": {
                            "tmeet": {"parameters": ["operation"]},
                        },
                    },
                    "dalton_cnhk": {
                        "enabled": True,
                        "tools": {"quote": {"parameters": ["ticker"]}},
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(cfg_path))
    monkeypatch.delenv("DALTON_RESEARCHDATA_URL", raising=False)

    fake_mcp = type(sys)("mcp_client")
    fake_mcp.call_mcp_tool_with_error_flag = _record  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mcp_client", fake_mcp)

    # Create fake `tools.dalton_discord_history` & `tools.dalton_office`
    fake_tools = type(sys)("tools")
    fake_disc = type(sys)("tools.dalton_discord_history")
    fake_disc.research = lambda **kw: (_record("dalton_discord_history", "research", kw)[1])  # type: ignore[attr-defined]
    fake_office = type(sys)("tools.dalton_office")
    fake_office.tmeet = lambda **kw: (_record("dalton_office", "tmeet", kw)[1])  # type: ignore[attr-defined]
    fake_tools.dalton_discord_history = fake_disc  # type: ignore[attr-defined]
    fake_tools.dalton_office = fake_office  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tools", fake_tools)
    monkeypatch.setitem(sys.modules, "tools.dalton_discord_history", fake_disc)
    monkeypatch.setitem(sys.modules, "tools.dalton_office", fake_office)

    wiki_mod = _load_module(
        "_test_wiki_ingest_b4",
        REPO_ROOT / "plugins/dalton/skills/dalton-wiki-auto-ingest/scripts/wiki_ingest.py",
    )
    res_wiki = wiki_mod.call_research(route="discord-history", operation="list_messages", channel_id="c1", limit=10)
    assert res_wiki["ok"] is True
    assert calls[-1][0] == "dalton_discord_history" and calls[-1][1] == "research"

    tmeet_mod = _load_module(
        "_test_tmeet_b4",
        REPO_ROOT / "plugins/dalton/skills/dalton-tmeet-weekly-minutes/scripts/tmeet_minutes.py",
    )
    res_tm = tmeet_mod.call_research(route="tmeet", operation="auth_status")
    assert res_tm["ok"] is True
    assert calls[-1][0] == "dalton_office" and calls[-1][1] == "tmeet"

    cn_mod = _load_module(
        "_test_cn_price_b4",
        REPO_ROOT / "plugins/dalton/skills/dalton-stock-move/scripts/cn_price_fallback.py",
    )
    _ = cn_mod.call_cn_hk_quote("00700")
    assert calls[-1][0] == "dalton_cnhk" and calls[-1][1] == "quote"


def test_content_assembly_everflow_and_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`content_assembly.py` never emits retired legacy bridge calls; capabilities select dedicated connectors vs Core public fallback."""
    stock_move_path = REPO_ROOT / "plugins/dalton/skills/dalton-stock-move/SKILL.md"
    stock_move_raw = stock_move_path.read_text(encoding="utf-8")
    modeling_path = REPO_ROOT / "workflows/_shared/modeling_stages.js"
    modeling_raw = modeling_path.read_text(encoding="utf-8")
    evidence_path = REPO_ROOT / "plugins/dalton/agents/dalton-evidence.md"
    evidence_raw = evidence_path.read_text(encoding="utf-8")

    # Everflow -> dedicated connector calls by capability, never legacy bridge syntax.
    _set_profile_env(monkeypatch, "everflow")
    caps = effective_capabilities()
    asm_sm = ca_mod.assemble_text(stock_move_raw, path=stock_move_path, capabilities=caps)
    assert "dalton_market_regime.snapshot()" in asm_sm
    assert "dalton_alphaengine.search_library(" in asm_sm
    assert "dalton_cnhk.filings(" in asm_sm
    assert "dalton_community.x_timeline(" in asm_sm
    for legacy in ("researchdata.", "route=", "macro(route="):
        assert legacy not in asm_sm

    asm_ms = ca_mod.assemble_text(modeling_raw, path=modeling_path, capabilities=caps)
    assert "dalton_estimates.consensus(" in asm_ms
    for legacy in ("researchdata.", "route=", "macro(route="):
        assert legacy not in asm_ms

    asm_ev = ca_mod.assemble_text(evidence_raw, path=evidence_path, capabilities=caps)
    assert "dalton_cnhk" in asm_ev and "dalton_estimates" in asm_ev
    for legacy in ("researchdata.", "route=", "macro(route="):
        assert legacy not in asm_ev

    # Core -> zero proprietary connectors or legacy bridge calls, emits public fallbacks
    _set_profile_env(monkeypatch, "core")
    core_caps = effective_capabilities()
    asm_sm_core = ca_mod.assemble_text(stock_move_raw, path=stock_move_path, capabilities=core_caps)
    for forbidden in (
        "dalton_alphaengine",
        "dalton_market_regime",
        "dalton_cnhk",
        "dalton_community",
        "researchdata",
        "route=",
        "macro(route=",
    ):
        assert forbidden not in asm_sm_core
    assert "公开卖方观点与机构点评" in asm_sm_core
    assert "hkexnews.hk" in asm_sm_core


def test_old_sandbox_reconnect_and_server_gating_everflow_and_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`is_mcp_server_enabled_by_capability` gates commercial research servers on capabilities +
    `DALTON_RESEARCH_HOST_URL`, while `dalton_discord_history` stays decoupled on channel-gateway gating."""
    b4_servers = (
        "dalton_alphaengine",
        "dalton_office",
        "dalton_estimates",
        "dalton_cnhk",
        "dalton_market_regime",
        "dalton_community",
    )

    # 1. Everflow with DALTON_RESEARCH_HOST_URL -> all 6 commercial servers ON
    _set_profile_env(monkeypatch, "everflow")
    for srv in b4_servers:
        assert cap_mod.is_mcp_server_enabled_by_capability(srv) is True
    assert cap_mod.is_mcp_server_enabled_by_capability("dalton_discord_history") is True

    # 2. Everflow without DALTON_RESEARCH_HOST_URL -> all 6 commercial servers OFF; discord history stays ON
    monkeypatch.delenv("DALTON_RESEARCH_HOST_URL", raising=False)
    monkeypatch.delenv("DALTON_RESEARCH_HOST_BASE_URL", raising=False)
    for srv in b4_servers:
        assert cap_mod.is_mcp_server_enabled_by_capability(srv) is False
    assert cap_mod.is_mcp_server_enabled_by_capability("dalton_discord_history") is True

    # 3. Core default -> all 6 commercial servers OFF when extra_plugins mounted; discord_history always OFF
    _set_profile_env(monkeypatch, "core")
    assert cap_mod.is_mcp_server_enabled_by_capability("dalton_discord_history") is False
    monkeypatch.setenv(
        "DALTON_EXTRA_PLUGINS_DIR",
        str(SCRIPTS_DALTON / "research_runtime" / "extra_plugins"),
    )
    for srv in b4_servers:
        assert cap_mod.is_mcp_server_enabled_by_capability(srv) is False


def test_alphaengine_earnings_ai_scan_transport_config_and_unwrap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`alphaengine_earnings_ai_scan.py` resolves `:8951/mcp/alphaengine` and unwraps host envelopes."""
    ai_fin_dir = str(SCRIPTS_DALTON / "ai_finance")
    if ai_fin_dir not in sys.path:
        sys.path.insert(0, ai_fin_dir)
    scan_mod = _load_module(
        "_test_ae_scan_b4",
        REPO_ROOT / "scripts/dalton/ai_finance/alphaengine_earnings_ai_scan.py",
    )

    _set_profile_env(monkeypatch, "everflow")
    cfg_d = scan_mod.resolve_alphaengine_transport_config()
    assert cfg_d["url"].endswith("/mcp/alphaengine")
    assert cfg_d["bearer_token"] == "test-host-token-redacted"

    cfg_explicit = scan_mod.resolve_alphaengine_transport_config(explicit_url="http://127.0.0.1:8950/mcp")
    assert cfg_explicit["url"] == "http://127.0.0.1:8950/mcp"
    assert cfg_explicit["bearer_token"] == ""

    _set_profile_env(monkeypatch, "core")
    with pytest.raises(scan_mod.TransportUnconfigured):
        scan_mod.resolve_alphaengine_transport_config()

    _set_profile_env(monkeypatch, "everflow")
    monkeypatch.setenv("DALTON_CAP_ALPHAENGINE", "false")
    with pytest.raises(scan_mod.TransportUnconfigured):
        scan_mod.resolve_alphaengine_transport_config()
    monkeypatch.delenv("DALTON_CAP_ALPHAENGINE", raising=False)

    # Unwrap `:8951/mcp/alphaengine` `{ok, data: {structuredContent}}` envelope
    unwrapped = scan_mod._unwrap_alphaengine_rpc_payload(
        {"ok": True, "data": {"isError": False, "structuredContent": {"results": [{"doc_id": "d1"}]}}}
    )
    assert unwrapped == {"results": [{"doc_id": "d1"}]}


# ---------------------------------------------------------------------------
# 6. Prerequisite Item 3: Missing `first_sample_at` must not backfill old calls
# ---------------------------------------------------------------------------


def test_prereq3_public_stdio_missing_first_sample_at_stays_unknown(
    tmp_path: Path,
) -> None:
    """Prereq #3: recording a new call into an existing bucket lacking `first_sample_at`
    keeps `first_sample_at` as None and marks `first_sample_at_unknown=True`."""
    metrics_file = tmp_path / "public_stdio_metrics.json"
    t0 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=UTC)
    # Pre-existing bucket with 12 historical calls and NO `first_sample_at`
    metrics_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "series_id": "boot-old",
                "sources": {
                    "dalton_sec": {
                        "series_id": "boot-old",
                        "boot_id": "boot-old",
                        "requests": 12,
                        "ok": 12,
                        "failures": 0,
                        "timeouts": 0,
                        "last_sample_at": "2026-11-28T08:00:00+00:00",
                    }
                },
                "probes": {},
            }
        ),
        encoding="utf-8",
    )

    # New call written AFTER upgrade: must keep `first_sample_at` None and mark `first_sample_at_unknown=True`
    doc1 = psm_mod.record_public_stdio_call(
        "dalton_sec", ok=True, path=metrics_file, boot_id="boot-old", now=t0 + timedelta(seconds=10)
    )
    assert doc1 is not None
    sec_bucket = doc1["sources"]["dalton_sec"]
    assert sec_bucket["requests"] == 13
    assert sec_bucket.get("first_sample_at") is None
    assert sec_bucket.get("first_sample_at_unknown") is True


# ---------------------------------------------------------------------------
# 8. Prerequisite Item 5: Truncated HTTP error body (`IncompleteRead`) in `data_gateway.py`
# ---------------------------------------------------------------------------


def test_prereq5_data_gateway_incomplete_read_on_error_body_preserves_prior_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prereq #5: `http.client.IncompleteRead` when reading a truncated HTTP error body
    must not escape `fetch_transcripts`; page 2 fails gracefully and page 1 results survive."""
    import data_gateway as dg

    class _TruncatedHttpError(urllib.error.HTTPError):
        def read(self, _amt: int = -1) -> bytes:
            raise http.client.IncompleteRead(b'{"error":"upstream truncated', 100)

    class _OkResp(io.BytesIO):
        status = 200

        def __enter__(self) -> "_OkResp":
            return self

        def __exit__(self, *_args: Any) -> bool:
            return False

    call_idx = [0]

    class _FakeOpener:
        def open(self, req: Any, timeout: float = 30.0) -> Any:
            call_idx[0] += 1
            if call_idx[0] == 1:
                payload = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "isError": False,
                        "structuredContent": {
                            "results": [
                                {
                                    "doc_id": "ae-doc-1",
                                    "title": "NVIDIA Q3 2026 Earnings Call Transcript",
                                    "publish_time": "2026-10-20",
                                    "sources": ["Company Call"],
                                    "type_name": "业绩说明会",
                                }
                            ],
                            "has_more": True,
                            "cursor": "next-cursor-2",
                        },
                    },
                }
                return _OkResp(json.dumps(payload).encode("utf-8"))
            raise _TruncatedHttpError(
                url="http://127.0.0.1:8950/mcp",
                code=502,
                msg="Bad Gateway",
                hdrs=None,
                fp=None,
            )

    monkeypatch.setattr(dg.urllib.request, "build_opener", lambda *_a, **_kw: _FakeOpener())
    monkeypatch.setattr(dg, "_ticker_company_name", lambda _t: "NVIDIA")

    reg = {
        "routes": [
            {
                "id": "alphaengine",
                "endpoint": "http://127.0.0.1:8950/mcp",
                "operations": {
                    "search_library": {"mcp_tool": "search_library"},
                },
            }
        ]
    }
    args = SimpleNamespace(
        ticker="NVDA",
        query="NVIDIA",
        start="2026-01-01",
        end="2026-10-30",
        limit=5,
        timeout=30,
        params={},
    )
    res = dg.fetch_transcripts(reg, args, fallback_cmd="fallback")
    assert res["ok"] is True
    assert res["status"] == "partial"
    assert len(res["data"]["transcripts"]) == 1
    assert res["data"]["transcripts"][0]["doc_id"] == "ae-doc-1"
    assert res["data"]["coverage"]["complete"] is False
    assert res["data"]["coverage"]["pages_scanned"] == 2
    assert len(res["page_errors"]) == 1
    assert res["page_errors"][0]["page"] == 2


# ---------------------------------------------------------------------------
# R2 Review Fixes (Items 1-10)
# ---------------------------------------------------------------------------


def test_r2_item1_content_assembly_python_examples_compile_and_match_mounted_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 1: Every rendered Python code example in Mark, AI App, and Daily Filing Alert
    compiles cleanly with `compile()` in all cutover states AND only imports/calls servers
    actually mounted in that cutover state."""
    import ast
    from src.dalton.capabilities import is_mcp_server_enabled_by_capability

    target_skills = (
        REPO_ROOT / "plugins/dalton/skills/dalton-mark-weekly-newenergy/SKILL.md",
        REPO_ROOT / "plugins/dalton/skills/dalton-ai-app-weekly-monitor/SKILL.md",
        REPO_ROOT / "plugins/dalton/skills/dalton-daily-filing-alert/SKILL.md",
    )
    py_block_re = re.compile(r"```python\n(.*?)```", re.DOTALL)
    known_mcp_servers = {
        "researchdata",
        "dalton_sec",
        "dalton_macro",
        "dalton_company_wiki",
        "dalton_research_all",
        "dalton_guidepoint",
        "dalton_sales_notes",
        "dalton_tmtb",
        "dalton_funda_ai",
        "dalton_alphaengine",
        "dalton_office",
        "dalton_estimates",
        "dalton_cnhk",
        "dalton_market_regime",
        "dalton_community",
        "dalton_discord_history",
    }

    # Legacy bridge retirement: these skills only carry the dedicated connector form.
    _set_profile_env(monkeypatch, "everflow")
    caps = effective_capabilities()
    for skill_path in target_skills:
        raw = skill_path.read_text(encoding="utf-8")
        rendered = ca_mod.assemble_text(raw, path=skill_path, capabilities=caps)
        assert "DALTON_CAP" not in rendered
        blocks = py_block_re.findall(rendered)
        assert blocks, f"Expected Python examples in {skill_path}"
        referenced_servers: set[str] = set()
        for idx, code in enumerate(blocks):
            # Must compile with zero SyntaxError (catches broken text replacements!)
            compile(code, f"{skill_path.name}[everflow][{idx}]", "exec")
            tree = ast.parse(code)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod == "tools":
                        for alias in node.names:
                            if alias.name in known_mcp_servers:
                                referenced_servers.add(alias.name)
                    elif mod.startswith("tools."):
                        srv = mod.split(".", 1)[1].split(".", 1)[0]
                        if srv in known_mcp_servers:
                            referenced_servers.add(srv)
                elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                    if node.value.id in known_mcp_servers:
                        referenced_servers.add(node.value.id)
        for srv in referenced_servers:
            assert is_mcp_server_enabled_by_capability(srv, capabilities=caps), (
                f"{skill_path.name} references unmounted server {srv!r}"
            )
        assert "researchdata" not in referenced_servers


def test_r2_item2_weekly_plan_scripts_output_profile_aware_json(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Item 2: Weekly plan scripts emit dedicated connector JSON when mounted in Everflow
    and mark unavailable when unmounted or in Core."""
    import argparse
    import datetime as dt

    ccw = _load_module(
        "_r2_ccw",
        REPO_ROOT / "plugins/dalton/skills/dalton-china-consumer-weekly/scripts/china_consumer_weekly.py",
    )
    gcw = _load_module(
        "_r2_gcw",
        REPO_ROOT / "plugins/dalton/skills/dalton-global-consumer-weekly/scripts/global_consumer_weekly.py",
    )
    hrw = _load_module(
        "_r2_hrw",
        REPO_ROOT / "plugins/dalton/skills/dalton-humanoid-robot-weekly/scripts/humanoid_robot_weekly.py",
    )
    tob = _load_module(
        "_r2_tob",
        REPO_ROOT / "plugins/dalton/skills/dalton-tob-industry-weekly/scripts/tob_industry_weekly.py",
    )
    mw_scripts = str(REPO_ROOT / "plugins/dalton/skills/dalton-mark-weekly-newenergy/scripts")
    if mw_scripts not in sys.path:
        sys.path.insert(0, mw_scripts)
    mw = _load_module(
        "_r2_mw",
        REPO_ROOT / "plugins/dalton/skills/dalton-mark-weekly-newenergy/scripts/mark_weekly.py",
    )

    # Create two workspace MCP config files: legacy-only (unmounted) vs dedicated mounted
    b3b_cfg = tmp_path / "mcp_legacy.json"
    b3b_cfg.write_text(json.dumps({"servers": {"researchdata": {"enabled": True}}}), encoding="utf-8")
    b4_cfg = tmp_path / "mcp_b4.json"
    b4_cfg.write_text(
        json.dumps(
            {
                "servers": {
                    "dalton_alphaengine": {"enabled": True},
                    "dalton_cnhk": {"enabled": True},
                    "dalton_community": {"enabled": True},
                    "dalton_sec": {"enabled": True},
                }
            }
        ),
        encoding="utf-8",
    )

    # Stub lightweight workspace lookups for china_consumer_weekly & global_consumer_weekly
    monkeypatch.setattr(ccw, "load_prices", lambda _sym: [])
    monkeypatch.setattr(ccw, "latest_common_date", lambda _syms: "2026-11-27")
    monkeypatch.setattr(
        gcw,
        "build_index",
        lambda _as_of: {
            "subsectors": [],
            "as_of_anchor": "2026-11-27",
            "requested_as_of": "2026-11-27",
            "price_as_of": "2026-11-27",
            "holiday_note": "",
            "missing_count": 0,
            "market_as_of": {},
        },
    )
    monkeypatch.setattr(gcw, "read_checkpoints", lambda: [])

    for profile_name, cfg_path, expect_b4 in (
        ("everflow", b3b_cfg, False),
        ("everflow", b4_cfg, True),
        # Also test profile fallback with NO workspace MCP config on disk
        ("core", tmp_path / "missing.json", False),
        ("everflow", tmp_path / "missing.json", True),
    ):
        _set_profile_env(monkeypatch, profile_name)
        monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(cfg_path))

        # 1. china_consumer_weekly cmd_plan
        ccw.cmd_plan(argparse.Namespace(as_of="2026-11-27", json=True))
        ccw_out = json.loads(capsys.readouterr().out)
        lanes = {row["lane"]: row for row in ccw_out["lanes"]}
        if expect_b4:
            assert lanes["AlphaEngine 卖方点评与路演纪要"]["tool"] == "dalton_alphaengine.search_library"
            assert lanes["公司公告与业绩"]["tool"] == "dalton_cnhk.filings"
            assert lanes["社区与渠道"]["tool"] == "dalton_community.xueqiu"
        else:
            assert lanes["AlphaEngine 卖方点评与路演纪要"].get("unavailable") is True
            assert lanes["公司公告与业绩"].get("unavailable") is True
            assert lanes["社区与渠道"].get("unavailable") is True

        # 2. mark_weekly build_plan (both get_document AND all 81 alphaengine search items)
        mw_plan = mw.build_plan(dt.date(2026, 11, 27))
        gd = mw_plan["get_document"]
        first_ae = mw_plan["alphaengine"][0]["call"]
        assert len(mw_plan["alphaengine"]) == 81
        if expect_b4:
            assert gd["server"] == "dalton_alphaengine"
            assert gd["tool"] == "get_document"
            assert "arguments" in gd and "call" not in gd
            assert first_ae["server"] == "dalton_alphaengine"
            assert first_ae["tool"] == "search_library"
            assert "arguments" in first_ae and "route" not in first_ae
        else:
            assert gd.get("unavailable") is True
            assert "call" not in gd
            assert first_ae.get("unavailable") is True
            assert "route" not in first_ae

        # 3. global_consumer_weekly cmd_plan
        gcw.cmd_plan(argparse.Namespace(as_of="2026-11-27", focus=3))
        gcw_out = json.loads(capsys.readouterr().out)
        next_joined = "\n".join(gcw_out["next"])
        if expect_b4:
            assert "dalton_alphaengine.search_library(" in next_joined
            assert "dalton_community.last30days(" in next_joined
            assert "dalton_sec.list_filings(" in next_joined
        else:
            assert "当前未挂载 dalton_alphaengine" in next_joined
            assert "当前未挂载 dalton_community" in next_joined
            if profile_name == "core" and not cfg_path.exists():
                assert "dalton_sec.list_filings(" in next_joined
            else:
                assert "当前未挂载 dalton_sec" in next_joined
            assert 'research(route="alphaengine"' not in next_joined
            assert 'community(route="last30days"' not in next_joined
            assert 'finance(route="sec"' not in next_joined

        # 4. humanoid_robot_weekly build_plan
        hrw_plan = hrw.build_plan("2026-11-27", 7)
        first_x = hrw_plan["tool_calls"]["x_timeline"][0]
        if expect_b4:
            assert first_x["connector"] == "dalton_community"
            assert first_x["tool"] == "x_timeline"
            assert "route" not in first_x
        else:
            assert first_x.get("unavailable") is True
            assert "route" not in first_x

        # 5. tob_industry_weekly _network_probe
        probe_detail = tob._network_probe()["detail"]
        if expect_b4:
            assert "dalton_cnhk" in probe_detail and "当前未挂载" not in probe_detail
        else:
            assert "当前未挂载 dalton_cnhk" in probe_detail and "由 finance 取数" not in probe_detail


@pytest.mark.asyncio
async def test_r2_item6_alphaengine_host_workspace_bucket_rate_limit_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Item 6: AlphaEngine on `:8951` rate-limits by verified workspace identity (`ws:<workspace>`)
    matching legacy bridge rules, so two workspaces of the same user do not contend while
    same-workspace requests contend and honor per-request timeout."""
    from src.dalton.research_host.app import ResearchHostConfig, ResearchHostRuntime, create_app
    from src.dalton.sandbox_caller_identity import sign_caller_token

    _set_profile_env(monkeypatch, "everflow")

    ae_mod = _load_module(
        "_r2_ae_item6",
        REPO_ROOT / "scripts/dalton/research_runtime/host_connectors/alphaengine.py",
    )
    ae = ae_mod.AlphaEngineConnector(
        cache_db=tmp_path / "ae_cache.sqlite3",
        usage_file=tmp_path / "bridge-usage.json",
        alphaengine_usage_file=tmp_path / "usage.jsonl",
        query_log_dir=tmp_path / "queries",
        ownership_file=tmp_path / "ownership.json",
        max_inflight=4,
        max_inflight_per_caller=1,
        automation_reserved=1,
    )
    ae._owner_lock.acquire()
    ae._standby = False
    ae._recovery_failed = False

    ws_a_started = asyncio.Event()
    ws_b_started = asyncio.Event()
    release_all = asyncio.Event()
    observed_buckets: list[str] = []

    async def _slow_upstream(op: str, params: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
        _ = (op, timeout_s)
        q = str(params.get("doc_id") or "")
        observed_buckets.append(q)
        if q == "doc-ws-a-1":
            ws_a_started.set()
            await release_all.wait()
        elif q == "doc-ws-b-1":
            ws_b_started.set()
            await release_all.wait()
        return {
            "ok": True,
            "status": "ok",
            "data": {"structuredContent": {"text": "ok", "returned_chars": 2, "metadata": {"doc_id": q}}},
        }

    monkeypatch.setattr(ae, "_call_upstream_mcp", _slow_upstream)

    admin_secret = "item6-admin-secret"
    mcp_token = "item6-mcp-token"
    # Register a custom stubbed AlphaEngineConnector directly (disable auto-discovery of extra_plugins)
    monkeypatch.delenv("DALTON_EXTRA_PLUGINS_DIR", raising=False)
    cfg = ResearchHostConfig(
        data_root=tmp_path / "host_root",
        mcp_token=mcp_token,
        admin_token=admin_secret,
    )
    rt = ResearchHostRuntime(cfg, capabilities_provider=effective_capabilities)
    rt.registry.register_connector(ae)  # type: ignore[arg-type]
    app = create_app(cfg, runtime=rt)

    tok_ws_a = sign_caller_token(
        {"user": "user-same", "workspace": "ws-alpha", "thread": "t1", "tier": "internal"},
        admin_token=admin_secret,
    )
    tok_ws_b = sign_caller_token(
        {"user": "user-same", "workspace": "ws-beta", "thread": "t2", "tier": "internal"},
        admin_token=admin_secret,
    )
    assert tok_ws_a and tok_ws_b

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8951") as client:
            def _post(doc_id: str, caller_tok: str, timeout_ms: int = 5000):
                return client.post(
                    "/mcp/alphaengine",
                    headers={
                        "Authorization": f"Bearer {mcp_token}",
                        "X-Dalton-Caller-Scope": "per-request",
                        "X-Dalton-Caller-Token": caller_tok,
                        "X-Dalton-Request-Timeout-Ms": str(timeout_ms),
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": doc_id,
                        "method": "tools/call",
                        "params": {"name": "get_document_info", "arguments": {"doc_id": doc_id}},
                    },
                )

            # Start ws-alpha and ws-beta concurrently (same user, DIFFERENT workspaces -> MUST both enter upstream!)
            t_a1 = asyncio.create_task(_post("doc-ws-a-1", tok_ws_a))
            await asyncio.wait_for(ws_a_started.wait(), timeout=2.0)

            t_b1 = asyncio.create_task(_post("doc-ws-b-1", tok_ws_b))
            await asyncio.wait_for(ws_b_started.wait(), timeout=2.0)
            assert "doc-ws-a-1" in observed_buckets and "doc-ws-b-1" in observed_buckets

            # A second concurrent call from ws-alpha (SAME workspace, per_caller=1) with short timeout MUST time out!
            r_a2 = await _post("doc-ws-a-2", tok_ws_a, timeout_ms=150)
            assert r_a2.status_code == 200
            sc_a2 = r_a2.json()["result"]["structuredContent"]
            assert sc_a2["ok"] is False and sc_a2["error_code"] in ("timeout", "upstream_timeout")

            release_all.set()
            r_a1, r_b1 = await asyncio.gather(t_a1, t_b1)
            assert r_a1.json()["result"]["structuredContent"]["ok"] is True
            assert r_b1.json()["result"]["structuredContent"]["ok"] is True
    finally:
        release_all.set()
        ae._owner_lock.release()


def test_r2_item9_daily_filing_alert_core_capability_gate_and_package_export(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Item 9: `dalton-daily-filing-alert/SKILL.md` gates `dalton_cnhk` behind `DALTON_CAP:cn_hk`,
    provides a public CNINFO/HKEXnews path in Core, and stays clean in both runtime assembly and
    `package_release.sh` Core export."""
    import subprocess

    skill_path = REPO_ROOT / "plugins/dalton/skills/dalton-daily-filing-alert/SKILL.md"
    raw = skill_path.read_text(encoding="utf-8")

    # 1. Standalone Core runtime assembly
    _set_profile_env(monkeypatch, "core")
    core_caps = effective_capabilities()
    core_rendered = ca_mod.assemble_text(raw, path=skill_path, capabilities=core_caps)
    assert "dalton_cnhk" not in core_rendered
    assert "researchdata" not in core_rendered
    assert "DALTON_CAP" not in core_rendered
    assert "cninfo.com.cn" in core_rendered and "hkexnews.hk" in core_rendered

    # 2. Everflow -> `from tools import dalton_cnhk`
    _set_profile_env(monkeypatch, "everflow")
    ev_caps = effective_capabilities()
    b4_rendered = ca_mod.assemble_text(raw, path=skill_path, capabilities=ev_caps)
    assert "from tools import dalton_cnhk" in b4_rendered
    assert "dalton_cnhk.filings(" in b4_rendered
    assert "tools.researchdata" not in b4_rendered

    # 4. Verify package_release.sh's embedded Everflow-block stripper cleans the exported file
    pkg_sh = (REPO_ROOT / "scripts/standalone/package_release.sh").read_text(encoding="utf-8")
    m = re.search(r'python3 - "\$\{EXPORT_ROOT\}/plugins" <<\'PY\'\n(.*?)\nPY', pkg_sh, re.DOTALL)
    assert m is not None, "package_release.sh plugin stripper snippet not found"
    fake_plugins = tmp_path / "plugins" / "dalton" / "skills" / "dalton-daily-filing-alert"
    fake_plugins.mkdir(parents=True)
    exported_md = fake_plugins / "SKILL.md"
    exported_md.write_text(raw, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-c", m.group(1), str(tmp_path / "plugins")],
        check=True,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0
    exported_text = exported_md.read_text(encoding="utf-8")
    assert "dalton_cnhk" not in exported_text
    assert "researchdata" not in exported_text
    assert "DALTON_CAP" not in exported_text
    assert "cninfo.com.cn" in exported_text and "hkexnews.hk" in exported_text


def test_r3_core_profile_discord_history_does_not_enable_b4_and_package_export_strips_b4(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Codex R2 L5 (High): Core profile mounting `dalton_discord_history` MUST NOT activate
    `batch4_connectors` or surface unmounted Everflow connectors; `package_release.sh` MUST
    strip `batch4_connectors` from exported skills/YAML/workflows (e.g. ToB weekly)."""
    import subprocess
    from src.dalton.profile import DeploymentProfile

    # 1. Core profile with `dalton_discord_history` discovered -> zero Everflow B4 connectors in delivered skills
    _set_profile_env(monkeypatch, "core")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "true")
    monkeypatch.setenv(
        "DALTON_DISCORD_HISTORY_MCP_URL", "https://channel-gateway.example.com/mcp/discord-history"
    )
    core_caps = effective_capabilities(profile=DeploymentProfile.CORE)
    disc_only = {"dalton_discord_history": {"enabled": True, "tools": ["research"]}}

    everflow_b4_tokens = (
        "dalton_alphaengine",
        "dalton_estimates",
        "dalton_cnhk",
        "dalton_office",
        "dalton_market_regime",
        "dalton_community",
        "dalton_discord_history",
    )
    from harness.agent.subagents.merge import plugin_definition
    from src.server.services.plugins.bundled import bundled_agent_plans
    from src.server.services.subagents.frontmatter import load_frontmatter

    # Bundled agent definitions parse YAML frontmatter first, then assemble description/body
    # and filter preferred_connectors via is_mcp_server_enabled_by_capability.
    ev_path = REPO_ROOT / "plugins/dalton/agents/dalton-evidence.md"
    ev_meta, ev_body = load_frontmatter(ev_path.read_text(encoding="utf-8"))
    ev_rendered_body = ca_mod.assemble_text(
        f"{ev_meta.get('description', '')}\n{ev_body}",
        path=ev_path,
        capabilities=core_caps,
        discovered_servers=disc_only,
    )
    ev_leaked = [tok for tok in everflow_b4_tokens if tok in ev_rendered_body]
    assert not ev_leaked, f"Core + discord_history leaked Everflow connector(s) in dalton-evidence body: {ev_leaked}"
    from src.server.services.plugins.bundled import _bundled_agent_plans

    _bundled_agent_plans.cache_clear()
    ev_plans = [plan for _b, plan in bundled_agent_plans() if plan.name == "dalton-evidence"]
    assert len(ev_plans) == 1
    ev_core_defn = plugin_definition(ev_plans[0].row, bundled=True)
    assert not (set(everflow_b4_tokens) & set(ev_core_defn.preferred_connectors)), (
        f"Core + discord_history leaked Everflow connector(s) in dalton-evidence preferred_connectors: "
        f"{ev_core_defn.preferred_connectors}"
    )

    exclusions = _load_module(
        "_r3_release_exclusions",
        REPO_ROOT / "scripts/standalone/release_exclusions.py",
    )
    trimmed_skills = set(exclusions.trimmed_skill_names(REPO_ROOT))
    skills_root = REPO_ROOT / exclusions.SKILLS_DIR
    kept_skill_dirs = sorted(
        p
        for p in skills_root.iterdir()
        if p.is_dir() and not p.name.startswith(".") and p.name not in trimmed_skills
    )
    assert kept_skill_dirs

    from harness.agent.middleware.skills.dalton_registry import loaded_dalton_skill_frontmatter
    from src.dalton.plugin_loader import evaluate_declaration_switch, load_plugin_index
    from src.dalton.profile import DeploymentProfile

    plugin_idx = load_plugin_index(
        environ={
            "DALTON_EXTRA_PLUGINS_DIR": str(
                REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "extra_plugins"
            )
        }
    )
    server_decls = {
        srv: decl
        for srv, decl in plugin_idx.by_mcp_server.items()
        if decl.has_dalton_extension and decl.capabilities
    }

    non_everflow_caps = frozenset(
        cap for cap in CapabilityId if cap.value not in exclusions.EVERFLOW_ONLY_CAPABILITIES
    )
    everflow_only_connectors = tuple(
        sorted(
            server
            for server, decl in server_decls.items()
            if not evaluate_declaration_switch(
                decl,
                active_capabilities=non_everflow_caps,
                profile=DeploymentProfile.CORE,
                environ={},
            )
        )
    )
    discord_history_decl = server_decls["dalton_discord_history"]
    base_core_caps = core_caps - {CapabilityId(c) for c in discord_history_decl.capabilities}

    declared_frontmatter = loaded_dalton_skill_frontmatter(skills_root)
    doc_suffixes = {".md", ".mdx", ".txt", ".yaml", ".yml", ".json"}
    for skill_dir in kept_skill_dirs:
        req_caps = frozenset(
            CapabilityId(c)
            for c in (declared_frontmatter.get(skill_dir.name, {}).get("requires_capabilities") or ())
        )
        skill_allowed_caps = base_core_caps | (req_caps & core_caps)
        forbidden_tokens = tuple(
            sorted(
                server
                for server, decl in server_decls.items()
                if not evaluate_declaration_switch(
                    decl,
                    active_capabilities=skill_allowed_caps,
                    profile=DeploymentProfile.CORE,
                    environ={},
                )
            )
        )
        for p in sorted(skill_dir.rglob("*")):
            if not p.is_file() or p.suffix.lower() not in doc_suffixes:
                continue
            rel = p.relative_to(REPO_ROOT).as_posix()
            rendered = ca_mod.assemble_text(
                p.read_text(encoding="utf-8"),
                path=p,
                capabilities=core_caps,
                discovered_servers=disc_only,
            )
            leaked = [tok for tok in forbidden_tokens if tok in rendered]
            assert not leaked, f"Core + discord_history leaked Everflow connector(s) in {rel}: {leaked}"
            assert "`x-timeline`" not in rendered, f"Core + discord_history leaked `x-timeline` in {rel}"
            assert "feishu_create_doc" not in rendered, f"Core + discord_history leaked feishu_create_doc in {rel}"

    # 2. Everflow partial discovery (alphaengine mounted, cnhk NOT mounted) -> trims `cn_hk` per connector
    _set_profile_env(monkeypatch, "everflow")
    ev_caps = effective_capabilities(profile=DeploymentProfile.EVERFLOW)
    dfa_path = REPO_ROOT / "plugins/dalton/skills/dalton-daily-filing-alert/SKILL.md"
    dfa_partial = ca_mod.assemble_text(
        dfa_path.read_text(encoding="utf-8"),
        path=dfa_path,
        capabilities=ev_caps,
        discovered_servers={"dalton_alphaengine": {"enabled": True, "tools": ["search_library"]}},
    )
    assert "dalton_cnhk" not in dfa_partial
    assert "cninfo.com.cn" in dfa_partial

    # 3. package_release.sh embedded stripper removes Everflow-only capability blocks across ALL Core-kept skills & workflows
    pkg_sh = (REPO_ROOT / "scripts/standalone/package_release.sh").read_text(encoding="utf-8")
    m = re.search(r'python3 - "\$\{EXPORT_ROOT\}/plugins" <<\'PY\'\n(.*?)\nPY', pkg_sh, re.DOTALL)
    assert m is not None
    stage = tmp_path / "export_stage"
    core_export_rels: list[str] = []
    for skill_dir in kept_skill_dirs:
        for p in sorted(skill_dir.rglob("*")):
            if p.is_file() and p.suffix.lower() in (".md", ".yaml", ".yml"):
                core_export_rels.append(p.relative_to(REPO_ROOT).as_posix())
    for wf_js in sorted((REPO_ROOT / "workflows").rglob("*.js")):
        if wf_js.is_file():
            core_export_rels.append(wf_js.relative_to(REPO_ROOT).as_posix())
    for rel in core_export_rels:
        dst = stage / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text((REPO_ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8")

    subprocess.run(
        [sys.executable, "-c", m.group(1), str(stage / "plugins")],
        check=True,
        capture_output=True,
        text=True,
    )
    for rel in core_export_rels:
        txt = (stage / rel).read_text(encoding="utf-8")
        assert "DALTON_CAP:batch4_connectors" not in txt, f"{rel} still has batch4_connectors marker"
        for tok in everflow_only_connectors:
            assert tok not in txt, f"Core export {rel} still mentions {tok}"
        assert "`x-timeline`" not in txt, f"Core export {rel} still mentions `x-timeline`"


def test_r3_weekly_plan_cutover_config_precedence_sec_independent_and_both_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Codex R2 L7 & Grok R2 L16/L19: Cutover state restricts allowable entries (rollback ignores
    stale B4 config), workspace config confirms specific server availability (missing server is NOT
    marked active by cutover state), SEC checks `dalton_sec` independently, and both-unavailable is handled."""
    import argparse
    import datetime as dt

    ct = _load_module(
        "_r3_ct",
        REPO_ROOT / "plugins/dalton/skills/dalton-conventions/scripts/connector_transport.py",
    )
    gcw = _load_module(
        "_r3_gcw",
        REPO_ROOT / "plugins/dalton/skills/dalton-global-consumer-weekly/scripts/global_consumer_weekly.py",
    )
    mw_scripts = str(REPO_ROOT / "plugins/dalton/skills/dalton-mark-weekly-newenergy/scripts")
    if mw_scripts not in sys.path:
        sys.path.insert(0, mw_scripts)
    mw = _load_module(
        "_r3_mw",
        REPO_ROOT / "plugins/dalton/skills/dalton-mark-weekly-newenergy/scripts/mark_weekly.py",
    )
    monkeypatch.setattr(
        gcw,
        "build_index",
        lambda _as_of: {
            "subsectors": [],
            "as_of_anchor": "2026-11-27",
            "requested_as_of": "2026-11-27",
            "price_as_of": "2026-11-27",
            "holiday_note": "",
            "missing_count": 0,
            "market_as_of": {},
        },
    )
    monkeypatch.setattr(gcw, "read_checkpoints", lambda: [])

    # 1. Core profile with a config listing Everflow commercial servers -> MUST NOT output Everflow B4!
    stale_b4_cfg = tmp_path / "stale_b4.json"
    stale_b4_cfg.write_text(
        json.dumps(
            {
                "dalton_profile": "core",
                "servers": {
                    "dalton_alphaengine": {"enabled": True},
                    "dalton_community": {"enabled": True},
                    "dalton_sec": {"enabled": True},
                },
            }
        ),
        encoding="utf-8",
    )
    _set_profile_env(monkeypatch, "core")
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(stale_b4_cfg))
    assert ct.is_batch4_server_active("dalton_alphaengine") is False
    assert ct.resolve_batch4_plan_entry("dalton_alphaengine") == "unavailable"
    assert ct.resolve_batch4_plan_entry("dalton_sec") == "dedicated"
    mw_core = mw.build_plan(dt.date(2026, 11, 27))
    assert mw_core["alphaengine"][0]["call"]["unavailable"] is True
    assert "route" not in mw_core["alphaengine"][0]["call"]

    # 2. Everflow with ONLY dalton_sec mounted (missing alphaengine & community) ->
    #    SEC emits dalton_sec.list_filings, while AlphaEngine & Community are unavailable (never legacy)!
    sec_only_cfg = tmp_path / "sec_only.json"
    sec_only_cfg.write_text(
        json.dumps({"servers": {"dalton_sec": {"enabled": True}}}),
        encoding="utf-8",
    )
    _set_profile_env(monkeypatch, "everflow")
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(sec_only_cfg))
    assert ct.resolve_batch4_plan_entry("dalton_sec") == "dedicated"
    assert ct.resolve_batch4_plan_entry("dalton_alphaengine") == "unavailable"
    assert ct.is_batch4_server_active("dalton_alphaengine") is False

    gcw.cmd_plan(argparse.Namespace(as_of="2026-11-27", focus=3))
    gcw_out = json.loads(capsys.readouterr().out)
    next_joined = "\n".join(gcw_out["next"])
    assert "dalton_sec.list_filings(" in next_joined
    assert 'finance(route="sec"' not in next_joined
    assert "dalton_alphaengine.search_library(" not in next_joined
    assert 'research(route="alphaengine"' not in next_joined
    assert "跳过卖方库检索" in next_joined
    assert "跳过 last30days" in next_joined

    # 3. Both entries unavailable (empty servers config under Everflow) -> SEC, AE, mark_weekly handle cleanly
    empty_cfg = tmp_path / "empty.json"
    empty_cfg.write_text(json.dumps({"servers": {}}), encoding="utf-8")
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(empty_cfg))
    assert ct.resolve_batch4_plan_entry("dalton_sec") == "unavailable"
    assert ct.resolve_batch4_plan_entry("dalton_alphaengine") == "unavailable"
    gcw.cmd_plan(argparse.Namespace(as_of="2026-11-27", focus=3))
    gcw_empty = "\n".join(json.loads(capsys.readouterr().out)["next"])
    assert "dalton_sec.list_filings(" not in gcw_empty
    assert 'finance(route="sec"' not in gcw_empty
    assert "改用公开 SEC EDGAR" in gcw_empty

    mw_unavail = mw.build_plan(dt.date(2026, 11, 27))
    assert mw_unavail["alphaengine"][0]["call"]["unavailable"] is True
    assert mw_unavail["get_document"]["unavailable"] is True
    res_unavail = mw._call_research(mw_unavail["alphaengine"][0]["call"])
    assert res_unavail["ok"] is False and res_unavail["error"] == "alphaengine_connector_unavailable"


def test_r3_daily_filing_alert_and_humanoid_robot_prose_cutover_and_core_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grok R2 L15 & L17: Prose (intro, window, retry, failure, scope) switches alongside code blocks."""
    from src.dalton.profile import DeploymentProfile

    dfa_path = REPO_ROOT / "plugins/dalton/skills/dalton-daily-filing-alert/SKILL.md"
    hrw_path = REPO_ROOT / "plugins/dalton/skills/dalton-humanoid-robot-weekly/SKILL.md"
    dfa_raw = dfa_path.read_text(encoding="utf-8")
    hrw_raw = hrw_path.read_text(encoding="utf-8")

    # 1. Everflow: prose matches dedicated connectors with zero `finance` / `community`
    _set_profile_env(monkeypatch, "everflow")
    ev_caps = effective_capabilities(profile=DeploymentProfile.EVERFLOW)
    dfa_b4 = ca_mod.assemble_text(dfa_raw, path=dfa_path, capabilities=ev_caps)
    assert "`finance`" not in dfa_b4
    assert "`cn-hk`" not in dfa_b4
    assert "用同样的 `route`、`operation`" not in dfa_b4
    assert "用同样的 `ticker`、`limit` 再调用 `dalton_cnhk.filings`" in dfa_b4
    assert "A 股和港股列表来自 `dalton_cnhk.filings`" in dfa_b4
    assert "A 股与港股的 `dalton_cnhk.filings` 一次都没有写成 raw JSON" in dfa_b4

    hrw_b4 = ca_mod.assemble_text(hrw_raw, path=hrw_path, capabilities=ev_caps)
    assert "时间线用 `dalton_community.x_timeline`" in hrw_b4
    assert "时间线用 `community`" not in hrw_b4

    # 2. Core profile: daily-filing-alert has zero `finance` / `dalton_cnhk` / `cn-hk` even in failure & scope sections
    _set_profile_env(monkeypatch, "core")
    core_caps = effective_capabilities(profile=DeploymentProfile.CORE)
    dfa_core = ca_mod.assemble_text(dfa_raw, path=dfa_path, capabilities=core_caps)
    assert "`finance`" not in dfa_core
    assert "dalton_cnhk" not in dfa_core
    assert "`cn-hk`" not in dfa_core
    assert "公开公告通道" in dfa_core
    assert "公开公告检索" in dfa_core

    # 3. Post-retirement: humanoid-robot never emits legacy bridge calls;
    #    connector capability selects `dalton_community.x_timeline` vs gap notice.
    _set_profile_env(monkeypatch, "everflow")
    ev_caps = effective_capabilities(profile=DeploymentProfile.EVERFLOW)
    hrw_with_comm = ca_mod.assemble_text(hrw_raw, path=hrw_path, capabilities=ev_caps)
    assert "researchdata." not in hrw_with_comm
    assert "community(route=" not in hrw_with_comm
    assert "时间线用 `dalton_community.x_timeline`" in hrw_with_comm

    hrw_without_comm = ca_mod.assemble_text(
        hrw_raw,
        path=hrw_path,
        capabilities=ev_caps - {CapabilityId.COMMUNITY_SOURCES},
    )
    assert "researchdata." not in hrw_without_comm
    assert "community(route=" not in hrw_without_comm
    assert "dalton_community.x_timeline" not in hrw_without_comm
    assert "当前工作区未挂载 `dalton_community`，跳过 `x_timeline`" in hrw_without_comm


# ---------------------------------------------------------------------------
# Round 4 regression tests (Codex R3 items 1-8 + Lead decisions)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_standard_sandbox_weekly_plan_without_host_env_or_src_dalton(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Codex R3 Row 5 (High) + Lead decision #1:
    1. Host `tool_overlay.install_tool_modules()` stamps server-resolved `dalton_profile`
       into workspace `mcp_client_config.json`, and `_compute_builtin_remote_config_hash()`
       invalidates warm overlays on profile changes.
    2. In a standard sandbox subprocess (NO host profile env vars, NO `src.dalton`
       importable, ONLY `PTC_WORKSPACE_CONFIG` pointing to workspace `mcp_client_config.json`):
       - Unstamped config fails closed to `core` (dedicated Everflow servers unavailable).
       - Stamped `everflow` with dedicated servers emits dedicated calls.
       - Stamped `core` never emits legacy or Everflow connectors.
    """
    import os
    import subprocess
    from types import SimpleNamespace

    from harness.core.mcp_registry import MCPRegistry
    from harness.core.paths import SandboxLayout
    import io
    import tarfile

    from harness.core.mcp_schema import MCPToolInfo
    from harness.core.project_context import ProjectContext
    from harness.core.sandbox import assets as assets_mod
    from harness.core.sandbox import tool_overlay as overlay_mod
    from harness.core.sandbox.asset_installer import AssetInstaller
    from harness.core.sandbox.runtime import ExecResult, SandboxRuntime
    from harness.core.sandbox.sandbox import Sandbox
    from harness.core.tool_generator import ToolFunctionGenerator

    # 1) Verify tool_overlay stamps dalton_profile (and does not stamp dalton_cutover_state) into wsConfig
    for exp_profile in ("everflow", "core"):
        _set_profile_env(monkeypatch, exp_profile)
        sb = create_autospec(Sandbox, instance=True)
        sb._work_dir = "/workspace"
        sb.layout = SandboxLayout(sb._work_dir)
        sb.asset_installer = AssetInstaller()
        sb.runtime = create_autospec(SandboxRuntime, instance=True)
        sb.config = SimpleNamespace(
            mcp=SimpleNamespace(
                servers=[
                    SimpleNamespace(
                        name="dalton_alphaengine",
                        enabled=True,
                        transport="http",
                        url="http://127.0.0.1:8951/mcp/alphaengine",
                        source="builtin",
                        auth=None,
                    )
                ]
            )
        )
        sb._builtin_servers.return_value = sb.config.mcp.servers
        sb.adownload_file_bytes.return_value = None
        tool_gen = create_autospec(ToolFunctionGenerator, instance=True)
        tool_gen.compose_mcp_client_code.return_value = ""
        tool_gen.generate_client_config.return_value = {
            "servers": {"dalton_alphaengine": {"transport": "http"}}
        }
        tool_gen.generate_workspace_tool_config.return_value = {
            "schema_version": 1,
            "servers": {"dalton_alphaengine": {"enabled": True}},
        }
        tool_gen.generate_tool_module.return_value = ""
        tool_gen.generate_tool_documentation.return_value = ""
        sb.tool_generator = tool_gen
        sb._exec_call.return_value = ExecResult(
            stdout=json.dumps(
                {
                    "status": "ok",
                    "unionVersion": 1,
                    "configVersion": 1,
                    "unionServers": ["dalton_alphaengine"],
                }
            ),
            stderr="",
            exit_code=0,
        )
        reg = create_autospec(MCPRegistry, instance=True)
        reg.get_all_tools.return_value = {
            "dalton_alphaengine": [
                MCPToolInfo(
                    name="search_library",
                    description="Search library.",
                    input_schema={},
                    server_name="dalton_alphaengine",
                )
            ]
        }
        reg.failed_builtin_remote = {}
        await overlay_mod.install_tool_modules(
            sb,
            project=ProjectContext("ws-1", "proj-1"),
            mcp_registry=reg,
        )
        archive = sb._upload_call.await_args_list[0].args[0]
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
            index_fp = tar.extractfile("index.json")
            assert index_fp is not None
            union_args = json.loads(index_fp.read().decode("utf-8"))["args"]
        assert union_args["wsConfig"]["dalton_profile"] == exp_profile
        assert "dalton_cutover_state" not in union_args["wsConfig"]

    # Verify remote built-in hash depends on dalton_profile (changes on everflow <-> core).
    sb_hash = create_autospec(Sandbox, instance=True)
    sb_hash._builtin_servers.return_value = [
        SimpleNamespace(
            name="dalton_alphaengine",
            enabled=True,
            transport="http",
            url="http://127.0.0.1:8951/mcp/alphaengine",
            auth=None,
        )
    ]
    _set_profile_env(monkeypatch, "everflow")
    h_ef = assets_mod._compute_builtin_remote_config_hash(sb_hash)
    _set_profile_env(monkeypatch, "core")
    h_core = assets_mod._compute_builtin_remote_config_hash(sb_hash)
    assert h_ef and h_core
    assert h_ef != h_core

    # 2) Run real weekly `plan` scripts in a clean standard-sandbox subprocess
    #    (NO host cutover/profile env vars, NO `src.dalton` importable)
    def _run_sandbox_plan(script_rel: str, cli_args: list[str], mcp_cfg: dict[str, Any]) -> dict[str, Any]:
        cfg_file = tmp_path / f"mcp_{abs(hash((script_rel, json.dumps(mcp_cfg, sort_keys=True))))}.json"
        cfg_file.write_text(json.dumps(mcp_cfg), encoding="utf-8")
        # Minimal clean env mimicking a standard sandbox container
        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tmp_path),
            "PTC_WORKSPACE_CONFIG": str(cfg_file),
        }
        # Confirm `src.dalton` is NOT importable in this subprocess environment
        probe_src = subprocess.run(
            [sys.executable, "-I", "-c", "import src.dalton"],
            cwd=str(tmp_path),
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert probe_src.returncode != 0, "Test must run without importable src.dalton"

        proc = subprocess.run(
            [sys.executable, "-I", str(REPO_ROOT / script_rel), *cli_args],
            cwd=str(tmp_path),
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, f"{script_rel} failed: {proc.stdout}\n{proc.stderr}"
        return json.loads(proc.stdout)

    hrw_rel = "plugins/dalton/skills/dalton-humanoid-robot-weekly/scripts/humanoid_robot_weekly.py"
    mw_rel = "plugins/dalton/skills/dalton-mark-weekly-newenergy/scripts/mark_weekly.py"

    # (a) Unstamped workspace config with ONLY retired `researchdata` -> unavailable (never legacy!)
    hrw_unstamped = _run_sandbox_plan(
        hrw_rel,
        ["--json", "plan", "--as-of", "2026-11-29"],
        {"schema_version": 1, "servers": {"researchdata": {"enabled": True}}},
    )
    assert hrw_unstamped["tool_calls"]["x_timeline"][0].get("unavailable") is True
    assert "route" not in hrw_unstamped["tool_calls"]["x_timeline"][0]

    mw_unstamped = _run_sandbox_plan(
        mw_rel,
        ["--workspace-dir", str(tmp_path), "--json", "plan", "--end", "2026-11-29"],
        {"schema_version": 1, "servers": {"researchdata": {"enabled": True}}},
    )
    assert mw_unstamped["alphaengine"][0]["call"].get("unavailable") is True
    assert "route" not in mw_unstamped["alphaengine"][0]["call"]
    assert mw_unstamped["get_document"].get("unavailable") is True
    assert "call" not in mw_unstamped["get_document"]

    # (b) Unstamped config without importable src.dalton fails closed to `core`:
    #     Everflow commercial connectors stay unavailable while public `dalton_sec` remains allowed.
    hrw_unstamped_b4 = _run_sandbox_plan(
        hrw_rel,
        ["--json", "plan", "--as-of", "2026-11-29"],
        {"schema_version": 1, "servers": {"dalton_community": {"enabled": True}, "dalton_sec": {"enabled": True}}},
    )
    assert hrw_unstamped_b4["tool_calls"]["x_timeline"][0].get("unavailable") is True
    assert "route" not in hrw_unstamped_b4["tool_calls"]["x_timeline"][0]

    ct_script = REPO_ROOT / "plugins/dalton/skills/dalton-conventions/scripts/connector_transport.py"
    unstamped_cfg_path = tmp_path / ".agents" / "tools" / "mcp_client_config.json"
    unstamped_cfg_path.parent.mkdir(parents=True, exist_ok=True)
    unstamped_cfg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "servers": {"dalton_community": {"enabled": True}, "dalton_sec": {"enabled": True}},
            }
        ),
        encoding="utf-8",
    )
    ct_probe = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import importlib.util, json; "
                f"spec = importlib.util.spec_from_file_location('ct', {str(ct_script)!r}); "
                "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
                "print(json.dumps({"
                "'profile': mod._resolve_profile_name(), "
                "'sec': mod.resolve_batch4_plan_entry('dalton_sec'), "
                "'comm': mod.resolve_batch4_plan_entry('dalton_community'), "
                "'active': mod.is_batch4_server_active()"
                "}))"
            ),
        ],
        cwd=str(tmp_path),
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert ct_probe.returncode == 0, f"connector_transport probe failed: {ct_probe.stderr}"
    ct_probe_out = json.loads(ct_probe.stdout)
    assert ct_probe_out == {
        "profile": "core",
        "sec": "dedicated",
        "comm": "unavailable",
        "active": False,
    }

    # (c) Stamped everflow with only retired `researchdata` -> unavailable (never legacy!)
    hrw_rollback = _run_sandbox_plan(
        hrw_rel,
        ["--json", "plan", "--as-of", "2026-11-29"],
        {
            "schema_version": 1,
            "dalton_profile": "everflow",
            "servers": {
                "researchdata": {"enabled": True},
            },
        },
    )
    assert hrw_rollback["tool_calls"]["x_timeline"][0].get("unavailable") is True
    assert "route" not in hrw_rollback["tool_calls"]["x_timeline"][0]

    # (d) Stamped everflow (without dalton_cutover_state) with dedicated servers -> dedicated calls!
    hrw_b4 = _run_sandbox_plan(
        hrw_rel,
        ["--json", "plan", "--as-of", "2026-11-29"],
        {
            "schema_version": 1,
            "dalton_profile": "everflow",
            "servers": {"dalton_community": {"enabled": True}},
        },
    )
    assert hrw_b4["tool_calls"]["x_timeline"][0].get("connector") == "dalton_community"
    assert hrw_b4["tool_calls"]["x_timeline"][0].get("tool") == "x_timeline"
    assert hrw_b4["tool_calls"]["x_timeline"][0].get("unavailable") is not True

    mw_b4 = _run_sandbox_plan(
        mw_rel,
        ["--workspace-dir", str(tmp_path), "--json", "plan", "--end", "2026-11-29"],
        {
            "schema_version": 1,
            "dalton_profile": "everflow",
            "servers": {"dalton_alphaengine": {"enabled": True}},
        },
    )
    assert mw_b4["alphaengine"][0]["call"]["server"] == "dalton_alphaengine"
    assert mw_b4["alphaengine"][0]["call"]["tool"] == "search_library"
    assert mw_b4["get_document"]["server"] == "dalton_alphaengine"
    assert mw_b4["get_document"]["tool"] == "get_document"

    # (e) Stamped core (without dalton_cutover_state) -> unavailable (never legacy, never Everflow)
    hrw_core = _run_sandbox_plan(
        hrw_rel,
        ["--json", "plan", "--as-of", "2026-11-29"],
        {
            "schema_version": 1,
            "dalton_profile": "core",
            "servers": {"dalton_sec": {"enabled": True}},
        },
    )
    assert hrw_core["tool_calls"]["x_timeline"][0].get("unavailable") is True


def test_r4_core_discord_history_gating_and_package_export(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Lane 277 Step 3: Core mounts `dalton_discord_history` / `dalton-discord-history` iff
    `CHANNEL_DISCORD` is enabled and `DALTON_DISCORD_HISTORY_MCP_URL` is a valid HTTP(S) URL
    (default empty URL stays unmounted), and `package_release.sh` / `check_core_release_package.py`
    ship and scan `plugins/dalton_discord_history` as a public plugin."""
    import subprocess
    from src.dalton.capabilities import (
        is_bundled_plugin_enabled_by_capability,
        is_mcp_server_enabled_by_capability,
    )

    _set_profile_env(monkeypatch, "core")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "true")

    # Default empty URL in Core -> unmounted
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is False

    # Valid DALTON_DISCORD_HISTORY_MCP_URL + CHANNEL_DISCORD -> mounted in Core
    monkeypatch.setenv(
        "DALTON_DISCORD_HISTORY_MCP_URL", "https://channel-gateway.example.com/mcp/discord-history"
    )
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is True
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is True

    # CHANNEL_DISCORD off -> unmounted even with valid URL
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "false")
    assert is_mcp_server_enabled_by_capability("dalton_discord_history") is False
    assert is_bundled_plugin_enabled_by_capability("dalton-discord-history") is False

    export_dir = tmp_path / "core_pkg_r4"
    proc = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "scripts/standalone/package_release.sh"),
            "--ref",
            "HEAD",
            "--output",
            str(export_dir),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"package_release.sh failed:\n{proc.stdout}\n{proc.stderr}"
    assert (export_dir / "plugins" / "dalton_discord_history").is_dir()

    checker = _load_module(
        "_r4_core_pkg_checker",
        REPO_ROOT / "scripts/dalton/ops/check_core_release_package.py",
    )
    clean_rep = checker.check_core_release_package(repo_root=REPO_ROOT, export_dir=export_dir)
    assert clean_rep.ok is True
    assert "plugins/dalton_discord_history" not in checker.EXPORT_FORBIDDEN_PATHS
    assert "plugins/dalton_discord_history" in checker.PUBLIC_MIGRATED_SOURCE_DIRS
    assert "plugins/dalton_discord_history" in checker.EXPORT_MIGRATED_TARGETS


def test_r4_content_assembly_b4_partial_and_zero_commercial_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R3 Row 10 (Medium):
    Individual connector capabilities gate each tool's instructions:
    - Partial mount (only `dalton_alphaengine` discovered): humanoid-robot-weekly keeps
      `dalton_alphaengine.get_document`, hides unmounted `dalton_community.x_timeline` behind a
      gap notice, and NEVER emits retired legacy calls.
    - Zero commercial connectors discovered (only public `dalton_sec` + `dalton_discord_history`):
      humanoid-robot-weekly emits gap notices for both AlphaEngine and Community and NEVER falls
      back to retired legacy `research(route="alphaengine", ...)` or `community(route="x-timeline", ...)`.
    """
    from src.dalton.profile import DeploymentProfile

    hrw_path = REPO_ROOT / "plugins/dalton/skills/dalton-humanoid-robot-weekly/SKILL.md"
    hrw_raw = hrw_path.read_text(encoding="utf-8")

    _set_profile_env(monkeypatch, "everflow")
    ev_caps = effective_capabilities(profile=DeploymentProfile.EVERFLOW)

    # 1. Partial discovery: ONLY dalton_alphaengine mounted (dalton_community absent)
    partial = ca_mod.assemble_text(
        hrw_raw,
        path=hrw_path,
        capabilities=ev_caps,
        discovered_servers={
            "dalton_alphaengine": {"enabled": True, "tools": ["search_library", "get_document"]},
        },
    )
    assert "dalton_alphaengine.get_document" in partial
    assert "dalton_community.x_timeline" not in partial
    assert "未挂载 `dalton_community`" in partial
    assert 'route="x-timeline"' not in partial
    assert 'route="alphaengine"' not in partial

    # 2. Zero commercial connectors (only dalton_sec + dalton_discord_history)
    zero_comm = ca_mod.assemble_text(
        hrw_raw,
        path=hrw_path,
        capabilities=ev_caps,
        discovered_servers={
            "dalton_sec": {"enabled": True, "tools": ["list_filings"]},
            "dalton_discord_history": {"enabled": True, "tools": ["research"]},
        },
    )
    assert "dalton_alphaengine.get_document" not in zero_comm
    assert "dalton_community.x_timeline" not in zero_comm
    assert "未挂载 `dalton_alphaengine`" in zero_comm
    assert "未挂载 `dalton_community`" in zero_comm
    assert 'route="x-timeline"' not in zero_comm
    assert 'route="alphaengine"' not in zero_comm

    # 2b. `dalton-thesis-delta` follows discovered independent connectors (no legacy bridge required)
    td_skill_path = REPO_ROOT / "plugins/dalton/skills/dalton-thesis-delta/SKILL.md"
    td_raw = td_skill_path.read_text(encoding="utf-8")
    td_thr_path = REPO_ROOT / "plugins/dalton/skills/dalton-thesis-delta/config/default-thresholds.json"
    td_thr_raw = td_thr_path.read_text(encoding="utf-8")
    td_partial = ca_mod.assemble_text(
        td_raw,
        path=td_skill_path,
        capabilities=ev_caps,
        discovered_servers={
            "dalton_alphaengine": {"enabled": True, "tools": ["search_library", "get_document"]},
        },
    )
    assert "scripts/collect.py" in td_partial
    assert "collect.py commit" in td_partial
    assert "公开新闻与公开披露" in td_partial
    td_thr_partial = json.loads(
        ca_mod.assemble_text(
            td_thr_raw,
            path=td_thr_path,
            capabilities=ev_caps,
            discovered_servers={
                "dalton_alphaengine": {"enabled": True, "tools": ["search_library", "get_document"]},
            },
        )
    )
    assert "_skip_sellside_library" not in td_thr_partial

    td_zero = ca_mod.assemble_text(
        td_raw,
        path=td_skill_path,
        capabilities=ev_caps,
        discovered_servers={
            "dalton_sec": {"enabled": True, "tools": ["list_filings"]},
            "dalton_discord_history": {"enabled": True, "tools": ["research"]},
        },
    )
    assert "scripts/collect.py" not in td_zero
    assert "collect.py commit" not in td_zero
    assert "公开新闻与公开披露" in td_zero

    # 2c. `dalton-bullbear-tracker/config/*.json` prunes `alphaengine` and `x` from the
    #     discovery-filtered capability set (`sec` keeps its config value):
    #     `sources.x` is False when `dalton_community` is not discovered and True when it is discovered.
    for cfg_name, explicit_x in (("META.json", False), ("ANT.json", True)):
        bbt_cfg_path = REPO_ROOT / "plugins/dalton/skills/dalton-bullbear-tracker/config" / cfg_name
        bbt_cfg_raw = bbt_cfg_path.read_text(encoding="utf-8")
        bbt_cfg_no_comm = json.loads(
            ca_mod.assemble_text(
                bbt_cfg_raw,
                path=bbt_cfg_path,
                capabilities=ev_caps,
                discovered_servers={
                    "dalton_alphaengine": {"enabled": True, "tools": ["search_library", "get_document"]},
                    "dalton_sec": {"enabled": True, "tools": ["list_filings"]},
                },
            )
        )
        assert bbt_cfg_no_comm["sources"]["x"] is False
        assert bbt_cfg_no_comm["sources"].get("alphaengine", True) is True
        assert "_dalton_cap_alphaengine" not in bbt_cfg_no_comm
        assert bbt_cfg_no_comm["sources"].get("sec", True) is True

        bbt_cfg_with_comm = json.loads(
            ca_mod.assemble_text(
                bbt_cfg_raw,
                path=bbt_cfg_path,
                capabilities=ev_caps,
                discovered_servers={
                    "dalton_alphaengine": {"enabled": True, "tools": ["search_library", "get_document"]},
                    "dalton_community": {"enabled": True, "tools": ["x_timeline"]},
                    "dalton_sec": {"enabled": True, "tools": ["list_filings"]},
                },
            )
        )
        if explicit_x:
            assert bbt_cfg_with_comm["sources"]["x"] is True
        else:
            assert bbt_cfg_with_comm["sources"].get("x", True) is True
            assert "x" not in bbt_cfg_with_comm["sources"]
        assert bbt_cfg_with_comm["sources"].get("alphaengine", True) is True
        assert "_dalton_cap_alphaengine" not in bbt_cfg_with_comm
        assert bbt_cfg_with_comm["sources"].get("sec", True) is True

        # No dedicated connector discovered: `sec` is off too, so collect does not stop on a missing transport.
        bbt_cfg_none = json.loads(
            ca_mod.assemble_text(bbt_cfg_raw, path=bbt_cfg_path, capabilities=ev_caps, discovered_servers={})
        )
        assert bbt_cfg_none["sources"]["sec"] is False
        assert bbt_cfg_none["sources"]["x"] is False

    # 3. Legacy `researchdata` alone in discovered_servers never re-enables legacy bridge calls
    steady = ca_mod.assemble_text(
        hrw_raw,
        path=hrw_path,
        capabilities=ev_caps,
        discovered_servers={"researchdata": {"enabled": True, "tools": ["research", "community"]}},
    )
    assert 'research(route="alphaengine"' not in steady
    assert 'route="x-timeline"' not in steady


def test_r5_short_screen_four_dimensions_public_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R4 Medium (post-retirement):
    `dalton-short-screen/references/four-dimensions.md` never emits retired legacy bridge syntax
    (`researchdata.`, `route=`, `macro(route=`); `community_sources` capability
    selects dedicated `dalton_community.*` calls vs public `WebSearch` / `x_search` fallbacks.
    """
    from src.dalton.profile import DeploymentProfile

    fd_path = REPO_ROOT / "plugins/dalton/skills/dalton-short-screen/references/four-dimensions.md"
    fd_raw = fd_path.read_text(encoding="utf-8")

    # 1. Without `dalton_community` discovered: narrows to public fallback
    _set_profile_env(monkeypatch, "everflow")
    ev_caps = effective_capabilities(profile=DeploymentProfile.EVERFLOW)
    assert CapabilityId.COMMUNITY_SOURCES in ev_caps
    without_discovered_comm = ca_mod.assemble_text(
        fd_raw,
        path=fd_path,
        capabilities=ev_caps,
        discovered_servers={
            "dalton_sec": {"enabled": True, "tools": ["list_filings", "get_company_facts"]},
        },
    )
    for legacy in ("researchdata.", "route=", "macro(route=", "dalton_community."):
        assert legacy not in without_discovered_comm
    assert "Blind OR Glassdoor OR PayScale OR Levels.fyi OR WARN layoffs" in without_discovered_comm
    assert 'x_search(query=\'"{COMPANY}" (fraud OR short OR "red flag")\'' in without_discovered_comm

    without_comm_cap = ca_mod.assemble_text(
        fd_raw,
        path=fd_path,
        capabilities=ev_caps - {CapabilityId.COMMUNITY_SOURCES},
        discovered_servers={
            "dalton_community": {"enabled": True, "tools": ["employee", "x_timeline", "last30days"]},
        },
    )
    for legacy in ("researchdata.", "route=", "macro(route=", "dalton_community."):
        assert legacy not in without_comm_cap
    assert "Blind OR Glassdoor OR PayScale OR Levels.fyi OR WARN layoffs" in without_comm_cap
    assert 'x_search(query=\'"{COMPANY}" (fraud OR short OR "red flag")\'' in without_comm_cap

    # 2. Legacy `researchdata` alone in discovered_servers (no `dalton_community`) -> public fallback, never legacy bridge
    with_rd = ca_mod.assemble_text(
        fd_raw,
        path=fd_path,
        capabilities=ev_caps,
        discovered_servers={
            "researchdata": {"enabled": True, "tools": ["research", "finance", "community"]},
        },
    )
    for legacy in ("researchdata.", "route=", "macro(route=", "dalton_community."):
        assert legacy not in with_rd
    assert "Blind OR Glassdoor OR PayScale OR Levels.fyi OR WARN layoffs" in with_rd
    assert 'x_search(query=\'"{COMPANY}" (fraud OR short OR "red flag")\'' in with_rd

    # 3. With `dalton_community` discovered: `community_sources` selects `dalton_community.*`
    b4_with_comm = ca_mod.assemble_text(
        fd_raw,
        path=fd_path,
        capabilities=ev_caps,
        discovered_servers={
            "dalton_community": {"enabled": True, "tools": ["employee", "x_timeline", "last30days"]},
        },
    )
    assert 'dalton_community.employee(operation="blind"' in b4_with_comm
    assert 'dalton_community.x_timeline(operation="search"' in b4_with_comm
    assert 'dalton_community.last30days(operation="search"' in b4_with_comm
    for legacy in ("researchdata.", "route=", "macro(route="):
        assert legacy not in b4_with_comm

    # 4. Core profile -> public fallback, zero proprietary connectors or legacy bridge syntax
    _set_profile_env(monkeypatch, "core")
    core_caps = effective_capabilities(profile=DeploymentProfile.CORE)
    core_rendered = ca_mod.assemble_text(fd_raw, path=fd_path, capabilities=core_caps)
    for legacy in ("dalton_community.", "researchdata.", "route=", "macro(route="):
        assert legacy not in core_rendered
    assert "Blind OR Glassdoor OR PayScale OR Levels.fyi OR WARN layoffs" in core_rendered
    assert 'x_search(query=\'"{COMPANY}" (fraud OR short OR "red flag")\'' in core_rendered


def test_package_release_strips_everflow_capability_expressions(tmp_path: Path) -> None:
    """Core release packaging evaluates DALTON_CAP expressions against EVERFLOW_ONLY_CAPABILITIES:
    - Everflow-only false (`alphaengine|sales_notes`) -> keeps ELSE (`B`) and drops `A` + markers;
    - Core-available (`company_wiki`, `fund_automations`) -> keeps body & runtime toggle;
    - Everflow-only negated true (`!tmtb`) -> keeps `D` and strips markers;
    - Mixed OR (`company_wiki|sales_notes`) drops Everflow terms; mixed AND (`company_wiki,sales_notes`) strips;
    - Agent frontmatter `preferred_connectors` keeps only connectors whose plugin directory exists under exported `plugins/`.
    """
    import subprocess
    from src.server.services.subagents.frontmatter import load_frontmatter

    pkg_sh = (REPO_ROOT / "scripts/standalone/package_release.sh").read_text(encoding="utf-8")
    assert "STRIP_EXPRS" not in pkg_sh
    m = re.search(r'python3 - "\$\{EXPORT_ROOT\}/plugins" <<\'PY\'\n(.*?)\nPY', pkg_sh, re.DOTALL)
    assert m is not None

    skill_dir = tmp_path / "plugins" / "dalton" / "skills" / "dalton-cap-expr-regression"
    skill_dir.mkdir(parents=True)
    for shipped_plugin in ("dalton_sec", "dalton_macro", "dalton_research_all", "dalton_company_wiki"):
        (tmp_path / "plugins" / shipped_plugin).mkdir(parents=True, exist_ok=True)
    doc = skill_dir / "SKILL.md"
    doc.write_text(
        "\n".join(
            [
                "1:<!-- DALTON_CAP:alphaengine|sales_notes -->A<!-- DALTON_CAP_ELSE -->B<!-- /DALTON_CAP -->",
                "2:<!-- DALTON_CAP:company_wiki -->C<!-- /DALTON_CAP -->",
                "3:<!-- DALTON_CAP:!tmtb -->D<!-- /DALTON_CAP -->",
                "4:<!-- DALTON_CAP:company_wiki|sales_notes -->E<!-- /DALTON_CAP -->",
                "5:<!-- DALTON_CAP:company_wiki,sales_notes -->F<!-- /DALTON_CAP -->",
                "6:<!-- DALTON_CAP:fund_automations -->G<!-- DALTON_CAP_ELSE -->H<!-- /DALTON_CAP -->",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    agents_dir = tmp_path / "plugins" / "dalton" / "agents"
    agents_dir.mkdir(parents=True)
    exported_ev = agents_dir / "dalton-evidence.md"
    exported_ev.write_text(
        (REPO_ROOT / "plugins/dalton/agents/dalton-evidence.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    subprocess.run(
        [sys.executable, "-c", m.group(1), str(tmp_path / "plugins")],
        cwd=str(REPO_ROOT),
        check=True,
        capture_output=True,
        text=True,
    )

    lines = doc.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "1:B"
    assert lines[1] == "2:<!-- DALTON_CAP:company_wiki -->C<!-- /DALTON_CAP -->"
    assert lines[2] == "3:D"
    assert lines[3] == "4:<!-- DALTON_CAP:company_wiki -->E<!-- /DALTON_CAP -->"
    assert lines[4] == "5:"
    assert lines[5] == "6:<!-- DALTON_CAP:fund_automations -->G<!-- DALTON_CAP_ELSE -->H<!-- /DALTON_CAP -->"
    assert ca_mod.assemble_text(lines[1], path=doc, capabilities=frozenset({CapabilityId.COMPANY_WIKI})) == "2:C"
    assert ca_mod.assemble_text(lines[1], path=doc, capabilities=frozenset()) == "2:"
    assert ca_mod.assemble_text(lines[5], path=doc, capabilities=frozenset({CapabilityId.FUND_AUTOMATIONS})) == "6:G"
    assert ca_mod.assemble_text(lines[5], path=doc, capabilities=frozenset()) == "6:H"

    ev_text = exported_ev.read_text(encoding="utf-8")
    ev_meta, _ev_body = load_frontmatter(ev_text)
    assert ev_meta["preferred_connectors"] == [
        "dalton_sec",
        "dalton_macro",
        "dalton_research_all",
        "dalton_company_wiki",
    ]
    for leaked in (
        "dalton_alphaengine",
        "dalton_guidepoint",
        "dalton_sales_notes",
        "dalton_tmtb",
        "dalton_funda_ai",
        "dalton_estimates",
        "dalton_cnhk",
        "dalton_market_regime",
        "dalton_community",
    ):
        assert leaked not in ev_text
