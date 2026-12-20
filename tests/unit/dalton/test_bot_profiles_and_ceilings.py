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
