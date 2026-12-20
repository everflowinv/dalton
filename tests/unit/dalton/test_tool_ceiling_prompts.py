"""Unit tests for ToolCeiling filtering of <data_map> and Chief of Staff prompt."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import create_autospec, patch

import pytest

from harness.agent import parts
from harness.agent.middleware.skills.registry import turn_skill_registry
from harness.agent.prompts.loader import PromptLoader
from harness.agent.subagents.ceiling import ToolCeiling
from harness.config.agent import AgentConfig
from harness.config import plugins as harness_plugins
from src.dalton import capabilities
from src.dalton.data_map import builder as map_builder
from src.dalton.database import data_map as db_data_map

finance = pytest.mark.pack("finance")


@contextmanager
def _enable_all_dalton_bundles():
    """Let ``harness.config.plugins.server_tool_words()`` see research_host plugins in unit tests."""
    harness_plugins._accepted.cache_clear()
    try:
        with (
            patch.object(
                capabilities,
                "is_mcp_server_enabled_by_capability",
                create_autospec(capabilities.is_mcp_server_enabled_by_capability, return_value=True),
            ),
            patch.object(
                capabilities,
                "is_bundle_enabled",
                create_autospec(capabilities.is_bundle_enabled, return_value=True),
            ),
        ):
            yield
    finally:
        harness_plugins._accepted.cache_clear()


def _builtin_catalog_routes() -> list[dict[str, object]]:
    return [
        {"id": "all", "category": "research", "title": "跨库初筛"},
        {"id": "company-wiki", "category": "research", "title": "公司资料库"},
        {"id": "sec", "category": "finance", "title": "美股SEC"},
        {"id": "fred", "category": "macro", "title": "FRED宏观"},
        {"id": "treasury", "category": "macro", "title": "TGA与联邦债务"},
    ]


@finance
def test_data_map_respects_web_market_data_and_code_ceilings(deploy) -> None:
    deploy("finance")
    routes = _builtin_catalog_routes()

    with _enable_all_dalton_bundles():
        with parts.scope(None, ceiling=None):
            full_md = map_builder.render_data_map_markdown(
                catalog_routes=routes,
                health_map={},
                x_search_enabled=True,
            )

        assert "`WebSearch`" in full_md
        assert "`x_search`" in full_md
        assert "`market_quotes`" in full_md
        assert "`company_options_screener`" in full_md
        assert "`sec_filings`" in full_md
        assert "`dalton_sec`" in full_md
        assert "`dalton_macro`" in full_md
        assert "`dalton_research_all`" in full_md
        assert "`company-wiki`" in full_md
        assert "ExecuteCode" in full_md
        assert "期货与大宗商品实时(非延迟)行情" in full_md
        assert "暗池/期权异动流" in full_md

        # Only `web` off: WebSearch and x_search are omitted; everything else stays.
        with parts.scope(None, ceiling=ToolCeiling.of(["web"], None)):
            no_web_md = map_builder.render_data_map_markdown(
                catalog_routes=routes,
                health_map={},
                x_search_enabled=True,
            )

        assert "`WebSearch`" not in no_web_md
        assert "`x_search`" not in no_web_md
        assert "`market_quotes`" in no_web_md
        assert "`company_options_screener`" in no_web_md
        assert "`sec_filings`" in no_web_md
        assert "`dalton_sec`" in no_web_md
        assert "`dalton_macro`" in no_web_md
        assert "`dalton_research_all`" in no_web_md
        assert "`company-wiki`" in no_web_md
        assert "期货与大宗商品实时(非延迟)行情" in no_web_md
        assert "暗池/期权异动流" in no_web_md

        # Only `market_data` off: market direct tools, worded connectors, and market unavailable notes are omitted;
        # unworded connectors stay regardless of category.
        with parts.scope(None, ceiling=ToolCeiling.of(["market_data"], None)):
            no_market_md = map_builder.render_data_map_markdown(
                catalog_routes=routes,
                health_map={},
                x_search_enabled=True,
            )

        assert "`WebSearch`" in no_market_md
        assert "`x_search`" in no_market_md
        assert "`company-wiki`" in no_market_md
        assert "`market_quotes`" not in no_market_md
        assert "`company_options_screener`" not in no_market_md
        assert "`sec_filings`" not in no_market_md
        assert "`dalton_sec`" not in no_market_md
        assert "`dalton_macro`" not in no_market_md
        assert "`dalton_research_all`" not in no_market_md
        assert "`fred`" not in no_market_md
        assert "`treasury`" not in no_market_md
        assert "`sec`[" not in no_market_md
        assert "期货与大宗商品实时(非延迟)行情" not in no_market_md
        assert "暗池/期权异动流" not in no_market_md
        assert "yfinance" not in no_market_md
        assert "get_options_chain" not in no_market_md

        # A macro connector with no declared tool_word stays when `market_data` is off.
        fake_words = create_autospec(
            harness_plugins.server_tool_words,
            return_value={"dalton_sec": "market_data", "dalton_research_all": "market_data"},
        )
        with (
            patch.object(harness_plugins, "server_tool_words", fake_words),
            parts.scope(None, ceiling=ToolCeiling.of(["market_data"], None)),
        ):
            unworded_macro_md = map_builder.render_data_map_markdown(
                catalog_routes=routes,
                health_map={},
                x_search_enabled=True,
            )
        assert "`dalton_macro`" in unworded_macro_md
        assert "`fred`" in unworded_macro_md
        assert "`dalton_sec`" not in unworded_macro_md

        # Only `code` off: Section 2 is omitted and `alt_data` uses `fallback_note`.
        with parts.scope(None, ceiling=ToolCeiling.of(["code"], None)):
            no_code_md = map_builder.render_data_map_markdown(
                catalog_routes=routes,
                health_map={},
                x_search_enabled=True,
            )

        assert "`WebSearch`" in no_code_md
        assert "`market_quotes`" in no_code_md
        assert "`sec_filings`" in no_code_md
        assert "`get_sec_filing`" in no_code_md
        assert "ExecuteCode" not in no_code_md
        assert "### 2. 已启用" not in no_code_md
        assert "`company-wiki`" not in no_code_md
        assert "`dalton_research_all`" not in no_code_md
        assert "高频另类数据(信用卡/SensorTower/卫星/海关):未接直连，切勿以为已核查。" in no_code_md
        assert "未接直连，仅从" not in no_code_md

        # Empty sections omit their headings; all three empty returns "".
        with parts.scope(None, ceiling=ToolCeiling.of(["code"], None)):
            empty_md = map_builder.render_data_map_markdown(
                catalog_routes=routes,
                health_map={},
                spec={"direct_tools": {}, "unavailable_sources": []},
            )
        assert empty_md == ""

        # When only `market_data` is off and spec only has market_data entries, all three sections empty -> "".
        with parts.scope(None, ceiling=ToolCeiling.of(["market_data"], None)):
            only_sec2_md = map_builder.render_data_map_markdown(
                catalog_routes=[{"id": "company-wiki", "category": "research", "title": "公司资料库"}],
                health_map={},
                spec={
                    "direct_tools": {
                        "market_quotes": {
                            "capability": None,
                            "tool_word": "market_data",
                            "title": "行情与K线",
                            "description": "报价",
                        }
                    },
                    "unavailable_sources": [
                        {
                            "id": "futures_realtime",
                            "capability": None,
                            "tool_word": "market_data",
                            "title": "期货与大宗商品实时(非延迟)行情",
                            "note": "yfinance",
                        }
                    ],
                },
            )
        assert "### 1. 直接工具" not in only_sec2_md
        assert "明确没有的数据" not in only_sec2_md
        assert "### 1. 已启用的研究连接器" in only_sec2_md
        assert "`company-wiki`" in only_sec2_md


@finance
@pytest.mark.asyncio
async def test_cached_and_turn_data_map_filter_under_ceiling(deploy) -> None:
    deploy("finance")
    routes = _builtin_catalog_routes()
    with _enable_all_dalton_bundles():
        with parts.scope(None, ceiling=None):
            cached_md = map_builder.render_data_map_markdown(
                catalog_routes=routes,
                health_map={},
                x_search_enabled=True,
            )

        fake_get_cached = create_autospec(
            db_data_map.get_cached_data_map,
            return_value={"rendered_markdown": cached_md},
        )
        map_builder.set_turn_data_map(None)
        try:
            with patch.object(db_data_map, "get_cached_data_map", fake_get_cached):
                with parts.scope(None, ceiling=None):
                    md_no_ceiling = await map_builder.get_or_build_data_map_markdown(
                        x_search_enabled=True,
                        team_memory_enabled=False,
                    )
                with parts.scope(None, ceiling=ToolCeiling.of(["web"], None)):
                    md_no_web = await map_builder.get_or_build_data_map_markdown(
                        x_search_enabled=True,
                        team_memory_enabled=False,
                    )
                with parts.scope(None, ceiling=ToolCeiling.of(["market_data"], None)):
                    md_no_market = await map_builder.get_or_build_data_map_markdown(
                        x_search_enabled=True,
                        team_memory_enabled=False,
                    )
                with parts.scope(None, ceiling=ToolCeiling.of(["code"], None)):
                    md_no_code = await map_builder.get_or_build_data_map_markdown(
                        x_search_enabled=True,
                        team_memory_enabled=False,
                    )

            assert "`WebSearch`" in md_no_ceiling
            assert "`x_search`" in md_no_ceiling

            assert "`WebSearch`" not in md_no_web
            assert "`x_search`" not in md_no_web
            assert "`market_quotes`" in md_no_web

            assert "`market_quotes`" not in md_no_market
            assert "`dalton_sec`" not in md_no_market
            assert "`dalton_macro`" not in md_no_market
            assert "`dalton_research_all`" not in md_no_market
            assert "`company-wiki`" in md_no_market
            assert "期货与大宗商品实时(非延迟)行情" not in md_no_market
            assert "暗池/期权异动流" not in md_no_market

            assert "ExecuteCode" not in md_no_code
            assert "`sec_filings`" in md_no_code
            assert "### 2. 已启用" not in md_no_code
            assert "高频另类数据(信用卡/SensorTower/卫星/海关):未接直连，切勿以为已核查。" in md_no_code

            map_builder.set_turn_data_map(cached_md)
            with parts.scope(None, ceiling=ToolCeiling.of(["web"], None)):
                resolved_no_web = map_builder.resolve_prompt_data_map(team_memory_enabled=False)
            assert "`WebSearch`" not in resolved_no_web
            assert "`x_search`" not in resolved_no_web
            with parts.scope(None, ceiling=ToolCeiling.of(["code"], None)):
                resolved_no_code = map_builder.resolve_prompt_data_map(team_memory_enabled=False)
            assert "ExecuteCode" not in resolved_no_code
            assert "### 2. 已启用" not in resolved_no_code
            assert "高频另类数据(信用卡/SensorTower/卫星/海关):未接直连，切勿以为已核查。" in resolved_no_code
        finally:
            map_builder.set_turn_data_map(None)


def test_chief_of_staff_prompt_hides_execute_code_when_code_disabled() -> None:
    loader = PromptLoader()
    base_kwargs = {
        "working_directory": "/home/user/Home",
        "computer_root": "/home/user",
    }

    with_code = loader.render("components/chief_of_staff.md.j2", **base_kwargs, code_enabled=True)
    without_code = loader.render("components/chief_of_staff.md.j2", **base_kwargs, code_enabled=False)
    default_code = loader.render("components/chief_of_staff.md.j2", **base_kwargs)

    assert "a short `ExecuteCode` research lookup is allowed" in with_code
    assert with_code == default_code
    assert "ExecuteCode" not in without_code
    assert (
        "- **Answer it yourself** concisely from tool results without writing files, charts, or modeling code: quick facts, prices, news, and anything workspaces already hold."
        in without_code
    )


def test_route_allowed_by_ceiling_uses_upstream_server_tool_words() -> None:
    fake_words = create_autospec(
        harness_plugins.server_tool_words,
        return_value={"dalton_research_all": "market_data", "custom_web_srv": "web"},
    )
    with patch.object(harness_plugins, "server_tool_words", fake_words):
        with parts.scope(None, ceiling=None):
            assert map_builder._route_allowed_by_ceiling("dalton_research_all")
            assert map_builder._route_allowed_by_ceiling("custom_web_srv")
            assert map_builder._route_allowed_by_ceiling("unworded_srv")

        with parts.scope(None, ceiling=ToolCeiling.of(["web"], None)):
            assert map_builder._route_allowed_by_ceiling("dalton_research_all")
            assert not map_builder._route_allowed_by_ceiling("custom_web_srv")
            assert map_builder._route_allowed_by_ceiling("unworded_srv")

        with parts.scope(None, ceiling=ToolCeiling.of(["market_data"], None)):
            assert not map_builder._route_allowed_by_ceiling("dalton_research_all")
            assert map_builder._route_allowed_by_ceiling("custom_web_srv")
            assert map_builder._route_allowed_by_ceiling("unworded_srv")


@finance
def test_dalton_market_watch_follows_market_data_ceiling(deploy) -> None:
    deploy("finance")
    config = create_autospec(AgentConfig, instance=True)
    config.feature_enabled.return_value = True

    default_registry, _ = turn_skill_registry(config, None, reach=None, connected=None)
    assert "dalton-market-watch" in default_registry
    assert default_registry["dalton-market-watch"].tool_set == "finance"

    no_market_registry, _ = turn_skill_registry(
        config,
        ToolCeiling.of(["market_data"], None),
        reach=None,
        connected=None,
    )
    assert "dalton-market-watch" not in no_market_registry


@finance
def test_ceiling_filter_keeps_caller_narrowed_alt_data_note(deploy) -> None:
    """The prompt-entry filter only narrows: a warmed note that already drops
    sources the caller cannot see stays as it was while code is on."""
    deploy("finance")
    title = "高频另类数据(信用卡/SensorTower/卫星/海关)"
    md = "\n".join(
        [
            "## Dalton 数据地图",
            "### 1. 直接工具",
            "- `WebSearch`(全网新闻):公开媒体报道。",
            "",
            "### 2. 明确没有的数据（切勿以为查过）",
            f"- {title}:未接直连，切勿以为已核查。",
        ]
    )
    with parts.scope(None, ceiling=ToolCeiling.of(["market_data"], None)):
        assert f"- {title}:未接直连，切勿以为已核查。" in map_builder._apply_tool_ceiling_filter(md)
    with parts.scope(None, ceiling=ToolCeiling.of(["code"], None)):
        assert f"- {title}:未接直连，切勿以为已核查。" in map_builder._apply_tool_ceiling_filter(md)
