"""Round 3/4 coverage: general bot profile acceptance, tool ceilings on Dalton paths,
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
async def test_options_lists_general_and_post_and_patch_accept_general_profile(
    bots_client, mock_db_connection
):
    general_row = _bot_row(name="Alpha", handle="alpha", description="Track equities", settings={"profile": "general"})
    with (
        patch(f"{SERVICE}.user_feature_enabled", autospec=True) as user_feature_enabled,
        patch(f"{SERVICE}.get_or_create_home_workspace", autospec=True) as home_ws,
        patch(f"{SERVICE}.create_thread", autospec=True) as create_thread,
        patch(f"{SERVICE}.issue_new", autospec=True) as issue_new,
        patch(f"{SERVICE}.bots_db.get_bot", autospec=True) as get_bot,
        patch(f"{SERVICE}.bots_db.insert_bot", autospec=True) as insert_bot,
        patch(f"{SERVICE}.bots_db.update_bot", autospec=True) as update_bot,
    ):
        user_feature_enabled.return_value = True
        home_ws.return_value = {"workspace_id": "ws-home"}
        get_bot.return_value = general_row
        update_bot.return_value = general_row

        options_resp = await bots_client.get("/api/v1/bots/options")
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

    assert options_resp.status_code == 200
    assert "general" in [p["name"] for p in options_resp.json()["profiles"]]
    offered = [set(p["switches"]) for p in options_resp.json()["profiles"]]
    assert any("connectors" in names for names in offered)
    assert all("brokerages" not in names for names in offered)

    assert post_resp.status_code == 201
    assert post_resp.json()["settings"]["profile"] == "general"
    insert_bot.assert_awaited_once()
    assert insert_bot.await_args.kwargs["settings"]["profile"] == "general"
    create_thread.assert_awaited_once()
    issue_new.assert_awaited_once()

    assert patch_resp.status_code == 200
    assert patch_resp.json()["settings"]["profile"] == "general"
    update_bot.assert_awaited_once()
    assert update_bot.await_args.kwargs["settings"]["profile"] == "general"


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

    with parts.scope(installed_all, ceiling=None):
        analyst_default = {
            t.name for t in build_dalton_tools("analyst", backend, user_tier="internal")
        }
        cos_default = {
            t.name for t in build_dalton_tools("chief_of_staff", backend, user_tier="internal")
        }

    assert analyst_general
    assert analyst_general <= expected_platform_analyst
    assert not (analyst_general & expected_finance_analyst)
    assert "check_language" in analyst_general
    assert "dalton_schedule_automation" not in analyst_general
    assert "dalton_system_jobs" not in analyst_general
    assert "dalton_schedule_automation" in analyst_default
    assert "dalton_system_jobs" in analyst_default
    assert "check_draft" not in analyst_general
    assert "publish_report" not in analyst_general
    assert "check_model_numbers" not in analyst_general

    assert cos_general
    assert cos_general <= expected_platform_cos
    assert not (cos_general & expected_finance_cos)
    assert "dalton_schedule_automation" not in cos_general
    assert "dalton_system_jobs" not in cos_general
    assert "dalton_schedule_automation" in cos_default
    assert "dalton_system_jobs" in cos_default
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
    platform_skills = {"dalton-onboarding", "dalton-language", "dalton-transcript-polish"}
    assert {k for k, v in DALTON_SKILL_PROFILE_SCOPES.items() if v == "platform"} == platform_skills
    assert DALTON_SKILL_PROFILE_SCOPES["dalton-conventions"] == "finance"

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

    with parts.scope(installed_all, ceiling=None):
        reg_default, withheld_default = turn_skill_registry(cfg, None, reach=None, connected=None)

    # Workspace settings' finance button names exactly what a general bot goes without.
    from harness.agent.subagents.ceiling import left_out_bundles
    from src.dalton.bot_profiles import finance_components

    named = finance_components()
    assert set(named["skills"]) & set(reg_default) == set(reg_default) - set(reg_general)
    with parts.scope(runtime_only, ceiling=None):
        assert set(named["connectors"]) == plugins.bundle_servers(left_out_bundles())
        assert finance_components() == named
    assert {"price_data", "yf_price", "dalton_dev_ecosystem"} <= set(named["connectors"])
    assert "scrape" not in named["connectors"]
    assert "xlsx" not in named["skills"]

    for sk in platform_skills:
        assert sk not in withheld_general, sk
    assert "dalton-conventions" in withheld_general
    assert "dalton-conventions" not in reg_general
    assert "dalton-conventions" not in withheld_default
    assert "dalton-conventions" in reg_default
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
        "dalton-weekly-review",
        "dalton-mark-weekly-newenergy",
        "dalton-earnings-deep",
        "dalton-thesis-delta",
        "dalton-bullbear-tracker",
        "dalton-portfolio-diagnosis",
        "dalton-company-profile",
        "dalton-impact-analysis",
    ):
        assert sk not in reg_md_off, sk
    assert "dalton-conventions" in reg_md_off


@finance
def test_general_profile_prompts_and_data_map_prune_finance_content(deploy):
    from harness.agent.prompts.loader import PromptLoader
    from src.dalton.data_map.builder import (
        render_data_map_markdown,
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

    from types import SimpleNamespace

    profile_kwargs = {
        "role": "analyst",
        "main_agent_steering": True,
        "preferences": SimpleNamespace(empty=True),
        "user_profile": {"name": "Alice", "timezone": "UTC", "locale": "en-US"},
        "data_jobs_enabled": True,
        "wakeups_enabled": False,
        "channels_enabled": False,
    }

    with parts.scope(installed_all, ceiling=None):
        user_profile_default = loader.render("components/user_profile.md.j2", **profile_kwargs)
        analyst_default_prompt = loader.render(
            "system.md.j2",
            role="analyst",
            research_writing_enabled=True,
        )
        cos_default_prompt = loader.render(
            "system.md.j2",
            role="chief_of_staff",
            research_writing_enabled=True,
        )

    with parts.scope(runtime_only, ceiling=None):
        analyst_prompt = loader.render(
            "system.md.j2",
            role="analyst",
            research_writing_enabled=True,
        )
        user_profile_general = loader.render("components/user_profile.md.j2", **profile_kwargs)
        cos_prompt = loader.render(
            "system.md.j2",
            role="chief_of_staff",
            research_writing_enabled=True,
        )
        cached_pruned = render_data_map_markdown(x_search_enabled=True)
        static_pruned = render_static_data_map_markdown(
            x_search_enabled=True, team_memory_enabled=True
        )
        set_turn_data_map(full_map)
        try:
            # Pre-warmed non-empty maps are returned verbatim without second-pass regex filtering.
            assert resolve_prompt_data_map(team_memory_enabled=True) == full_map
        finally:
            set_turn_data_map(None)

    assert "investment research agent specializing in financial analysis" not in analyst_prompt
    assert "general-purpose AI assistant" in analyst_prompt
    assert "<research_writing>" not in analyst_prompt
    assert "Dalton deliverables are Markdown" not in analyst_prompt
    assert "受覆盖单元管理的自动化任务" not in user_profile_general
    assert "dalton_schedule_automation" not in user_profile_general
    assert "dalton_coverage_tracking" not in user_profile_general
    assert "dalton_system_jobs" not in user_profile_general
    assert "个人自动化任务（定时或价格触发）通过 `.agents/user/automations/` 下的 JSON 文件管理" in user_profile_general

    assert "受覆盖单元管理的自动化任务" in user_profile_default
    assert "dalton_schedule_automation" in user_profile_default
    assert "dalton_coverage_tracking" in user_profile_default
    assert "dalton_system_jobs" in user_profile_default

    assert "dalton-model" not in cos_prompt
    assert "dalton-stock-move" not in cos_prompt
    assert "dalton_coverage_tracking" not in cos_prompt
    assert "dalton_coverage" not in cos_prompt
    assert "dalton_schedule_automation" not in cos_prompt
    assert "dalton_system_jobs" not in cos_prompt
    assert "涉及多家公司的财务建模更新" not in cos_prompt
    assert "coverage_kind" not in cos_prompt
    assert "company_workspace_exists" not in cos_prompt
    assert "受覆盖单元管理的任务" not in cos_prompt
    assert "受覆盖单元管理的自动化任务" not in cos_prompt
    assert "用户最新变更及完成标准。" in cos_prompt
    assert "JSON（通用数据交换格式）文件维护。" in cos_prompt

    assert "dalton_schedule_automation" in cos_default_prompt
    assert "dalton_coverage_tracking" in cos_default_prompt
    assert "dalton_system_jobs" in cos_default_prompt
    assert "涉及多家公司的财务建模更新" in cos_default_prompt
    assert "coverage_kind" in cos_default_prompt
    assert "company_workspace_exists" in cos_default_prompt
    assert "受覆盖单元管理的任务" in cos_default_prompt

    # Memory and citation rules follow finance_profile_active
    for prompt_gen in (analyst_prompt, cos_prompt):
        assert "Dalton 公司观点、模型假设及事件判断写入公司知识层" not in prompt_gen
        assert "Do not save market data" not in prompt_gen
        assert "sell-side price targets" not in prompt_gen
        assert "随口提及" not in prompt_gen
        assert "especially a holding" not in prompt_gen
        assert "Before acting on a recalled fact, verify it." in prompt_gen
        assert "不要保存一次性计算结果" in prompt_gen
        assert "没有长期用途的临时信息" in prompt_gen
        assert "任务进度和临时分析写入任务记录" in prompt_gen
        assert "Dalton 正式报告使用" not in prompt_gen
        assert "同一份交付物采用一种引用格式" in prompt_gen
    assert "watchlist, research plan" not in analyst_prompt
    assert "Working arrangements and ongoing plans for this workspace." in analyst_prompt
    assert "Not a company view, model assumption, or event judgment." not in analyst_prompt
    assert "A company view belongs in that company's knowledge layer" not in cos_prompt

    for prompt_def in (analyst_default_prompt, cos_default_prompt):
        assert "Dalton 公司观点、模型假设及事件判断写入公司知识层" in prompt_def
        assert "Do not save market data" in prompt_def
        assert "especially a holding" in prompt_def
        assert "resource location.\n\n## When to access memory\n" in prompt_def
        assert "Dalton 正式报告使用" in prompt_def
    assert "watchlist, research plan" in analyst_default_prompt
    assert "Not a company view, model assumption, or event judgment." in analyst_default_prompt
    assert "A company view belongs in that company's knowledge layer" in cos_default_prompt

    for dm in (cached_pruned, static_pruned):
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


@finance
@pytest.mark.parametrize("role", ["analyst", "chief_of_staff"])
@pytest.mark.parametrize("guidance", ["lean", "detailed"])
def test_finance_profile_memory_and_citation_render_verbatim_with_runtime_jinja(
    deploy,
    role: str,
    guidance: str,
):
    """Finance profile (explicit True or omitted) and fallback defaults match runtime Jinja output verbatim."""
    from harness.agent.prompts.loader import PromptLoader

    deploy("finance")
    installed_all = parts.process_parts()[0]
    loader = PromptLoader()
    rendering = loader._build_rendering(installed_all)
    # Verify runtime Jinja options match src/harness/agent/prompts/loader.py:131-138.
    assert rendering.env.trim_blocks is True
    assert rendering.env.lstrip_blocks is True
    assert rendering.env.keep_trailing_newline is True

    mem_ctx = {
        "role": role,
        "user_memory_enabled": True,
        "scratchpad_enabled": False,
        "files_mounted": False,
        "code_enabled": True,
    }
    cit_ctx = {"role": role, "guidance": guidance}

    with parts.scope(installed_all, ceiling=None):
        mem_true = loader.render("components/memory.md.j2", finance_profile_active=True, **mem_ctx)
        mem_omitted = loader.render("components/memory.md.j2", **mem_ctx)
        cit_true = loader.render("components/citation_rules.md.j2", finance_profile_active=True, **cit_ctx)
        cit_omitted = loader.render("components/citation_rules.md.j2", **cit_ctx)

    # Upstream path without Dalton context (dalton_profile_copy omitted) renders identical default copy.
    mem_fallback = rendering.env.get_template("components/memory.md.j2").render(
        **rendering.defaults, **mem_ctx
    )
    cit_fallback = rendering.env.get_template("components/citation_rules.md.j2").render(
        **rendering.defaults, **cit_ctx
    )

    assert mem_true == mem_omitted == mem_fallback
    assert cit_true == cit_omitted == cit_fallback
    # Guard against trim_blocks=True eating the blank line before "## When to access memory".
    assert "resource location.\n\n## When to access memory\n" in mem_true
    assert "Dalton 正式报告使用 `[引用N]` 和文末 `## 引用`；推送使用对应技能规定的 `## 来源`。" in cit_true


@finance
@pytest.mark.asyncio
async def test_general_profile_excludes_dalton_finance_subagents_and_respects_frontmatter_scope(
    deploy,
    monkeypatch: pytest.MonkeyPatch,
):
    from types import SimpleNamespace

    from src.dalton import plugin_loader
    from src.dalton.bot_profiles import filter_bundled_agent_plans
    from src.server.database import account_disables as db_account_disables
    from src.server.database import plugin_subagents as db_plugin_subagents
    from src.server.services.plugins import bundled as bundled_plugins
    from src.server.services.plugins.agents import read_agent
    from src.server.services.subagents.plugin_bases import plugin_bases

    deploy("finance")
    installed_all = parts.process_parts()[0]
    runtime_only = tuple(p for p in installed_all if p.name != "finance")
    dalton_agents = {"dalton-evidence", "dalton-reviewer", "dalton-model-reviewer"}

    # 1. Full scope returns all three Dalton subagents without the filter reading
    # plugin_loader. Warm the cached bundle plans first: a cold cache reads the
    # plugin index while composing bundles, which is not the filter's doing.
    with parts.scope(None, ceiling=None):
        bundled_plugins.bundled_agent_plans()
    with (
        parts.scope(None, ceiling=None),
        patch.object(plugin_loader, "load_plugin_index", autospec=True) as load_idx,
    ):
        full_plans = bundled_plugins.bundled_agent_plans()
        load_idx.assert_not_called()
    assert dalton_agents <= {plan.name for _bundle, plan in full_plans}

    # 2. General scope omits all three Dalton subagents from bundled_agent_plans and plugin_bases roster.
    monkeypatch.setattr(
        db_account_disables,
        "list_account_disables",
        create_autospec(
            db_account_disables.list_account_disables,
            return_value=SimpleNamespace(bundles=frozenset()),
        ),
    )
    monkeypatch.setattr(
        db_plugin_subagents,
        "list_user_plugin_subagents",
        create_autospec(
            db_plugin_subagents.list_user_plugin_subagents,
            return_value=[],
        ),
    )
    with parts.scope(runtime_only, ceiling=None):
        general_plans = bundled_plugins.bundled_agent_plans()
        general_roster = {base.definition.name for base, _on in await plugin_bases("u-1")}
    with parts.scope(installed_all, ceiling=None):
        default_roster = {base.definition.name for base, _on in await plugin_bases("u-1")}

    assert not (dalton_agents & {plan.name for _bundle, plan in general_plans})
    assert not (dalton_agents & general_roster)
    assert dalton_agents <= default_roster

    # 3. Subagent frontmatter parses profile_scope cleanly and invalid values emit diagnostics.
    plat_plan = read_agent(
        "helper-plat",
        b"---\ndescription: Platform helper\nprofile_scope: platform\n---\nHelp.\n",
    )
    assert plat_plan.fields["profile_scope"] == "platform"
    assert not any(d.code == "keys_ignored" for d in plat_plan.diagnostics)

    bad_plan = read_agent(
        "helper-bad",
        b"---\ndescription: Bad scope\nprofile_scope: bogus\n---\nHelp.\n",
    )
    assert "profile_scope" not in bad_plan.fields
    assert any(d.code == "profile_scope_ignored" for d in bad_plan.diagnostics)

    dalton_default_plan = read_agent("dalton-fin", b"---\ndescription: Fin helper\n---\nFin.\n")
    other_default_plan = read_agent("other-gen", b"---\ndescription: Gen helper\n---\nGen.\n")
    with parts.scope(runtime_only, ceiling=None):
        kept = filter_bundled_agent_plans(
            [
                ("dalton", plat_plan),
                ("dalton", dalton_default_plan),
                ("upstream-bundle", other_default_plan),
            ]
        )
    assert [plan.name for _b, plan in kept] == ["helper-plat", "other-gen"]


def _make_coverage_suggestion_dup():
    from src.dalton.coverage.dedup import DedupCoverageSuggestion, DuplicateMatch

    return DuplicateMatch(
        company="NVDA",
        message="",
        matches=(),
        suggestion=DedupCoverageSuggestion(
            coverage_kind="company", ticker="NVDA", display_name="NVIDIA"
        ),
    )


@finance
@pytest.mark.asyncio
async def test_workspaces_create_general_profile_skips_coverage_suggestion(
    deploy,
    monkeypatch: pytest.MonkeyPatch,
):
    from src.dalton.coverage import dedup as coverage_dedup
    from src.dalton.coverage import units as coverage_units
    from src.tools.secretary import tools as secretary_tools

    deploy("finance")
    installed_all = parts.process_parts()[0]
    runtime_only = tuple(p for p in installed_all if p.name != "finance")

    dup_mock = create_autospec(
        coverage_dedup.find_existing_company_workspace,
        return_value=_make_coverage_suggestion_dup(),
    )
    active_mock = create_autospec(
        coverage_units.is_workspace_coverage_registration_active,
        return_value=True,
    )
    monkeypatch.setattr(coverage_dedup, "find_existing_company_workspace", dup_mock)
    monkeypatch.setattr(coverage_units, "is_workspace_coverage_registration_active", active_mock)
    monkeypatch.setattr(
        secretary_tools,
        "duplicate_workspace",
        create_autospec(secretary_tools.duplicate_workspace, return_value=(None, True)),
    )
    hitl_mock = create_autospec(
        secretary_tools.hitl_confirm,
        return_value=(False, {}),
    )
    monkeypatch.setattr(secretary_tools, "hitl_confirm", hitl_mock)

    with parts.scope(runtime_only, ceiling=None):
        res = await secretary_tools.workspaces_create(
            "u-1", "NVDA", "notes", "call-gen-1"
        )

    hitl_mock.assert_called_once()
    active_mock.assert_not_awaited()
    assert "coverage_suggestion" not in json.dumps(
        res.update["messages"][0].content, ensure_ascii=False
    )


@finance
@pytest.mark.asyncio
async def test_workspaces_create_finance_profile_returns_coverage_suggestion(
    deploy,
    monkeypatch: pytest.MonkeyPatch,
):
    from src.dalton.coverage import dedup as coverage_dedup
    from src.dalton.coverage import units as coverage_units
    from src.tools.secretary import tools as secretary_tools

    deploy("finance")
    installed_all = parts.process_parts()[0]

    dup_mock = create_autospec(
        coverage_dedup.find_existing_company_workspace,
        return_value=_make_coverage_suggestion_dup(),
    )
    active_mock = create_autospec(
        coverage_units.is_workspace_coverage_registration_active,
        return_value=True,
    )
    monkeypatch.setattr(coverage_dedup, "find_existing_company_workspace", dup_mock)
    monkeypatch.setattr(coverage_units, "is_workspace_coverage_registration_active", active_mock)

    with parts.scope(installed_all, ceiling=None):
        res = await secretary_tools.workspaces_create(
            "u-1", "NVDA", "GPU research", "call-fin-1", preapproved=True
        )

    payload = json.loads(res.update["messages"][0].content)
    assert payload["success"] is False
    assert payload["code"] == "coverage_suggestion"
    active_mock.assert_awaited_once_with("u-1")
