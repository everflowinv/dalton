"""Unit tests for current workspace sharing checks on send-now & subagent-message routes."""

from __future__ import annotations

from unittest.mock import create_autospec

import pytest
from fastapi import HTTPException

from src.dalton import settings as dalton_settings
from src.dalton import sharing as dalton_sharing
from src.server.app.threads import messaging, tasks
from src.server.database import conversation as conversation_db
from src.server.handlers import chat as chat_handlers
from src.server.models.chat import SubagentMessageRequest
from src.server.services.report_back import task_steer as task_steer_mod
from src.server.services.runs import admission as admission_mod
from tests.unit.server.thread_rows import thread_row


def _colleague_thread_meta(
    *, thread_owner: str = "alice", workspace_owner: str = "bob", workspace_id: str = "ws-bob"
) -> dict[str, object]:
    return {
        "user_id": thread_owner,
        "workspace_owner_id": workspace_owner,
        "workspace_id": workspace_id,
        "is_shareable_thread": True,
    }


def _wire_sharing_toggle(
    monkeypatch: pytest.MonkeyPatch,
    *,
    thread_id: str,
    meta: dict[str, object],
    shared: dict[str, bool],
) -> None:
    async def _fake_get_meta(tid: str, conn=None):
        assert tid == thread_id
        return thread_row(**meta)

    async def _fake_require_ws(workspace_id, user_id, *, workspace=None, conn=None):
        eff_id = workspace_id.get("workspace_id") if isinstance(workspace_id, dict) else workspace_id
        assert eff_id == "ws-bob"
        assert user_id == "alice"
        if not shared["value"]:
            raise HTTPException(status_code=404, detail="Workspace not found")
        return {"workspace_id": "ws-bob", "user_id": "bob"}

    monkeypatch.setattr(
        conversation_db,
        "get_thread_auth_meta",
        create_autospec(conversation_db.get_thread_auth_meta, side_effect=_fake_get_meta),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(dalton_settings.is_dalton_multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_sharing_auth_enabled",
        create_autospec(dalton_settings.is_dalton_sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "_sharing_auth_enabled",
        create_autospec(dalton_sharing._sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "_multiuser_auth_enabled",
        create_autospec(dalton_sharing._multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "require_workspace_access",
        create_autospec(dalton_sharing.require_workspace_access, side_effect=_fake_require_ws),
    )


@pytest.mark.asyncio
async def test_send_steer_now_blocks_colleague_after_sharing_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Member queues a steer while shared, then owner turns sharing off -> 404."""
    shared = {"value": True}
    _wire_sharing_toggle(
        monkeypatch, thread_id="t-1", meta=_colleague_thread_meta(), shared=shared
    )

    async def _fake_mark_send_now(thread_id: str, request_key: str, user_id: str) -> bool:
        return True

    mark_mock = create_autospec(admission_mod.send_steer_now, side_effect=_fake_mark_send_now)
    monkeypatch.setattr(admission_mod, "send_steer_now", mark_mock)

    assert await messaging.send_steer_now("t-1", "req-1", "alice") == {"sent_now": True}
    mark_mock.assert_awaited_once_with("t-1", "req-1", "alice")

    mark_mock.reset_mock()
    shared["value"] = False
    with pytest.raises(HTTPException) as exc_info:
        await messaging.send_steer_now("t-1", "req-1", "alice")
    assert exc_info.value.status_code == 404
    mark_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_subagent_message_now_blocks_colleague_after_sharing_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Member queues a subagent message while shared, then owner turns sharing off -> 404."""
    shared = {"value": True}
    _wire_sharing_toggle(
        monkeypatch, thread_id="t-2", meta=_colleague_thread_meta(), shared=shared
    )

    async def _fake_send_task_now(
        thread_id: str, task_id: str, input_id: str, user_id: str
    ) -> bool:
        return True

    send_task_mock = create_autospec(
        task_steer_mod.send_task_message_now, side_effect=_fake_send_task_now
    )
    monkeypatch.setattr(task_steer_mod, "send_task_message_now", send_task_mock)

    assert await tasks.send_subagent_message_now("t-2", "task-1", "inp-1", "alice") == {
        "sent_now": True
    }
    send_task_mock.assert_awaited_once_with("t-2", "task-1", "inp-1", "alice")

    send_task_mock.reset_mock()
    shared["value"] = False
    with pytest.raises(HTTPException) as exc_info:
        await tasks.send_subagent_message_now("t-2", "task-1", "inp-1", "alice")
    assert exc_info.value.status_code == 404
    send_task_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_steer_now_on_foreign_owned_thread_blocks_after_sharing_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Member queues a steer into owner's thread while shared, then owner turns sharing off -> 404."""
    shared = {"value": True}
    _wire_sharing_toggle(
        monkeypatch,
        thread_id="t-bob",
        meta=_colleague_thread_meta(thread_owner="bob", workspace_owner="bob"),
        shared=shared,
    )

    async def _fake_mark_send_now(thread_id: str, request_key: str, user_id: str) -> bool:
        return True

    mark_mock = create_autospec(admission_mod.send_steer_now, side_effect=_fake_mark_send_now)
    monkeypatch.setattr(admission_mod, "send_steer_now", mark_mock)

    assert await messaging.send_steer_now("t-bob", "req-2", "alice") == {"sent_now": True}
    mark_mock.assert_awaited_once_with("t-bob", "req-2", "alice")

    mark_mock.reset_mock()
    shared["value"] = False
    with pytest.raises(HTTPException) as exc_info:
        await messaging.send_steer_now("t-bob", "req-2", "alice")
    assert exc_info.value.status_code == 404
    mark_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_subagent_message_blocks_colleague_after_sharing_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Member steers a subagent while shared (with sender tag), then owner turns sharing off -> 404."""
    from src.server.database.runs import subagent_runs as sr_db
    from src.server.services.shared_workspaces import turn as shared_turn

    shared = {"value": True}
    _wire_sharing_toggle(
        monkeypatch, thread_id="t-3", meta=_colleague_thread_meta(), shared=shared
    )

    async def _fake_steer_subagent(
        thread_id: str,
        task_id: str,
        content: str,
        user_id: str,
        input_id: str | None = None,
        written_by=None,
    ) -> dict:
        return {"status": "queued", "input_id": input_id}

    steer_mock = create_autospec(chat_handlers.steer_subagent, side_effect=_fake_steer_subagent)
    monkeypatch.setattr(chat_handlers, "steer_subagent", steer_mock)
    monkeypatch.setattr(
        shared_turn,
        "member_sender",
        create_autospec(
            shared_turn.member_sender,
            return_value=shared_turn.MemberSender("alice", "Alice (2bd806)"),
        ),
    )
    monkeypatch.setattr(
        sr_db,
        "get_active_task_run",
        create_autospec(sr_db.get_active_task_run, return_value={"user_id": "alice"}),
    )
    from src.dalton import sharing_hooks

    monkeypatch.setattr(
        sharing_hooks,
        "thread_has_other_senders",
        create_autospec(sharing_hooks.thread_has_other_senders, return_value=True),
    )

    req = SubagentMessageRequest(content="focus on Q3", input_id="inp-3")
    assert await tasks.send_subagent_message("t-3", "task-1", req, "alice") == {
        "status": "queued",
        "input_id": "inp-3",
    }
    steer_mock.assert_awaited_once_with(
        thread_id="t-3",
        task_id="task-1",
        content="focus on Q3",
        user_id="alice",
        input_id="inp-3",
        written_by=shared_turn.MemberSender("alice", "Alice (2bd806)"),
    )

    steer_mock.reset_mock()
    shared["value"] = False
    with pytest.raises(HTTPException) as exc_info:
        await tasks.send_subagent_message("t-3", "task-1", req, "alice")
    assert exc_info.value.status_code == 404
    steer_mock.assert_not_awaited()
