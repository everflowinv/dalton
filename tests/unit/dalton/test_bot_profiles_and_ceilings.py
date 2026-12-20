"""Round 3/4 coverage: bot profile hiding (422), tool ceilings on Dalton paths,
and all three Dalton market_data plugin declarations."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import create_autospec, patch

import openpyxl
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langgraph.graph.state import CompiledStateGraph

from harness.agent import parts
from harness.agent.agent import AgentBuilder
from harness.agent.subagents.ceiling import ToolCeiling, turn_reach
from harness.config import plugins
from harness.config.agent import AgentConfig, LLMConfig
from harness.config.core import (
    DaytonaConfig,
    FilesystemConfig,
    LoggingConfig,
    MCPConfig,
    SandboxConfig,
    SecurityConfig,
)
from harness.core.mcp_registry import MCPRegistry
from harness.core.sandbox.asset_gate import AssetGate
from harness.core.sandbox.drive_mount import NO_DRIVE
from harness.core.sandbox.sandbox import Sandbox
from src.dalton.tools import model_audit_tools as mat
from tests.conftest import create_test_app
from tests.unit.dalton.test_model_audit_and_p1_ledger import _make_backend_autospec
from tests.unit.harness.agent.test_tool_ceiling_reach import finance
from tests.unit.server.app.test_bots_routes import BOT_ID, SERVICE, _bot_row

REPO_ROOT = Path(__file__).resolve().parents[3]
THREE_MARKET_DATA_PLUGINS = ("dalton_macro", "dalton_sec", "dalton_research_all")


@pytest_asyncio.fixture
async def bots_client():
    from src.server.app.bots import router

    app = create_test_app(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.mark.asyncio
async def test_post_and_patch_bot_reject_general_profile_with_422(bots_client):
    with (
        patch(f"{SERVICE}.user_feature_enabled", autospec=True) as user_feature_enabled,
        patch(f"{SERVICE}.get_or_create_home_workspace", autospec=True) as home_ws,
        patch(f"{SERVICE}.bots_db.get_bot", autospec=True) as get_bot,
        patch(f"{SERVICE}.bots_db.insert_bot", autospec=True) as insert_bot,
        patch(f"{SERVICE}.bots_db.update_bot", autospec=True) as update_bot,
    ):
        user_feature_enabled.return_value = True
        home_ws.return_value = {"workspace_id": "ws-home"}
        get_bot.return_value = _bot_row()
        post_resp = await bots_client.post(
            "/api/v1/bots",
            json={
                "name": "Alpha",
                "handle": "alpha",
                "description": "Track equities",
                "settings": {"profile": "general"},
            },
        )
        patch_resp = await bots_client.patch(
            f"/api/v1/bots/{BOT_ID}",
            json={"settings": {"profile": "general"}},
        )

    assert post_resp.status_code == 422
    assert post_resp.json()["detail"]["type"] == "unknown_profile"
    assert post_resp.json()["detail"]["field"] == "profile"
    insert_bot.assert_not_awaited()

    assert patch_resp.status_code == 422
    assert patch_resp.json()["detail"]["type"] == "unknown_profile"
    assert patch_resp.json()["detail"]["field"] == "profile"
    update_bot.assert_not_awaited()


def test_web_tool_ceiling_off_omits_x_search_from_main_agent():
    config = AgentConfig(
        llm=LLMConfig(name="gpt-6.2-sol"),
        security=SecurityConfig(),
        logging=LoggingConfig(),
        sandbox=SandboxConfig(daytona=DaytonaConfig(api_key="test")),
        mcp=MCPConfig(),
        filesystem=FilesystemConfig(),
        x_search_enabled=True,
    )
    llm = GenericFakeChatModel(messages=iter([]))
    sandbox = create_autospec(Sandbox, instance=True)
    sandbox.working_dir = "/home/workspace"
    sandbox.assets = AssetGate()
    sandbox.drive = NO_DRIVE
    sandbox.mounts_livefs = False
    sandbox.livefs = None
    sandbox.history = None
    sandbox.sandbox_id = "sb-x"
    sandbox.runtime = None
    sandbox.call_filer = None
    sandbox.paid_calls = None
    sandbox.livefs_lost = False
    sandbox.config = config
    mcp_registry = create_autospec(MCPRegistry, instance=True)
    mcp_registry.get_all_tools.return_value = {}
    mcp_registry.connectors = {}

    with (
        patch.object(AgentConfig, "get_llm_client", return_value=llm),
        patch("harness.agent.middleware.compaction.compact.create_llm", return_value=llm),
        patch("harness.agent.agent.create_agent", autospec=True) as create_agent_mock,
    ):
        create_agent_mock.return_value = create_autospec(CompiledStateGraph, instance=True)
        AgentBuilder(config).build(
            llm=llm,
            thread_id="t-x-on",
            sandbox=sandbox,
            mcp_registry=mcp_registry,
            tool_ceiling=None,
        )
        AgentBuilder(config).build(
            llm=llm,
            thread_id="t-x-off",
            sandbox=sandbox,
            mcp_registry=mcp_registry,
            tool_ceiling=ToolCeiling.of(["web"], None),
        )

    on_names = {getattr(t, "name", "") for t in create_agent_mock.call_args_list[0].kwargs["tools"]}
    off_names = {getattr(t, "name", "") for t in create_agent_mock.call_args_list[1].kwargs["tools"]}
    assert "x_search" in on_names
    assert "x_search" not in off_names


def _write_minimal_sec_workbook(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - NVDA"
    ws["A1"] = "($ mm)"
    ws["B1"] = "3Q26"
    ws["C1"] = "Notes"
    ws["A2"] = "Revenue"
    ws["B2"] = 35082.0
    ws["C2"] = "< 10-Q Three Months Ended September 30, 2026"
    wb.save(path)


@pytest.mark.asyncio
async def test_market_data_ceiling_gates_dalton_sec_in_check_model_numbers(tmp_path: Path):
    from src.dalton.tools.model_audit_tools import _fetch_default_sec_facts

    model_file = tmp_path / "model" / "NVDA-model.xlsx"
    _write_minimal_sec_workbook(model_file)
    (tmp_path / "research").mkdir(parents=True, exist_ok=True)
    backend = _make_backend_autospec(tmp_path)

    sec_fetcher_on = create_autospec(_fetch_default_sec_facts, return_value=([], None))
    with (
        parts.scope(None, ceiling=None),
        patch.object(mat, "is_mcp_server_enabled_by_capability", autospec=True, return_value=True),
    ):
        res_on = await mat.run_check_model_numbers(
            model_path="model/NVDA-model.xlsx",
            ticker="NVDA",
            research_dir="research",
            backend=backend,
            sec_fetcher=sec_fetcher_on,
            provenance_records={},
            mode="initial",
        )

    assert res_on["ok"] is True
    sec_fetcher_on.assert_awaited_once_with("NVDA")
    assert "dalton_sec" in (res_on.get("sources_enabled") or [])

    sec_fetcher_off = create_autospec(_fetch_default_sec_facts, return_value=([], None))
    with (
        parts.scope(None, ceiling=ToolCeiling.of(["market_data"], None)),
        patch.object(mat, "is_mcp_server_enabled_by_capability", autospec=True, return_value=True),
    ):
        facts, reason = await _fetch_default_sec_facts("NVDA")
        res_off = await mat.run_check_model_numbers(
            model_path="model/NVDA-model.xlsx",
            ticker="NVDA",
            research_dir="research",
            backend=backend,
            sec_fetcher=sec_fetcher_off,
            provenance_records={},
            mode="initial",
        )

    assert facts == []
    assert reason == "dalton_sec capability disabled"
    assert res_off["ok"] is True
    sec_fetcher_off.assert_not_awaited()
    assert "dalton_sec" not in (res_off.get("sources_enabled") or [])


@finance
def test_all_three_dalton_plugins_declare_and_respect_market_data_tool_word(deploy):
    deploy("finance")
    for name in THREE_MARKET_DATA_PLUGINS:
        manifest = json.loads(
            (REPO_ROOT / "plugins" / name / "plugin.json").read_text(encoding="utf-8")
        )
        assert (
            manifest["extensions"]["ai.langalpha"]["servers"][name]["tool_word"]
            == "market_data"
        )

    plugins._accepted.cache_clear()
    try:
        with (
            patch(
                "src.dalton.capabilities.is_mcp_server_enabled_by_capability",
                return_value=True,
            ),
            patch(
                "src.dalton.capabilities.is_bundle_enabled",
                return_value=True,
            ),
        ):
            words = plugins.server_tool_words()
            bundled_names = {s.name for s in plugins.bundled_mcp_servers()}
            for name in THREE_MARKET_DATA_PLUGINS:
                assert name in bundled_names, name
                assert words.get(name) == "market_data", name
            reach = turn_reach(
                {**dict.fromkeys(THREE_MARKET_DATA_PLUGINS), "other": None},
                ToolCeiling.of(["market_data"], None),
            )
            assert reach is not None
            for name in THREE_MARKET_DATA_PLUGINS:
                assert name not in reach
            assert "other" in reach
    finally:
        plugins._accepted.cache_clear()


@finance
def test_general_profile_scopes_dalton_tools_subagent_and_watchlist_market_data_gate(
    deploy,
    tmp_path: Path,
):
    from src.dalton.tools import (
        build_dalton_tools,
        effective_dalton_tool_registry,
    )
    from src.dalton.tools.workflow_subagent_tools import general_purpose_tool_attacher

    deploy("finance")
    installed_all = parts.process_parts()[0]
    runtime_only = tuple(p for p in installed_all if p.name != "finance")
    backend = _make_backend_autospec(tmp_path)

    expected_platform_analyst = {
        name
        for entry in effective_dalton_tool_registry()
        if "analyst" in entry.roles and entry.profile_scope == "platform"
        for name in entry.tool_names
    }
    expected_finance_analyst = {
        name
        for entry in effective_dalton_tool_registry()
        if "analyst" in entry.roles and entry.profile_scope == "finance"
        for name in entry.tool_names
    }
    expected_platform_cos = {
        name
        for entry in effective_dalton_tool_registry()
        if "chief_of_staff" in entry.roles and entry.profile_scope == "platform"
        for name in entry.tool_names
    }
    expected_finance_cos = {
        name
        for entry in effective_dalton_tool_registry()
        if "chief_of_staff" in entry.roles and entry.profile_scope == "finance"
        for name in entry.tool_names
    }

    with parts.scope(runtime_only, ceiling=None):
        analyst_general = {
            t.name for t in build_dalton_tools("analyst", backend, user_tier="internal")
        }
        cos_general = {
            t.name for t in build_dalton_tools("chief_of_staff", backend, user_tier="internal")
        }
        gp_specs = [{"name": "general-purpose", "tools": []}]
        general_purpose_tool_attacher("analyst", backend, gp_specs)
        gp_names = {t.name for t in gp_specs[0]["tools"]}

    assert analyst_general
    assert analyst_general <= expected_platform_analyst
    assert not (analyst_general & expected_finance_analyst)
    assert "check_language" in analyst_general
    assert "dalton_schedule_automation" in analyst_general
    assert "dalton_system_jobs" in analyst_general
    assert "check_draft" not in analyst_general
    assert "publish_report" not in analyst_general
    assert "check_model_numbers" not in analyst_general

    assert cos_general
    assert cos_general <= expected_platform_cos
    assert not (cos_general & expected_finance_cos)
    assert "dalton_schedule_automation" in cos_general
    assert "dalton_system_jobs" in cos_general
    assert "dalton_publish_earnings_calendar" not in cos_general
    assert "dalton_coverage_board" not in cos_general

    assert gp_names == {"check_language"}

    # Finance profile with market_data switched off:
    # only watchlist_query_metrics drops; the other two watchlist tools and earnings calendar stay.
    market_off = ToolCeiling.of(["market_data"], None)
    with parts.scope(installed_all, ceiling=market_off):
        analyst_md_off = {
            t.name
            for t in build_dalton_tools(
                "analyst", backend, user_tier="internal", tool_ceiling=market_off
            )
        }
        cos_md_off = {
            t.name
            for t in build_dalton_tools(
                "chief_of_staff", backend, user_tier="internal", tool_ceiling=market_off
            )
        }

    assert "watchlist_query_metrics" not in analyst_md_off
    assert "watchlist_manage_columns" in analyst_md_off
    assert "watchlist_apply_table_state" in analyst_md_off
    assert "watchlist_query_metrics" not in cos_md_off
    assert "watchlist_manage_columns" in cos_md_off
    assert "watchlist_apply_table_state" in cos_md_off
    assert "dalton_publish_earnings_calendar" in cos_md_off


@pytest.mark.asyncio
async def test_market_data_ceiling_gates_cnhk_research_host_in_check_model_numbers(
    tmp_path: Path,
):
    from src.dalton.capabilities import CapabilityId
    from src.dalton.tools.model_audit_tools import _fetch_default_research_host_facts

    model_file = tmp_path / "model" / "0700-model.xlsx"
    _write_minimal_sec_workbook(model_file)
    (tmp_path / "research").mkdir(parents=True, exist_ok=True)
    backend = _make_backend_autospec(tmp_path)

    rh_fetcher_on = create_autospec(_fetch_default_research_host_facts, return_value=([], None))
    rh_fetcher_off = create_autospec(_fetch_default_research_host_facts, return_value=([], None))

    def _cap_on(cap: CapabilityId) -> bool:
        return cap is CapabilityId.CN_HK

    with (
        parts.scope(None, ceiling=None),
        patch.object(mat, "has_capability", autospec=True, side_effect=_cap_on),
    ):
        res_on = await mat.run_check_model_numbers(
            model_path="model/0700-model.xlsx",
            ticker="0700.HK",
            research_dir="research",
            backend=backend,
            research_host_fetcher=rh_fetcher_on,
            provenance_records={},
            mode="initial",
        )

    assert res_on["ok"] is True
    rh_fetcher_on.assert_awaited_once_with("0700.HK")
    assert "research_host" in (res_on.get("sources_enabled") or [])

    with (
        parts.scope(None, ceiling=ToolCeiling.of(["market_data"], None)),
        patch.object(mat, "has_capability", autospec=True, side_effect=_cap_on),
    ):
        facts, reason = await _fetch_default_research_host_facts("0700.HK")
        res_off = await mat.run_check_model_numbers(
            model_path="model/0700-model.xlsx",
            ticker="0700.HK",
            research_dir="research",
            backend=backend,
            research_host_fetcher=rh_fetcher_off,
            provenance_records={},
            mode="initial",
        )

    assert facts == []
    assert reason == "research_host capability disabled"
    assert res_off["ok"] is True
    rh_fetcher_off.assert_not_awaited()
    assert "research_host" not in (res_off.get("sources_enabled") or [])


@finance
def test_left_out_bundles_skips_plugin_index_when_full_and_excludes_dalton_mcp_plugins_in_general(
    deploy,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from harness.agent.subagents.ceiling import left_out_bundles
    from src.dalton import plugin_loader

    deploy("finance")
    installed_all = parts.process_parts()[0]
    runtime_only = tuple(p for p in installed_all if p.name != "finance")

    # 1. Full scope (left_out empty) must never read the plugin index.
    with (
        parts.scope(None, ceiling=None),
        patch.object(plugin_loader, "load_plugin_index", autospec=True) as load_idx,
    ):
        assert left_out_bundles() == ()
        load_idx.assert_not_called()

    # 2. Extra plugins: undeclared MCP plugin defaults to finance; explicit platform stays.
    extra_root = tmp_path / "extra_plugins"
    fin_extra = extra_root / "extra_fin"
    fin_extra.mkdir(parents=True)
    (fin_extra / "plugin.json").write_text(
        json.dumps(
            {
                "name": "extra-fin",
                "version": "0.1.0",
                "extensions": {"ai.dalton": {"everflow_default": True}},
            }
        ),
        encoding="utf-8",
    )
    (fin_extra / "mcp.json").write_text(
        json.dumps({"mcpServers": {"extra_fin_srv": {"type": "streamable-http", "url": "https://example.invalid/mcp"}}}),
        encoding="utf-8",
    )
    plat_extra = extra_root / "extra_plat"
    plat_extra.mkdir(parents=True)
    (plat_extra / "plugin.json").write_text(
        json.dumps(
            {
                "name": "extra-plat",
                "version": "0.1.0",
                "extensions": {"ai.dalton": {"everflow_default": True, "profile_scope": "platform"}},
            }
        ),
        encoding="utf-8",
    )
    (plat_extra / "mcp.json").write_text(
        json.dumps({"mcpServers": {"extra_plat_srv": {"type": "streamable-http", "url": "https://example.invalid/plat"}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_root))
    plugin_loader.clear_plugin_index_cache()
    plugins._accepted.cache_clear()
    try:
        with (
            patch(
                "src.dalton.capabilities.is_mcp_server_enabled_by_capability",
                autospec=True,
                return_value=True,
            ),
            patch(
                "src.dalton.capabilities.is_bundle_enabled",
                autospec=True,
                return_value=True,
            ),
            parts.scope(runtime_only, ceiling=None),
        ):
            bundles = left_out_bundles()
            for expected_bundle in (
                "dalton-macro",
                "dalton-sec",
                "dalton-research-all",
                "dalton-company-wiki",
                "dalton-discord-history",
                "extra-fin",
            ):
                assert expected_bundle in bundles, expected_bundle
            assert "extra-plat" not in bundles
            assert "dalton" not in bundles

            dalton_srvs = (
                "dalton_macro",
                "dalton_sec",
                "dalton_research_all",
                "dalton_company_wiki",
                "dalton_discord_history",
                "extra_fin_srv",
            )
            reach = turn_reach(
                {**dict.fromkeys(dalton_srvs), "extra_plat_srv": None, "other": None},
                None,
            )
            assert reach is not None
            for srv in dalton_srvs:
                assert srv not in reach, srv
            assert "extra_plat_srv" in reach
            assert "other" in reach
    finally:
        plugin_loader.clear_plugin_index_cache()
        plugins._accepted.cache_clear()


@finance
def test_general_profile_withholds_finance_skills_and_market_data_off_drops_price_skills(
    deploy,
):
    from harness.agent.middleware.skills.dalton_registry import DALTON_SKILL_PROFILE_SCOPES
    from harness.agent.middleware.skills.registry import turn_skill_registry

    deploy("finance")
    installed_all = parts.process_parts()[0]
    runtime_only = tuple(p for p in installed_all if p.name != "finance")
    platform_skills = {"dalton-onboarding", "dalton-language", "dalton-transcript-polish", "dalton-conventions"}
    assert {k for k, v in DALTON_SKILL_PROFILE_SCOPES.items() if v == "platform"} == platform_skills

    cfg = AgentConfig(
        llm=LLMConfig(name="gpt-6.2-sol"),
        security=SecurityConfig(),
        logging=LoggingConfig(),
        sandbox=SandboxConfig(daytona=DaytonaConfig(api_key="test")),
        mcp=MCPConfig(),
        filesystem=FilesystemConfig(),
    )

    with parts.scope(runtime_only, ceiling=None):
        reg_general, withheld_general = turn_skill_registry(cfg, None, reach=None, connected=None)

    for sk in platform_skills:
        assert sk not in withheld_general, sk
    for sk, scope in DALTON_SKILL_PROFILE_SCOPES.items():
        if scope == "finance":
            assert sk in withheld_general, sk
            assert sk not in reg_general, sk

    market_off = ToolCeiling.of(["market_data"], None)
    with parts.scope(installed_all, ceiling=market_off):
        reg_md_off, _ = turn_skill_registry(cfg, market_off, reach=None, connected=None)

    for sk in (
        "dalton-market-watch",
        "dalton-stock-move",
        "dalton-option-put-skew",
        "dalton-us-weekly-movers",
        "dalton-weekly-review",
        "dalton-global-consumer-weekly",
        "dalton-mark-weekly-newenergy",
        "dalton-richard-coverage-weekly",
        "dalton-earnings-deep",
        "dalton-ai-app-weekly-monitor",
        "dalton-thesis-delta",
        "dalton-bullbear-tracker",
        "dalton-portfolio-diagnosis",
        "dalton-china-consumer-weekly",
        "dalton-ai-chain-daily",
        "dalton-company-profile",
        "dalton-impact-analysis",
    ):
        assert sk not in reg_md_off, sk
    assert "dalton-conventions" in reg_md_off


@finance
def test_general_profile_prompts_and_data_map_prune_finance_content(deploy):
    from harness.agent.prompts.loader import PromptLoader
    from src.dalton.data_map.builder import (
        _apply_tool_ceiling_filter,
        render_static_data_map_markdown,
        resolve_prompt_data_map,
        set_turn_data_map,
    )

    deploy("finance")
    installed_all = parts.process_parts()[0]
    runtime_only = tuple(p for p in installed_all if p.name != "finance")
    loader = PromptLoader()

    # Build a cached map under full scope first
    with (
        parts.scope(installed_all, ceiling=None),
        patch(
            "src.dalton.capabilities.is_research_source_enabled",
            autospec=True,
            return_value=True,
        ),
    ):
        full_map = render_static_data_map_markdown(x_search_enabled=True, team_memory_enabled=True)
    assert "dalton_macro" in full_map
    assert "dalton_sec" in full_map
    assert "market_quotes" in full_map

    with parts.scope(runtime_only, ceiling=None):
        analyst_prompt = loader.render(
            "system.md.j2",
            role="analyst",
            research_writing_enabled=True,
        )
        cos_prompt = loader.render(
            "system.md.j2",
            role="chief_of_staff",
            research_writing_enabled=True,
        )
        set_turn_data_map(full_map)
        try:
            cached_pruned = resolve_prompt_data_map(team_memory_enabled=True)
        finally:
            set_turn_data_map(None)
        static_pruned = render_static_data_map_markdown(
            x_search_enabled=True, team_memory_enabled=True
        )
        direct_pruned = _apply_tool_ceiling_filter(full_map)

    assert "investment research agent specializing in financial analysis" not in analyst_prompt
    assert "general-purpose AI assistant" in analyst_prompt
    assert "<research_writing>" not in analyst_prompt
    assert "Dalton deliverables are Markdown" not in analyst_prompt
    assert "dalton-model" not in cos_prompt
    assert "dalton-stock-move" not in cos_prompt
    assert "dalton_coverage_tracking" not in cos_prompt
    assert "dalton_coverage" not in cos_prompt
    assert "dalton_schedule_automation" in cos_prompt

    for dm in (cached_pruned, static_pruned, direct_pruned):
        for forbidden in (
            "dalton_macro",
            "dalton_sec",
            "dalton_research_all",
            "dalton_company_wiki",
            "dalton_discord_history",
            "market_quotes",
            "company_options_screener",
            "sec_filings",
        ):
            assert forbidden not in dm, forbidden
        assert "未接直连，切勿以为已核查。" in dm
