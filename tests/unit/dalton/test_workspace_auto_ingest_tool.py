"""Unit tests for the analyst-only ``set_workspace_auto_ingest`` tool."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import create_autospec

import pytest
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.types import Command

from src.dalton import capabilities as cap_mod
from src.dalton.capabilities import CapabilityId
from src.dalton.tools import build_dalton_tools, workspace_switch_tools as ws_mod
from src.tools.secretary._commands import puts_card

USER_ID = "u-analyst-1"
WS_ID = "11111111-1111-4111-8111-111111111111"


def _payload(cmd: Command) -> dict[str, Any]:
    return json.loads(cmd.update["messages"][0].content)


def test_tool_schema_exposes_only_enabled_and_puts_card() -> None:
    tool = ws_mod.build_workspace_auto_ingest_tool()
    assert tool.name == "set_workspace_auto_ingest"
    params = convert_to_openai_tool(tool)["function"]["parameters"]
    assert set(params["properties"]) == {"enabled"}
    assert puts_card("set_workspace_auto_ingest", {"enabled": True}) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_forwards_current_workspace_id_to_workspaces_settings(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    expected = Command(update={"messages": []})
    spy = create_autospec(ws_mod.workspaces_settings, return_value=expected)
    monkeypatch.setattr(ws_mod, "workspaces_settings", spy)

    tool = ws_mod.build_workspace_auto_ingest_tool()
    config = {
        "configurable": {"user_id": USER_ID, "workspace_id": WS_ID},
        "metadata": {"origin": "user"},
    }
    result = await tool.ainvoke(
        {
            "name": "set_workspace_auto_ingest",
            "args": {"enabled": enabled},
            "id": "call-1",
            "type": "tool_call",
        },
        config=config,
    )

    assert result is not None
    spy.assert_awaited_once()
    call = spy.await_args
    assert call.args == (USER_ID, "set_auto_ingest", WS_ID, enabled, "call-1")
    assert call.kwargs["config"]["configurable"] == config["configurable"]
    assert call.kwargs["config"]["metadata"] == config["metadata"]


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace_id", [None, "", "home"])
async def test_refuses_home_workspace_reference(
    monkeypatch: pytest.MonkeyPatch, workspace_id: str | None
) -> None:
    monkeypatch.setattr(
        ws_mod,
        "has_capability",
        create_autospec(
            ws_mod.has_capability,
            side_effect=lambda cap: cap is CapabilityId.COMPANY_WIKI,
        ),
    )
    tool = ws_mod.build_workspace_auto_ingest_tool()
    configurable: dict[str, Any] = {"user_id": USER_ID}
    if workspace_id is not None:
        configurable["workspace_id"] = workspace_id
    cmd = await tool.coroutine(
        enabled=True,
        config={"configurable": configurable, "metadata": {"origin": "user"}},
        tool_call_id="call-home",
    )
    assert _payload(cmd) == {"success": False, "error": ws_mod.HOME_AUTO_INGEST_ERROR}


@pytest.mark.asyncio
async def test_refuses_reserved_home_workspace_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ws_mod,
        "has_capability",
        create_autospec(
            ws_mod.has_capability,
            side_effect=lambda cap: cap is CapabilityId.COMPANY_WIKI,
        ),
    )
    monkeypatch.setattr(
        ws_mod,
        "_read_auto_ingest",
        create_autospec(
            ws_mod._read_auto_ingest,
            return_value=({"workspace_id": WS_ID, "is_home": True}, None, object()),
        ),
    )
    tool = ws_mod.build_workspace_auto_ingest_tool()
    cmd = await tool.coroutine(
        enabled=True,
        config={
            "configurable": {"user_id": USER_ID, "workspace_id": WS_ID},
            "metadata": {"origin": "user"},
        },
        tool_call_id="call-home-row",
    )
    assert _payload(cmd) == {"success": False, "error": ws_mod.HOME_AUTO_INGEST_ERROR}


@pytest.mark.parametrize(
    ("role", "tier", "caps", "expected"),
    [
        ("analyst", "internal", frozenset({CapabilityId.COMPANY_WIKI}), True),
        ("analyst", "admin", frozenset({CapabilityId.SALES_NOTES}), True),
        (
            "chief_of_staff",
            "internal",
            frozenset({CapabilityId.COMPANY_WIKI, CapabilityId.SALES_NOTES}),
            False,
        ),
        (
            "analyst",
            "external",
            frozenset({CapabilityId.COMPANY_WIKI, CapabilityId.SALES_NOTES}),
            False,
        ),
        ("analyst", "internal", frozenset(), False),
    ],
)
def test_registry_gates_by_role_tier_and_capability(
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    tier: str,
    caps: frozenset[CapabilityId],
    expected: bool,
) -> None:
    fake_caps = create_autospec(cap_mod.effective_capabilities, return_value=caps)
    monkeypatch.setattr(cap_mod, "effective_capabilities", fake_caps)
    monkeypatch.setattr("src.dalton.tools.effective_capabilities", fake_caps)
    names = {t.name for t in build_dalton_tools(role, None, user_tier=tier)}
    assert ("set_workspace_auto_ingest" in names) is expected
