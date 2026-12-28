"""Tests for ``message_agent`` step 1: refusing sends to channel-bound threads."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, get_args
from unittest.mock import create_autospec, patch

import psycopg
import pytest
from harness.agent.wire import TurnOrigin

from src.dalton.automations import stop_notice_guard as guard
from src.server.database import pool
from src.server.services import agent_messages as svc
from src.tools.agent_messages import tool as msg_tool

USER = "11111111-1111-1111-1111-111111111111"
SENDER = "22222222-2222-2222-2222-222222222222"
TARGET = "33333333-3333-3333-3333-333333333333"
WS = "55555555-5555-5555-5555-555555555555"
AUTOMATION_ID = "00000000-0000-0000-0000-0000000000a1"


def _thread_row(thread_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "thread_id": thread_id,
        "user_id": USER,
        "thread_user_id": USER,
        "personal": True,
        "archived_at": None,
        "workspace_status": "active",
        "workspace_id": WS,
        "workspace_name": "Ws",
        "computer_id": "comp-1",
        "title": "Target Thread",
        **extra,
    }


def _make_cursor(rows: list[dict[str, Any] | None]) -> Any:
    """Build an autospecced ``psycopg.AsyncCursor`` yielding scripted rows."""
    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = None
    cur.execute.return_value = cur
    cur.fetchone.side_effect = list(rows)
    return cur


def _make_pool_getter(cur: Any) -> Any:
    """Build an autospecced ``pool.get_db_connection`` yielding a connection with ``cur``."""
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.cursor.return_value = cur

    @asynccontextmanager
    async def _ctx(_conn: Any = None):
        yield conn

    return create_autospec(pool.get_db_connection, side_effect=_ctx)


async def _send_with_channel_rows(
    channel_rows: list[dict[str, Any] | None],
    *,
    sender_id: str = SENDER,
    target_id: str = TARGET,
) -> tuple[svc.SendResult, Any, Any]:
    reads = {
        target_id: _thread_row(target_id, title="Target Thread"),
        sender_id: _thread_row(sender_id, title="Sender Thread"),
    }
    cur = _make_cursor(channel_rows)
    enq = create_autospec(svc.db.enqueue_agent_message, return_value="written")
    count_pair = create_autospec(svc._count_pair, return_value=("k", 1))
    read_thread = create_autospec(svc.db.read_thread, side_effect=lambda tid: reads.get(tid))
    has_messaged = create_autospec(svc.db.has_messaged, return_value=False)
    message_written = create_autospec(svc.db.written, return_value=None)
    nudge = create_autospec(svc._nudge)
    is_home = create_autospec(svc.is_home_id, return_value=False)
    from src.dalton.services import personal_integration_guard as personal_guard

    dispatch_guard = create_autospec(
        personal_guard.check_personal_thread_dispatch_allowed,
        return_value=(True, None),
    )

    with (
        patch.object(pool, "get_db_connection", _make_pool_getter(cur)),
        patch.object(svc.db, "read_thread", read_thread),
        patch.object(svc.db, "has_messaged", has_messaged),
        patch.object(svc.db, "written", message_written),
        patch.object(svc.db, "enqueue_agent_message", enq),
        patch.object(svc, "_count_pair", count_pair),
        patch.object(svc, "_nudge", nudge),
        patch.object(svc, "is_home_id", is_home),
        patch.object(personal_guard, "check_personal_thread_dispatch_allowed", dispatch_guard),
    ):
        result = await svc.send(
            user_id=USER,
            sender_thread_id=sender_id,
            run_id="r-1",
            origin=TurnOrigin("agent", "cli", thread_id=target_id),
            target_thread_id=target_id,
            text="update for you",
            message_id="m-channel-1",
        )
    return result, enq, count_pair


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "external_id"),
    [
        ("feishu", "feishu:oc_123"),
        ("weixin", "weixin:wx_1"),
        ("discord", "discord:ch_1"),
        ("telegram", None),
        (None, "feishu:oc_legacy"),
        ("web", "feishu:oc_external_only"),
    ],
)
async def test_send_refuses_channel_bound_target_by_thread_columns(
    platform: str | None,
    external_id: str | None,
) -> None:
    """Target bound via ``platform`` or ``external_id`` is refused with ``channel_bound``."""
    result, enq, count_pair = await _send_with_channel_rows(
        [{"platform": platform, "external_id": external_id}]
    )

    assert result.refusal == "channel_bound"
    assert not result.sent
    assert result.thread_id == TARGET
    assert result.title == "Target Thread"
    assert result.workspace_name == "Ws"
    enq.assert_not_awaited()
    count_pair.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_rows",
    [
        # Matched in dalton_channel_inbound_events
        [
            {
                "dalton_user_id": USER,
                "platform": "feishu",
                "target_address": "feishu:oc_123",
                "thread_scope_key": "chat:oc_123",
                "thread_id": TARGET,
            },
        ],
        # Matched in dalton_channel_background_runs (triggers scope lookups)
        [
            None,
            {
                "dalton_user_id": USER,
                "platform": "weixin",
                "target_address": "weixin:wx_1",
                "thread_id": TARGET,
            },
            None,  # _resolve_thread_scope_key_for_thread watch lookup
            None,  # _resolve_thread_scope_key_for_thread inbound lookup
        ],
        # Matched in dalton_channel_thread_watches
        [
            None,
            None,
            {
                "dalton_user_id": USER,
                "platform": "feishu",
                "target_address": "feishu:oc_123",
                "scope_key": "chat:oc_123",
                "thread_scope_key": "chat:oc_123",
                "generation": 1,
                "thread_id": TARGET,
            },
        ],
    ],
    ids=["inbound_events", "background_runs", "thread_watches"],
)
async def test_send_refuses_channel_bound_target_by_channel_tables(
    source_rows: list[dict[str, Any] | None],
) -> None:
    """Target with web/null columns but a row in any channel gateway table is refused."""
    result, enq, count_pair = await _send_with_channel_rows(
        [{"platform": "web", "external_id": None}, *source_rows]
    )

    assert result.refusal == "channel_bound"
    assert not result.sent
    enq.assert_not_awaited()
    count_pair.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["web", "market_view:AAPL", None])
async def test_send_allows_unbound_web_target_even_from_channel_sender(
    platform: str | None,
) -> None:
    """Unbound web targets receive messages normally (channel -> web is allowed)."""
    result, enq, count_pair = await _send_with_channel_rows(
        [
            {"platform": platform, "external_id": None},
            None,  # dalton_channel_inbound_events
            None,  # dalton_channel_background_runs
            None,  # dalton_channel_thread_watches
        ]
    )

    assert result.sent
    assert result.refusal is None
    assert result.message_id == "m-channel-1"
    count_pair.assert_awaited_once_with(SENDER, TARGET)
    enq.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rows", "expected_bound"),
    [
        ([{"platform": "feishu", "external_id": "feishu:oc_1"}], True),
        ([{"platform": None, "external_id": "feishu:oc_legacy"}], True),
        (
            [
                {"platform": "web", "external_id": None},
                None,
                None,
                {
                    "dalton_user_id": USER,
                    "platform": "feishu",
                    "target_address": "feishu:oc_123",
                    "scope_key": "chat:oc_123",
                    "thread_scope_key": "chat:oc_123",
                    "generation": 1,
                    "thread_id": TARGET,
                },
            ],
            True,
        ),
        (
            [
                {"platform": "web", "external_id": None},
                None,
                None,
                None,
            ],
            False,
        ),
    ],
)
async def test_thread_is_channel_bound_matches_automation_stop_guard(
    rows: list[dict[str, Any] | None],
    expected_bound: bool,
) -> None:
    """``thread_is_channel_bound`` and ``should_enqueue_automation_stopped`` share one rule."""
    cur_bound = _make_cursor(rows)
    cur_stop = _make_cursor(rows)

    bound = await guard.thread_is_channel_bound(cur_bound, TARGET)
    should_enqueue = await guard.should_enqueue_automation_stopped(
        cur_stop,
        {"automation_id": AUTOMATION_ID, "saved_from_thread_id": TARGET},
    )

    assert bound is expected_bound
    assert should_enqueue is (not expected_bound)
    assert cur_bound.execute.await_count == cur_stop.execute.await_count


@pytest.mark.asyncio
async def test_channel_bound_helpers_ignore_invalid_thread_id() -> None:
    cur = _make_cursor([])
    pool_getter = _make_pool_getter(cur)

    with patch.object(pool, "get_db_connection", pool_getter):
        assert await guard.thread_is_channel_bound(cur, "not-a-uuid") is False
        assert await guard.thread_is_channel_bound(cur, None) is False
        assert await guard.is_channel_bound("not-a-uuid") is False
        assert await guard.is_channel_bound(None) is False

    cur.execute.assert_not_awaited()
    pool_getter.assert_not_called()


def test_result_line_covers_channel_bound_and_all_refusals() -> None:
    """Every ``Refusal`` literal has a non-empty model-facing line (no ``KeyError``)."""
    from src.dalton.services.personal_integration_guard import PERSONAL_THREAD_DISPATCH_REFUSAL

    line = msg_tool.result_line(svc.SendResult(TARGET, "channel_bound"), TARGET)
    assert line.startswith("Not sent:")
    assert "chat app" in line

    for reason in get_args(svc.Refusal):
        if reason == "teammate_call":
            continue  # answered before the send, with the tool's own line
        rendered = msg_tool.result_line(svc.SendResult(TARGET, reason), TARGET)
        if reason == "personal_thread":
            assert rendered == PERSONAL_THREAD_DISPATCH_REFUSAL
        else:
            assert rendered.startswith("Not sent:")


@pytest.mark.asyncio
async def test_send_refuses_when_source_thread_carries_personal_data() -> None:
    """``message_agent`` reuses ``check_personal_thread_dispatch_allowed`` and surfaces its explanation."""
    from src.dalton.services import personal_integration_guard as personal_guard

    reads = {
        TARGET: _thread_row(TARGET, title="Target Thread"),
        SENDER: _thread_row(SENDER, title="Private Thread"),
    }
    enq = create_autospec(svc.db.enqueue_agent_message, return_value="written")
    count_pair = create_autospec(svc._count_pair, return_value=("k", 1))
    read_thread = create_autospec(svc.db.read_thread, side_effect=lambda tid: reads.get(tid))
    message_written = create_autospec(svc.db.written, return_value=None)
    is_home = create_autospec(svc.is_home_id, return_value=False)
    is_channel_bound = create_autospec(guard.is_channel_bound, return_value=False)
    dispatch_guard = create_autospec(
        personal_guard.check_personal_thread_dispatch_allowed,
        return_value=(False, personal_guard.PERSONAL_THREAD_DISPATCH_REFUSAL),
    )

    with (
        patch.object(svc.db, "read_thread", read_thread),
        patch.object(svc.db, "written", message_written),
        patch.object(svc.db, "enqueue_agent_message", enq),
        patch.object(svc, "_count_pair", count_pair),
        patch.object(svc, "is_home_id", is_home),
        patch.object(guard, "is_channel_bound", is_channel_bound),
        patch.object(personal_guard, "check_personal_thread_dispatch_allowed", dispatch_guard),
    ):
        result = await svc.send(
            user_id=USER,
            sender_thread_id=SENDER,
            run_id="r-1",
            origin=TurnOrigin("agent", "cli", thread_id=TARGET),
            target_thread_id=TARGET,
            text="update for you",
            message_id="m-personal-1",
        )

    assert result.refusal == "personal_thread"
    assert not result.sent
    assert (
        msg_tool.result_line(result, TARGET)
        == personal_guard.PERSONAL_THREAD_DISPATCH_REFUSAL
    )
    dispatch_guard.assert_awaited_once_with(
        source_thread_id=SENDER,
        caller_user_id=USER,
        target_workspace_id=WS,
        target_thread_id=TARGET,
    )
    enq.assert_not_awaited()
    count_pair.assert_not_awaited()


@pytest.mark.asyncio
async def test_message_agent_tool_surfaces_channel_bound_refusal() -> None:
    """Tool wrapper returns the model-facing line and ``channel_bound`` artifact reason."""
    send_stub = create_autospec(
        svc.send,
        return_value=svc.SendResult(
            TARGET,
            "channel_bound",
            title="Feishu Chat",
            workspace_name="Ws",
            home=False,
        ),
    )
    tool = msg_tool.build_message_agent_tool("analyst")

    with patch.object(svc, "send", send_stub):
        content, artifact = await tool.coroutine(
            target=TARGET,
            text="hello",
            tool_call_id="tc-1",
            config={"configurable": {"user_id": USER, "thread_id": SENDER, "run_id": "r-1"}},
            state={"messages": []},
        )

    assert content == msg_tool.result_line(svc.SendResult(TARGET, "channel_bound"), TARGET)
    assert artifact["status"] == "not_sent"
    assert artifact["reason"] == "channel_bound"
    assert artifact["thread_id"] == TARGET
    assert artifact["title"] == "Feishu Chat"


@pytest.mark.asyncio
async def test_agent_message_verdict_refuses_channel_bound_target_at_delivery() -> None:
    """Delivery-time verdict re-checks channel binding and returns ``NotOwed``."""
    from src.server.services.report_back import agent_message as rb
    from src.server.services.report_back.notify_turn import NotOwed

    job = {
        "conversation_thread_id": TARGET,
        "payload": {
            "sender_thread_id": SENDER,
            "sender_kind": "home",
            "message_id": "m-delivery-1",
            "text": "late update",
        },
    }
    target_row = _thread_row(TARGET)
    is_bound = create_autospec(guard.is_channel_bound, return_value=True)
    shown_one = create_autospec(rb.shown_one, return_value="sender-1234")

    with (
        patch.object(rb, "receiving_thread", create_autospec(rb.receiving_thread, return_value=target_row)),
        patch.object(guard, "is_channel_bound", is_bound),
        patch.object(rb, "shown_one", shown_one),
    ):
        verdict = await rb.agent_message_verdict(job)

    assert isinstance(verdict, NotOwed)
    assert verdict.reason == "its thread is connected to an outside chat app"
    is_bound.assert_awaited_once_with(TARGET)
    shown_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_message_verdict_allows_unbound_target_at_delivery() -> None:
    """Unbound target proceeds to ``OwedNotice`` as usual."""
    from src.server.services.report_back import agent_message as rb

    job = {
        "conversation_thread_id": TARGET,
        "payload": {
            "sender_thread_id": SENDER,
            "sender_kind": "home",
            "message_id": "m-delivery-2",
            "text": "ok update",
        },
    }
    target_row = _thread_row(TARGET)
    is_bound = create_autospec(guard.is_channel_bound, return_value=False)
    shown_one = create_autospec(rb.shown_one, return_value="sender-1234")

    with (
        patch.object(rb, "receiving_thread", create_autospec(rb.receiving_thread, return_value=target_row)),
        patch.object(guard, "is_channel_bound", is_bound),
        patch.object(rb, "shown_one", shown_one),
    ):
        verdict = await rb.agent_message_verdict(job)

    assert isinstance(verdict, rb.OwedNotice)
    assert verdict.user_id == USER
    assert verdict.workspace_id == WS
    is_bound.assert_awaited_once_with(TARGET)
    shown_one.assert_awaited_once_with(SENDER)
