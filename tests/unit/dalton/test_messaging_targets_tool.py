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
