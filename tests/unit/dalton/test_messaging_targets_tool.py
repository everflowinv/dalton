"""Dalton tests for ``list_message_targets`` wrapper and CLI-off reference rewriting."""

from __future__ import annotations

from unittest.mock import create_autospec

import pytest

import src.dalton.settings as dalton_settings
import src.server.services.message_targets as message_targets_svc
from src.config import env
from src.tools.messaging import tools as messaging
from src.tools.messaging.tools import build_messaging_tools

CONFIGURABLE = {
    "user_id": "user-1",
    "thread_id": "thread-1",
    "run_id": "run-1",
    "workspace_id": "ws-1",
    "platform": "discord",
}


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(env, "CHANNEL_GATEWAY_URL", "https://gateway.example")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "svc-token")


def _tool(name: str, role: str = "analyst"):
    return {t.name: t for t in build_messaging_tools(role)}[name]


@pytest.mark.asyncio
async def test_list_message_targets_delegates_to_upstream_listing(configured, monkeypatch):
    fake_listing = create_autospec(message_targets_svc.listing, return_value="targets ok")
    monkeypatch.setattr(message_targets_svc, "listing", fake_listing)
    monkeypatch.setattr(
        messaging,
        "shared_org_of",
        create_autospec(messaging.shared_org_of, return_value=None),
    )

    content = await _tool("list_message_targets").coroutine(
        config={"configurable": CONFIGURABLE}
    )

    assert content == "targets ok"
    fake_listing.assert_awaited_once_with(
        message_targets_svc.Asker(
            user_id=CONFIGURABLE["user_id"],
            thread_id=CONFIGURABLE["thread_id"],
            run_id=CONFIGURABLE["run_id"],
            platform=CONFIGURABLE["platform"],
        )
    )


@pytest.mark.asyncio
async def test_list_message_targets_refuses_shared_workspace(configured, monkeypatch):
    fake_listing = create_autospec(message_targets_svc.listing, return_value="should not run")
    monkeypatch.setattr(message_targets_svc, "listing", fake_listing)
    monkeypatch.setattr(
        messaging,
        "shared_org_of",
        create_autospec(messaging.shared_org_of, return_value="org-1"),
    )

    content = await _tool("list_message_targets").coroutine(
        config={"configurable": CONFIGURABLE}
    )

    assert content == messaging._SHARED_REFUSAL
    fake_listing.assert_not_awaited()


@pytest.mark.parametrize(
    ("cli_enabled", "expected", "absent"),
    [
        (False, "`list_message_targets`", "`la message targets`"),
        (True, "`la message targets`", "`list_message_targets`"),
    ],
)
def test_message_targets_ref_follows_cli_switch(
    configured, monkeypatch, cli_enabled, expected, absent
):
    monkeypatch.setattr(
        dalton_settings,
        "is_computer_cli_tokens_enabled",
        create_autospec(
            dalton_settings.is_computer_cli_tokens_enabled,
            return_value=cli_enabled,
        ),
    )
    tool = _tool("send_message")
    target = tool.tool_call_schema.model_json_schema()["properties"]["target"]["description"]
    assert expected in target
    assert absent not in target
    assert expected in tool.description
    assert absent not in tool.description


@pytest.mark.asyncio
async def test_list_message_agents_delegates_to_upstream_listing(monkeypatch):
    import src.server.services.agent_targets as agent_targets_svc
    from src.dalton.messaging_targets import agent_message_tools
    from src.tools.agent_messages.tool import build_message_agent_tool

    ws_uuid = "55555555-5555-5555-5555-555555555555"
    fake_listing = create_autospec(agent_targets_svc.listing, return_value="agents ok")
    monkeypatch.setattr(agent_targets_svc, "listing", fake_listing)

    tools = {t.name: t for t in agent_message_tools(build_message_agent_tool("analyst"))}
    assert set(tools) == {"message_agent", "list_message_agents"}

    content = await tools["list_message_agents"].coroutine(
        config={"configurable": CONFIGURABLE},
        workspace_id=f"  {ws_uuid.upper()}  ",
        limit=500,
        offset=-2,
    )
    assert content == "agents ok"
    fake_listing.assert_awaited_once_with(
        CONFIGURABLE["user_id"],
        CONFIGURABLE["thread_id"],
        workspace_id=ws_uuid,
        limit=agent_targets_svc.PAGE_MAX,
        offset=0,
    )


