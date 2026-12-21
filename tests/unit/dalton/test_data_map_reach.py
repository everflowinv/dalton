"""Targeted unit tests for unified turn server reach & single-pass <data_map> filtering."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import date
import re
from typing import Any
from unittest.mock import create_autospec, patch

import pytest

from harness.agent import parts
from harness.agent.prompts.loader import PromptLoader
from harness.agent.subagents import ceiling as ceiling_mod
from harness.agent.subagents.ceiling import CONNECTORS, ToolCeiling
from harness.config import plugins as harness_plugins
from harness.config.core import (
    CoreConfig,
    DaytonaConfig,
    FilesystemConfig,
    LoggingConfig,
    MCPConfig,
    MCPServerConfig,
    SandboxConfig,
    SecurityConfig,
)
from harness.core.mcp_registry import MCPRegistry
from src.dalton import capabilities
from src.dalton.data_map import builder as map_builder
from src.dalton.database import data_map as db_data_map
from src.dalton import research_source_access

finance = pytest.mark.pack("finance")
_DATA_MAP_BLOCK_RE = re.compile(r"(?m)^<data_map>\n(.*?)\n</data_map>$", re.DOTALL)


def _extract_data_map(system_prompt: str) -> str | None:
    match = _DATA_MAP_BLOCK_RE.search(system_prompt)
    return match.group(1) if match else None


def _make_registry(*servers: MCPServerConfig) -> MCPRegistry:
    core_cfg = CoreConfig(
        sandbox=SandboxConfig(daytona=DaytonaConfig(api_key="test")),
        security=SecurityConfig(),
        mcp=MCPConfig(servers=list(servers)),
        logging=LoggingConfig(),
        filesystem=FilesystemConfig(),
    )
    return MCPRegistry(core_cfg)


def _http_server(name: str, *, enabled: bool = True, source: str = "builtin") -> MCPServerConfig:
    return MCPServerConfig(
        name=name,
        enabled=enabled,
        transport="http",
        url=f"http://127.0.0.1:9/{name}",
        source=source,
    )


@contextmanager
def _enable_all_dalton_bundles():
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
            patch.object(
                capabilities,
                "is_research_source_enabled",
                create_autospec(capabilities.is_research_source_enabled, return_value=True),
            ),
        ):
            yield
    finally:
        harness_plugins._accepted.cache_clear()


def _cached_payload() -> dict[str, object]:
    return {
        "rendered_markdown": "## Dalton 数据地图\n### 1. 直接工具\n- `WebSearch`(全网新闻|可用):公开媒体。",
        "payload": {
            "health_map": {"company-wiki": {"status": "available"}, "sec": {"status": "available"}},
            "conversation_stats": None,
        },
    }


def _render_system_prompt(*, team_memory_enabled: bool = False) -> str:
    return PromptLoader().get_system_prompt(
        role="analyst",
        team_memory_enabled=team_memory_enabled,
        conversation_search_enabled=team_memory_enabled,
    )


@finance
@pytest.mark.asyncio
async def test_matrix_1_normal_turn_workspace_disables_single_builtin_keeps_all_copy(deploy) -> None:
    """Normal turn: turn_reach is None, disabled builtin drops dedicated entry while `all` copy stays."""
    deploy("finance")
    registry = _make_registry(
        _http_server("dalton_research_all"),
        _http_server("dalton_sec"),
        _http_server("dalton_macro"),
        _http_server("dalton_company_wiki", enabled=False),
    )
    fake_get_cached = create_autospec(db_data_map.get_cached_data_map, return_value=_cached_payload())

    with _enable_all_dalton_bundles(), parts.scope(None, ceiling=None), patch.object(
        db_data_map, "get_cached_data_map", fake_get_cached
    ):
        allowed = map_builder.resolve_turn_server_reach(registry, None)
        assert allowed == frozenset({"dalton_research_all", "dalton_sec", "dalton_macro"})

        await map_builder.warm_turn_data_map(
            x_search_enabled=False,
            team_memory_enabled=False,
            allowed_connectors=allowed,
        )
        try:
            prompt = _render_system_prompt(team_memory_enabled=False)
        finally:
            map_builder.set_turn_data_map(None)

    dm = _extract_data_map(prompt)
    assert dm is not None
    assert "`company-wiki`" not in dm
    assert "`dalton_sec`" in dm
    assert "`dalton_research_all`" in dm
    all_line = next(line for line in dm.splitlines() if line.startswith("- `all`["))
    assert "公司资料库" in all_line


@finance
@pytest.mark.asyncio
async def test_matrix_2_753_a1_market_data_off_plus_workspace_disables_wiki(deploy) -> None:
    """753 A1: finance bot turns off market_data and workspace disables dalton_company_wiki."""
    deploy("finance")
    registry = _make_registry(
        _http_server("dalton_research_all"),
        _http_server("dalton_sec"),
        _http_server("dalton_macro"),
        _http_server("dalton_company_wiki", enabled=False),
    )
    ceiling = ToolCeiling.of(["market_data"], None)
    fake_get_cached = create_autospec(db_data_map.get_cached_data_map, return_value=_cached_payload())

    with _enable_all_dalton_bundles(), parts.scope(None, ceiling=ceiling), patch.object(
        db_data_map, "get_cached_data_map", fake_get_cached
    ):
        allowed = map_builder.resolve_turn_server_reach(registry, ceiling)
        assert allowed is not None
        assert "dalton_sec" not in allowed
        assert "dalton_macro" not in allowed
        assert "dalton_research_all" not in allowed
        assert "dalton_company_wiki" not in allowed

        await map_builder.warm_turn_data_map(
            x_search_enabled=True,
            team_memory_enabled=False,
            allowed_connectors=allowed,
        )
        try:
            prompt = _render_system_prompt(team_memory_enabled=False)
        finally:
            map_builder.set_turn_data_map(None)

    dm = _extract_data_map(prompt)
    assert dm is not None
    assert "`market_quotes`" not in dm
    assert "`company_options_screener`" not in dm
    assert "`sec_filings`" not in dm
    assert "`dalton_sec`" not in dm
    assert "`dalton_macro`" not in dm
    assert "`dalton_research_all`" not in dm
    assert "`company-wiki`" not in dm
    assert "company-wiki" not in dm
    alt_line = next(line for line in dm.splitlines() if "高频另类数据" in line)
    assert "company-wiki" not in alt_line


@finance
@pytest.mark.asyncio
async def test_matrix_3_all_servers_disabled_and_explicit_empty_map_omits_block(deploy) -> None:
    """All disabled: real empty registry returns None from registry_servers -> frozenset(), explicit '' omits <data_map>."""
    deploy("finance")
    empty_registry = _make_registry(_http_server("dalton_company_wiki", enabled=False))
    assert ceiling_mod.registry_servers(empty_registry) is None
    fake_get_cached = create_autospec(db_data_map.get_cached_data_map, return_value=_cached_payload())

    with _enable_all_dalton_bundles(), parts.scope(None, ceiling=None), patch.object(
        db_data_map, "get_cached_data_map", fake_get_cached
    ):
        allowed = map_builder.resolve_turn_server_reach(empty_registry, None)
        assert allowed == frozenset()

        await map_builder.warm_turn_data_map(
            x_search_enabled=False,
            team_memory_enabled=False,
            allowed_connectors=allowed,
        )
        try:
            prompt = _render_system_prompt(team_memory_enabled=False)
        finally:
            map_builder.set_turn_data_map(None)

    dm = _extract_data_map(prompt)
    assert dm is not None
    assert "### 2. 已启用" not in dm
    assert "`company-wiki`" not in dm
    assert "`dalton_sec`" not in dm
    assert "`dalton_research_all`" not in dm

    # Explicit empty string must NOT fall back to the static map.
    map_builder.set_turn_data_map("")
    try:
        empty_prompt = _render_system_prompt(team_memory_enabled=True)
    finally:
        map_builder.set_turn_data_map(None)
    assert _extract_data_map(empty_prompt) is None


@finance
@pytest.mark.asyncio
async def test_matrix_4_switches_off_connectors_hides_user_and_builtin_connectors(deploy) -> None:
    """ToolCeiling.switches_off disabling connectors removes connectors from both reach and <data_map>."""
    deploy("finance")
    registry = _make_registry(
        _http_server("dalton_company_wiki", source="user"),
        _http_server("dalton_sec", source="builtin"),
    )
    ceiling = ToolCeiling(switches_off=frozenset({CONNECTORS}))
    fake_get_cached = create_autospec(db_data_map.get_cached_data_map, return_value=_cached_payload())

    with _enable_all_dalton_bundles(), parts.scope(None, ceiling=ceiling), patch.object(
        db_data_map, "get_cached_data_map", fake_get_cached
    ):
        allowed = map_builder.resolve_turn_server_reach(registry, ceiling)
        assert allowed is not None
        assert "dalton_company_wiki" not in allowed
        assert "dalton_sec" in allowed

        await map_builder.warm_turn_data_map(
            x_search_enabled=False,
            team_memory_enabled=False,
            allowed_connectors=allowed,
        )
        try:
            prompt = _render_system_prompt(team_memory_enabled=False)
        finally:
            map_builder.set_turn_data_map(None)

    dm = _extract_data_map(prompt)
    assert dm is not None
    assert "`company-wiki`" not in dm
    assert "`dalton_sec`" in dm


@finance
@pytest.mark.asyncio
async def test_matrix_5_external_caller_tier_filters_registry_and_data_map(deploy) -> None:
    """External member: servers hidden by filter_mcp_registry_for_caller and excluded_sources disappear from <data_map>."""
    deploy("finance")
    registry = _make_registry(
        _http_server("dalton_research_all"),
        _http_server("dalton_company_wiki"),
        _http_server("dalton_sec"),
    )
    fake_get_cached = create_autospec(db_data_map.get_cached_data_map, return_value=_cached_payload())
    fake_policy = create_autospec(
        research_source_access._load_backend_external_policy,
        return_value=({"company-wiki": False}, False),
    )
    fake_catalog = create_autospec(
        research_source_access.resolve_source_catalog_async,
        return_value=research_source_access.collect_local_source_catalog(),
    )
    fake_excluded = create_autospec(
        research_source_access.resolve_external_unreadable_source_ids_async,
        return_value=frozenset({"company-wiki"}),
    )

    with (
        _enable_all_dalton_bundles(),
        parts.scope(None, ceiling=None),
        patch.object(db_data_map, "get_cached_data_map", fake_get_cached),
        patch.object(research_source_access, "_load_backend_external_policy", fake_policy),
        patch.object(research_source_access, "resolve_source_catalog_async", fake_catalog),
        patch.object(
            research_source_access,
            "resolve_external_unreadable_source_ids_async",
            fake_excluded,
        ),
    ):
        filtered_registry, was_filtered = await research_source_access.filter_mcp_registry_for_caller(
            registry, caller_tier="external", user_id="ext-user"
        )
        assert was_filtered is True
        allowed = map_builder.resolve_turn_server_reach(filtered_registry, None)
        assert allowed is not None
        assert "dalton_company_wiki" not in allowed

        await map_builder.warm_turn_data_map(
            x_search_enabled=False,
            team_memory_enabled=False,
            caller_tier="external",
            allowed_connectors=allowed,
        )
        try:
            prompt = _render_system_prompt(team_memory_enabled=False)
        finally:
            map_builder.set_turn_data_map(None)

    dm = _extract_data_map(prompt)
    assert dm is not None
    assert "`company-wiki`" not in dm
    assert "company-wiki" not in dm
    assert "`dalton_sec`" in dm


@finance
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["miss", "timeout", "db_error", "legacy_no_payload"])
async def test_matrix_6_cache_failures_share_static_fallback_and_filter_connectors(
    deploy, mode: str
) -> None:
    """Cache miss, timeout, DB error, and legacy payload-less rows all use static fallback with allowed_connectors."""
    deploy("finance")
    allowed = frozenset({"dalton_sec"})

    async def _slow(
        cache_date: date,
        *,
        capabilities_fingerprint: str | None = None,
        conn: Any = None,
    ) -> dict[str, object]:
        _ = (cache_date, capabilities_fingerprint, conn)
        await asyncio.sleep(0.2)
        return _cached_payload()

    impls = {
        "miss": create_autospec(db_data_map.get_cached_data_map, return_value=None),
        "timeout": create_autospec(db_data_map.get_cached_data_map, side_effect=_slow),
        "db_error": create_autospec(
            db_data_map.get_cached_data_map, side_effect=RuntimeError("db down")
        ),
        "legacy_no_payload": create_autospec(
            db_data_map.get_cached_data_map,
            return_value={
                "rendered_markdown": "## Dalton 数据地图\n- `company-wiki`[research/公司资料库|可用|`dalton_company_wiki`]:不应保留"
            },
        ),
    }
    impl = impls[mode]

    with _enable_all_dalton_bundles(), parts.scope(None, ceiling=None), patch.object(
        db_data_map, "get_cached_data_map", impl
    ):
        md = await map_builder.get_or_build_data_map_markdown(
            timeout_s=0.01 if mode == "timeout" else 2.0,
            x_search_enabled=False,
            team_memory_enabled=False,
            allowed_connectors=allowed,
        )
        map_builder.set_turn_data_map(md)
        try:
            prompt = _render_system_prompt(team_memory_enabled=False)
        finally:
            map_builder.set_turn_data_map(None)

    dm = _extract_data_map(prompt)
    assert dm is not None
    assert "未体检" in dm
    assert "`company-wiki`" not in dm
    assert "`dalton_sec`" in dm


@pytest.mark.asyncio
async def test_matrix_6_cancelled_error_propagates() -> None:
    fake_get_cached = create_autospec(
        db_data_map.get_cached_data_map,
        side_effect=asyncio.CancelledError,
    )
    with patch.object(db_data_map, "get_cached_data_map", fake_get_cached):
        with pytest.raises(asyncio.CancelledError):
            await map_builder.get_or_build_data_map_markdown(allowed_connectors=frozenset())


@finance
def test_matrix_7_freeze_turn_data_map_isolation(deploy) -> None:
    """Rerendering matches initial render byte-for-byte (both non-empty and ''), and ContextVar resets cleanly."""
    deploy("finance")
    loader = PromptLoader()

    def _render() -> str:
        return loader.get_system_prompt(role="analyst", team_memory_enabled=False)

    # Non-empty pre-warmed map stays byte-identical even if caller mutates ContextVar before rerender.
    warm_md = "## Dalton 数据地图\n### 1. 直接工具\n- `WebSearch`(全网新闻|可用):公开媒体。"
    map_builder.set_turn_data_map(warm_md)
    try:
        wrapped = map_builder.freeze_turn_data_map_for_render(_render, team_memory_enabled=False)
    finally:
        map_builder.set_turn_data_map(None)

    first = wrapped()
    map_builder.set_turn_data_map("## Dalton 数据地图\n- `MUTATED`(不应出现):x")
    try:
        second = wrapped()
        assert map_builder.resolve_prompt_data_map() == "## Dalton 数据地图\n- `MUTATED`(不应出现):x"
    finally:
        map_builder.set_turn_data_map(None)
    assert _extract_data_map(first) == warm_md
    assert second == first

    # Explicit empty map stays omitted on rerender.
    map_builder.set_turn_data_map("")
    try:
        wrapped_empty = map_builder.freeze_turn_data_map_for_render(_render, team_memory_enabled=False)
    finally:
        map_builder.set_turn_data_map(None)
    assert _extract_data_map(wrapped_empty()) is None
    assert _extract_data_map(wrapped_empty()) is None


@finance
def test_empty_registry_with_market_data_ceiling_returns_empty_frozenset(deploy) -> None:
    """Empty registry (registry_servers -> None) + market_data off yields empty frozenset."""
    deploy("finance")
    empty_registry = _make_registry(_http_server("dalton_sec", enabled=False))
    assert ceiling_mod.registry_servers(empty_registry) is None
    ceiling = ToolCeiling.of(["market_data"], None)

    with _enable_all_dalton_bundles(), parts.scope(None, ceiling=ceiling):
        allowed = map_builder.resolve_turn_server_reach(empty_registry, ceiling)

    assert allowed == frozenset()


@finance
def test_disabling_only_dalton_sec_strips_wrapper_clause_keeps_get_sec_filing(deploy) -> None:
    """Disabling only dalton_sec (keeping market_data and code) drops the tools.dalton_sec clause only."""
    deploy("finance")

    with _enable_all_dalton_bundles(), parts.scope(None, ceiling=None):
        md_without_sec = map_builder.render_data_map_markdown(
            health_map={},
            x_search_enabled=False,
            team_memory_enabled=False,
            allowed_connectors=frozenset({"dalton_macro", "dalton_research_all"}),
        )
        md_with_sec = map_builder.render_data_map_markdown(
            health_map={},
            x_search_enabled=False,
            team_memory_enabled=False,
            allowed_connectors=frozenset({"dalton_sec", "dalton_macro"}),
        )

    sec_line_off = next(line for line in md_without_sec.splitlines() if line.startswith("- `sec_filings`"))
    assert "`get_sec_filing`" in sec_line_off
    assert "tools.dalton_sec" not in sec_line_off
    assert "ExecuteCode" not in sec_line_off
    assert sec_line_off.endswith("。")
    assert "`dalton_macro`" in md_without_sec

    sec_line_on = next(line for line in md_with_sec.splitlines() if line.startswith("- `sec_filings`"))
    assert "`get_sec_filing`" in sec_line_on
    assert "tools.dalton_sec.get_company_facts" in sec_line_on


@finance
def test_web_and_market_data_off_with_team_memory_off_omits_empty_section_1(deploy) -> None:
    """When web and market_data are off and team_memory_enabled=False, no empty direct-tools heading remains."""
    deploy("finance")
    ceiling = ToolCeiling.of(["web", "market_data"], None)

    with _enable_all_dalton_bundles(), parts.scope(None, ceiling=ceiling):
        md = map_builder.render_data_map_markdown(
            health_map={},
            x_search_enabled=True,
            team_memory_enabled=False,
            allowed_connectors=frozenset({"dalton_company_wiki"}),
        )
        static_md = map_builder.render_static_data_map_markdown(
            x_search_enabled=True,
            team_memory_enabled=False,
            allowed_connectors=frozenset(),
        )

    assert "直接工具与对话归档" not in md
    assert "直接工具" not in md
    assert "`conversation_search`" not in md
    assert md.splitlines()[0] == "## Dalton 数据地图"
    assert md.splitlines()[1].startswith("### 1. 已启用的研究连接器")

    assert "直接工具与对话归档" not in static_md
    assert "直接工具" not in static_md
    assert "`conversation_search`" not in static_md
    assert "已启用的研究连接器" not in static_md
    assert static_md.splitlines()[1].startswith("### 1. 明确没有的数据")


def test_budget_trim_finds_connector_section_when_section_1_is_omitted(deploy) -> None:
    """With section 1 omitted the connector section is numbered 1; the budget trim must still apply."""
    deploy("finance")
    ceiling = ToolCeiling.of(["web", "market_data"], None)

    with _enable_all_dalton_bundles(), parts.scope(None, ceiling=ceiling):
        allowed = frozenset(
            str(r["server_name"])
            for r in map_builder.merge_catalog_routes()
            if r.get("server_name")
        )
        full = map_builder.render_data_map_markdown(
            health_map={},
            team_memory_enabled=False,
            allowed_connectors=allowed,
            max_tokens=100000,
        )
        trimmed = map_builder.render_data_map_markdown(
            health_map={},
            team_memory_enabled=False,
            allowed_connectors=allowed,
            max_tokens=max(1, map_builder.estimate_data_map_tokens(full) // 3),
        )

    assert full.splitlines()[1].startswith("### 1. 已启用的研究连接器")
    assert "…其余路由见 `catalog()`" in trimmed
    assert len(trimmed) < len(full)
