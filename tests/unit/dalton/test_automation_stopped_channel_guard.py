"""Tests for skipping ``automation_stopped`` notices on channel-bound origin threads."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import create_autospec, patch

import psycopg
import pytest

from src.dalton.automations.stop_notice_guard import should_enqueue_automation_stopped
from src.server.agent_files.automations import render_automations_readme
from src.server.database import agent_messages
from src.server.database.automation_executions import _count_strike

THREAD_ID = "00000000-0000-0000-0000-0000000000c1"
AUTOMATION_ID = "00000000-0000-0000-0000-0000000000a1"
USER_ID = "11111111-1111-1111-1111-111111111111"


def _make_cursor(rows: list[dict[str, Any] | None]) -> Any:
    """Build an autospecced ``psycopg.AsyncCursor`` returning scripted rows."""
    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.execute.return_value = cur
    cur.fetchone.side_effect = list(rows)
    return cur


def _disabled_row() -> dict[str, Any]:
    return {
        "failure_count": 3,
        "disabled": True,
        "automation_id": AUTOMATION_ID,
        "user_id": USER_ID,
        "name": "Morning Brief",
        "file_name": "morning.json",
        "disable_reason": "max_failures",
        "saved_from_thread_id": THREAD_ID,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "external_id"),
    [
        ("feishu", "feishu:oc_123"),
        ("weixin", "weixin:wx_1"),
        ("discord", "discord:ch_1"),
        ("telegram", None),
        (None, "feishu:oc_legacy"),
    ],
)
async def test_channel_origin_thread_skips_automation_stopped_enqueue(
    platform: str | None,
    external_id: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Channel-bound origin threads (via platform or external_id) must NOT enqueue."""
    cur = _make_cursor(
        [
            _disabled_row(),
            {"platform": platform, "external_id": external_id},
        ]
    )
    enq = create_autospec(agent_messages.enqueue_automation_stopped)

    with (
        patch.object(agent_messages, "enqueue_automation_stopped", enq),
        caplog.at_level(logging.INFO, logger="src.dalton.automations.stop_notice_guard"),
    ):
        count = await _count_strike(cur, AUTOMATION_ID, fuse=False)

    assert count == 3
    enq.assert_not_awaited()
    assert cur.execute.await_count == 2
    assert any("channel-bound" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_watched_web_thread_in_channel_gateway_skips_automation_stopped_enqueue(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A web thread bound to a channel watch/inbound record must NOT enqueue."""
    cur = _make_cursor(
        [
            _disabled_row(),
            {"platform": "web", "external_id": None},
            None,  # dalton_channel_inbound_events
            None,  # dalton_channel_background_runs
            {
                "dalton_user_id": USER_ID,
                "platform": "feishu",
                "target_address": "feishu:oc_123",
                "scope_key": "chat:oc_123",
                "thread_scope_key": "chat:oc_123",
                "generation": 1,
                "thread_id": THREAD_ID,
            },  # dalton_channel_thread_watches
        ]
    )
    enq = create_autospec(agent_messages.enqueue_automation_stopped)

    with (
        patch.object(agent_messages, "enqueue_automation_stopped", enq),
        caplog.at_level(logging.INFO, logger="src.dalton.automations.stop_notice_guard"),
    ):
        count = await _count_strike(cur, AUTOMATION_ID, fuse=False)

    assert count == 3
    enq.assert_not_awaited()
    assert cur.execute.await_count == 5
    assert any("thread_watches" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["web", "market_view:AAPL", None])
async def test_web_origin_thread_enqueues_automation_stopped(
    platform: str | None,
) -> None:
    """Web/in-app origin threads without channel bindings enqueue normally."""
    disabled = _disabled_row()
    cur = _make_cursor(
        [
            disabled,
            {"platform": platform, "external_id": None},
            None,  # dalton_channel_inbound_events
            None,  # dalton_channel_background_runs
            None,  # dalton_channel_thread_watches
        ]
    )
    enq = create_autospec(agent_messages.enqueue_automation_stopped)

    with patch.object(agent_messages, "enqueue_automation_stopped", enq):
        count = await _count_strike(cur, AUTOMATION_ID, fuse=False)

    assert count == 3
    enq.assert_awaited_once_with(cur, disabled)
    assert cur.execute.await_count == 5


@pytest.mark.asyncio
async def test_guard_returns_false_for_invalid_saved_from_thread_id() -> None:
    cur = _make_cursor([])
    assert (
        await should_enqueue_automation_stopped(
            cur, {"automation_id": AUTOMATION_ID, "saved_from_thread_id": "not-a-uuid"}
        )
        is False
    )
    cur.execute.assert_not_awaited()


def test_automations_readme_omits_message_agent_and_qualifies_stop_notice() -> None:
    readme = " ".join(render_automations_readme().split())
    assert "message_agent" not in readme
    assert "Reporting to a conversation" not in readme
    assert "- reporting:" not in readme
    assert (
        "If failures stop the automation, the conversation that saved it is told, "
        "unless that conversation is connected to a chat app."
    ) in readme