@pytest.mark.asyncio
async def test_list_message_agents_normalizes_home_and_rejects_invalid_workspace_id(monkeypatch):
    import src.server.services.agent_targets as agent_targets_svc
    from src.dalton.messaging_targets import list_message_agents
    from src.server.database.home_workspace import get_home_workspace_id

    fake_listing = create_autospec(agent_targets_svc.listing, return_value="agents ok")
    monkeypatch.setattr(agent_targets_svc, "listing", fake_listing)

    invalid = await list_message_agents(
        config={"configurable": CONFIGURABLE},
        workspace_id="not-a-uuid",
    )
    assert invalid == "workspace_id is not a workspace id"
    fake_listing.assert_not_awaited()

    home_content = await list_message_agents(
        config={"configurable": CONFIGURABLE},
        workspace_id="  home  ",
    )
    assert home_content == "agents ok"
    fake_listing.assert_awaited_once_with(
        CONFIGURABLE["user_id"],
        CONFIGURABLE["thread_id"],
        workspace_id=get_home_workspace_id(CONFIGURABLE["user_id"]),
        limit=agent_targets_svc.PAGE,
        offset=0,
    )

    fake_listing.reset_mock()
    await list_message_agents(config={"configurable": CONFIGURABLE}, workspace_id="   ")
    fake_listing.assert_awaited_once_with(
        CONFIGURABLE["user_id"],
        CONFIGURABLE["thread_id"],
        workspace_id=None,
        limit=agent_targets_svc.PAGE,
        offset=0,
    )


def test_list_message_agents_reads_pagination_from_upstream(monkeypatch):
    import src.server.services.agent_targets as agent_targets_svc
    from src.dalton.messaging_targets import build_list_message_agents_tool

    monkeypatch.setattr(agent_targets_svc, "PAGE", 17)
    monkeypatch.setattr(agent_targets_svc, "PAGE_MAX", 42)
    tool = build_list_message_agents_tool()
    props = tool.tool_call_schema.model_json_schema()["properties"]
    assert props["limit"]["default"] == 17
    assert "default 17, max 42" in tool.description


@pytest.mark.parametrize(
    ("cli_enabled", "expected", "absent"),
    [
        (False, "`list_message_agents`", "`la message agents`"),
        (True, "`la message agents`", "`list_message_agents`"),
    ],
)
def test_message_agents_ref_follows_cli_switch(monkeypatch, cli_enabled, expected, absent):
    from src.dalton.messaging_targets import agent_message_tools
    from src.tools.agent_messages.tool import build_message_agent_tool

    monkeypatch.setattr(
        dalton_settings,
        "is_computer_cli_tokens_enabled",
        create_autospec(
            dalton_settings.is_computer_cli_tokens_enabled,
            return_value=cli_enabled,
        ),
    )
    tools = {t.name: t for t in agent_message_tools(build_message_agent_tool("analyst"))}
    assert expected in tools["message_agent"].description
    assert absent not in tools["message_agent"].description


@pytest.mark.asyncio
@pytest.mark.parametrize("cli_enabled", [False, True])
async def test_listing_and_message_agent_results_rewrite_cli_refs(configured, monkeypatch, cli_enabled):
    import src.server.services.agent_targets as agent_targets_svc
    from src.dalton.messaging_targets import agent_message_tools, list_message_agents
    from src.tools.agent_messages.tool import build_message_agent_tool

    monkeypatch.setattr(
        dalton_settings,
        "is_computer_cli_tokens_enabled",
        create_autospec(
            dalton_settings.is_computer_cli_tokens_enabled,
            return_value=cli_enabled,
        ),
    )
    raw_agents = (
        "Run `la message targets`. "
        "No conversations past --offset 20; pass --offset 20; --workspace lists one."
    )
    monkeypatch.setattr(
        agent_targets_svc,
        "listing",
        create_autospec(agent_targets_svc.listing, return_value=raw_agents),
    )
    agents_text = await list_message_agents(config={"configurable": CONFIGURABLE})
    if cli_enabled:
        assert agents_text == raw_agents
    else:
        assert "la message targets" not in agents_text
        assert "list_message_targets" in agents_text
        assert "--offset" not in agents_text
        assert "offset 20" in agents_text
        assert "--workspace" not in agents_text
        assert "workspace_id lists one." in agents_text

    raw_targets = "For other agents, run `la message agents`."
    monkeypatch.setattr(
        message_targets_svc,
        "listing",
        create_autospec(message_targets_svc.listing, return_value=raw_targets),
    )
    monkeypatch.setattr(
        messaging,
        "shared_org_of",
        create_autospec(messaging.shared_org_of, return_value=None),
    )
    targets_text = await _tool("list_message_targets").coroutine(
        config={"configurable": CONFIGURABLE}
    )
    if cli_enabled:
        assert targets_text == raw_targets
    else:
        assert "la message agents" not in targets_text
        assert "list_message_agents" in targets_text

    from src.server.database import bots as bots_db
    from src.server.services import agent_messages as agent_messages_svc

    monkeypatch.setattr(
        bots_db,
        "conversation_by_handle",
        create_autospec(bots_db.conversation_by_handle, return_value=None),
    )
    monkeypatch.setattr(
        agent_messages_svc,
        "send",
        create_autospec(
            agent_messages_svc.send,
            return_value=agent_messages_svc.SendResult(None, "bad_target"),
        ),
    )
    tools = {t.name: t for t in agent_message_tools(build_message_agent_tool("analyst"))}
    content, _ = await tools["message_agent"].coroutine(
        target="@ghost",
        text="hi",
        tool_call_id="tc-1",
        config={"configurable": CONFIGURABLE},
        state={"messages": []},
    )
    if cli_enabled:
        assert "`la message agents`" in content
    else:
        assert "la message agents" not in content
        assert "`list_message_agents`" in content
