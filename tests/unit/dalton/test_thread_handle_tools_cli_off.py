"""Unit tests for sync22 Seam 2 (lane 643):
1. Retained server-side tools (``agent_output``, ``manage_threads``, ``colleague_workspace``)
   accept thread handles alongside UUIDs via the shared Dalton resolver, returning each
   tool's existing not-found error when a handle cannot be resolved or is ambiguous.
2. Tool parameter descriptions document thread-handle support.
3. Dispatch results, unknown-handle errors, report-back hints, fork-output hints, and
   ``delegate_to_analyst`` tool wording switch cleanly on ``computer_cli_tokens``.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from unittest.mock import call, create_autospec, patch

import pytest

from src.dalton import settings as dalton_settings
from src.dalton.thread_handles import chief_of_staff_tools
from src.dalton.tools import colleague_workspace_tools as cw_mod
from src.dalton.tools import thread_settings as thread_settings_mod
from src.server.app.threads import crud, items
from src.server.database.conversation import threads_read
from src.server.database.runs import lifecycle as tl_db
from src.server.services import agent_messages
from src.server.services import thread_handles as th
from src.server.services.cancel_dispatch import cancel_workflow
from src.server.services.forks.model import BorrowedSegment, Borrowing, ForkLineage
from src.server.services.report_back.handoff import executor as handoff_executor
from src.server.services.thread_output import (
    ThreadOutput,
    _forked_from_line,
    extract_text_from_thread,
)
from src.tools.agent_messages.tool import build_message_agent_tool
from src.tools.secretary import chief_of_staff as cos_mod
from src.tools.secretary import tools as sec_tools
from src.tools.secretary._commands import verify_thread_owner
from src.tools.secretary.dispatch import PLACEHOLDER_NOTE

USER_ID = "user-643"
HOME_THREAD_ID = "22222222-2222-2222-2222-222222222222"
THREAD_ID = "33333333-3333-3333-3333-333333333333"
WORKSPACE_ID = "44444444-4444-4444-4444-444444444444"
OTHER_WS_ID = "55555555-5555-5555-5555-555555555555"
HANDLE = "nvda-margins-4821"


def _payload(cmd) -> dict[str, Any]:
    return json.loads(cmd.update["messages"][0].content)


# ---------------------------------------------------------------------------
# 1. agent_output: handle resolution + not-found error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_output_resolves_handle_and_reads_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = th.HandledThread(THREAD_ID, WORKSPACE_ID, HANDLE, "NVDA Margins")
    resolve = create_autospec(th.resolve, return_value=found)
    verify = create_autospec(verify_thread_owner, return_value=None)
    extract = create_autospec(
        extract_text_from_thread,
        return_value=ThreadOutput(
            workspace_id=WORKSPACE_ID, status="completed", text="gross margin 75%"
        ),
    )
    monkeypatch.setattr(th, "resolve", resolve)
    monkeypatch.setattr(cos_mod, "verify_thread_owner", verify)
    with patch(
        "src.server.services.thread_output.extract_text_from_thread", extract
    ):
        cmd = await cos_mod.agent_output.ainvoke(
            {
                "name": "agent_output",
                "args": {"thread_id": "NVDA-Margins-4821"},
                "id": "call-ao-1",
                "type": "tool_call",
            },
            config={"configurable": {"user_id": USER_ID}},
        )

    assert resolve.await_args_list == [
        call(USER_ID, "NVDA-Margins-4821"),
        call(USER_ID, THREAD_ID),
    ]
    verify.assert_awaited_once_with(THREAD_ID, USER_ID, "call-ao-1")
    extract.assert_awaited_once_with(THREAD_ID, 1, timezone="UTC")
    body = _payload(cmd)
    assert body["thread_id"] == THREAD_ID
    assert body["handle"] == HANDLE
    assert body["text"] == "gross margin 75%"


@pytest.mark.asyncio
async def test_agent_output_unknown_or_ambiguous_handle_returns_existing_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = create_autospec(th.resolve, return_value=None)
    verify = create_autospec(
        verify_thread_owner,
        side_effect=AssertionError("verify_thread_owner must not run"),
    )
    monkeypatch.setattr(th, "resolve", resolve)
    monkeypatch.setattr(cos_mod, "verify_thread_owner", verify)

    cmd = await cos_mod.agent_output.ainvoke(
        {
            "name": "agent_output",
            "args": {"thread_id": "ghost-thread-9999"},
            "id": "call-ao-2",
            "type": "tool_call",
        },
        config={"configurable": {"user_id": USER_ID}},
    )

    resolve.assert_awaited_once_with(USER_ID, "ghost-thread-9999")
    assert _payload(cmd) == {
        "success": False,
        "error": "thread not found or not owned by user",
    }


# ---------------------------------------------------------------------------
# 2. manage_threads: handle resolution across stop / delete / rename / pin
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manage_threads_stop_resolves_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = th.HandledThread(THREAD_ID, WORKSPACE_ID, HANDLE, "NVDA Margins")
    resolve = create_autospec(th.resolve, return_value=found)
    verify = create_autospec(verify_thread_owner, return_value=None)
    cancel = create_autospec(
        cancel_workflow,
        return_value={
            "cancelled": True,
            "thread_id": THREAD_ID,
            "message": "stopping",
        },
    )
    monkeypatch.setattr(th, "resolve", resolve)
    monkeypatch.setattr(sec_tools, "verify_thread_owner", verify)
    with patch("src.server.services.cancel_dispatch.cancel_workflow", cancel):
        cmd = await cos_mod.chief_of_staff_threads.ainvoke(
            {
                "name": "manage_threads",
                "args": {"action": "stop", "thread_id": HANDLE},
                "id": "call-mt-stop",
                "type": "tool_call",
            },
            config={"configurable": {"user_id": USER_ID, "thread_id": HOME_THREAD_ID}},
        )

    resolve.assert_awaited_once_with(USER_ID, HANDLE)
    cancel.assert_awaited_once_with(THREAD_ID, run_id=None, by="agent")
    assert _payload(cmd)["success"] is True
    assert _payload(cmd)["cancelled"] is True


@pytest.mark.asyncio
async def test_manage_threads_rename_resolves_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = th.HandledThread(THREAD_ID, WORKSPACE_ID, HANDLE, "NVDA Margins")
    resolve = create_autospec(th.resolve, return_value=found)
    verify = create_autospec(verify_thread_owner, return_value=None)
    now = datetime.now(timezone.utc)
    updated_item = items.thread_list_item(
        {
            "conversation_thread_id": THREAD_ID,
            "workspace_id": WORKSPACE_ID,
            "thread_index": 0,
            "current_status": "completed",
            "title": "New Title",
            "subagents_allowed": True,
            "created_at": now,
            "updated_at": now,
        }
    )
    endpoint = create_autospec(crud.update_thread_endpoint, return_value=updated_item)
    monkeypatch.setattr(th, "resolve", resolve)
    monkeypatch.setattr(thread_settings_mod, "verify_thread_owner", verify)
    with (
        patch.object(crud, "update_thread_endpoint", endpoint),
        patch.object(
            tl_db,
            "get_active_run",
            create_autospec(tl_db.get_active_run, return_value=None),
        ),
    ):
        cmd = await cos_mod.chief_of_staff_threads.ainvoke(
            {
                "name": "manage_threads",
                "args": {"action": "rename", "thread_id": HANDLE, "title": "New Title"},
                "id": "call-mt-rename",
                "type": "tool_call",
            },
            config={
                "configurable": {"user_id": USER_ID, "thread_id": HOME_THREAD_ID},
                "metadata": {"origin": "user"},
            },
        )

    resolve.assert_awaited_once_with(USER_ID, HANDLE)
    assert endpoint.await_args.args[0] == THREAD_ID
    assert _payload(cmd)["success"] is True
    assert _payload(cmd)["thread_id"] == THREAD_ID


@pytest.mark.asyncio
async def test_manage_threads_delete_resolves_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = th.HandledThread(THREAD_ID, WORKSPACE_ID, HANDLE, "NVDA Margins")
    resolve = create_autospec(th.resolve, return_value=found)
    delete_impl = create_autospec(
        sec_tools.threads_delete,
        return_value=sec_tools.success_command(
            {"success": True, "thread_id": THREAD_ID}, "call-mt-del"
        ),
    )
    monkeypatch.setattr(th, "resolve", resolve)
    monkeypatch.setattr(cos_mod, "threads_delete", delete_impl)

    cmd = await cos_mod.chief_of_staff_threads.ainvoke(
        {
            "name": "manage_threads",
            "args": {"action": "delete", "thread_id": HANDLE},
            "id": "call-mt-del",
            "type": "tool_call",
        },
        config={"configurable": {"user_id": USER_ID, "thread_id": HOME_THREAD_ID}},
    )

    resolve.assert_awaited_once_with(USER_ID, HANDLE)
    delete_impl.assert_awaited_once_with(USER_ID, THREAD_ID, "call-mt-del")
    assert _payload(cmd)["success"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["stop", "delete", "rename", "pin", "archive"])
async def test_manage_threads_unknown_handle_returns_existing_error(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    resolve = create_autospec(th.resolve, return_value=None)
    monkeypatch.setattr(th, "resolve", resolve)

    args: dict[str, Any] = {"action": action, "thread_id": "ghost-thread-9999"}
    if action == "rename":
        args["title"] = "Updated"
    cmd = await cos_mod.chief_of_staff_threads.ainvoke(
        {
            "name": "manage_threads",
            "args": args,
            "id": "call-mt-missing",
            "type": "tool_call",
        },
        config={
            "configurable": {"user_id": USER_ID, "thread_id": HOME_THREAD_ID},
            "metadata": {"origin": "user"},
        },
    )

    resolve.assert_awaited_once_with(USER_ID, "ghost-thread-9999")
    assert _payload(cmd) == {
        "success": False,
        "error": "thread not found or not owned by user",
    }


# ---------------------------------------------------------------------------
# 3. colleague_workspace: handle resolution (bare & /chat/t/<handle> link)
# ---------------------------------------------------------------------------


def _wire_colleague_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cw_mod, "has_capability", create_autospec(cw_mod.has_capability, return_value=True)
    )
    ws_rows = {
        WORKSPACE_ID: {
            "workspace_id": WORKSPACE_ID,
            "user_id": USER_ID,
            "name": "CurrentWS",
            "status": "running",
            "config": {},
        },
        OTHER_WS_ID: {
            "workspace_id": OTHER_WS_ID,
            "user_id": "colleague-1",
            "name": "ColleagueWS",
            "status": "running",
            "config": {},
        },
    }

    async def _fake_get_ws(ws_id: str, **kwargs: Any) -> dict[str, Any] | None:
        return ws_rows.get(ws_id)

    monkeypatch.setattr(
        cw_mod,
        "get_workspace",
        create_autospec(cw_mod.get_workspace, side_effect=_fake_get_ws),
    )
    monkeypatch.setattr(
        cw_mod,
        "verify_thread_owner",
        create_autospec(cw_mod.verify_thread_owner, return_value=None),
    )
    monkeypatch.setattr(
        cw_mod,
        "mark_run_outbound_blocked",
        create_autospec(cw_mod.mark_run_outbound_blocked, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_sharing_auth_enabled",
        create_autospec(dalton_settings.is_dalton_sharing_auth_enabled, return_value=False),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_ref",
    [
        HANDLE,
        f"https://app.example.com/chat/t/{HANDLE}?tab=1",
        f"[NVDA Margins](/chat/t/{HANDLE})",
    ],
    ids=["bare-handle", "handle-link", "markdown-handle-link"],
)
async def test_colleague_workspace_read_thread_resolves_handle(
    monkeypatch: pytest.MonkeyPatch, raw_ref: str
) -> None:
    _wire_colleague_workspace(monkeypatch)
    found = th.HandledThread(THREAD_ID, OTHER_WS_ID, HANDLE, "Peer Note")
    resolve = create_autospec(th.resolve, return_value=found)
    auth_meta = create_autospec(
        threads_read.get_thread_auth_meta,
        return_value={"workspace_id": OTHER_WS_ID, "user_id": "colleague-1"},
    )
    extract = create_autospec(
        extract_text_from_thread,
        return_value=ThreadOutput(
            workspace_id=OTHER_WS_ID, status="completed", text="peer finding"
        ),
    )
    monkeypatch.setattr(th, "resolve", resolve)
    monkeypatch.setattr(cw_mod, "get_thread_auth_meta", auth_meta)
    monkeypatch.setattr(cw_mod, "extract_text_from_thread", extract)

    tool = cw_mod.create_colleague_workspace_tools()[0]
    cmd = await tool.ainvoke(
        {
            "name": "colleague_workspace",
            "args": {"action": "read_thread", "thread_id": raw_ref},
            "id": "call-cw-1",
            "type": "tool_call",
        },
        config={
            "configurable": {
                "user_id": USER_ID,
                "workspace_id": WORKSPACE_ID,
                "workspace_owner_id": USER_ID,
            }
        },
    )

    resolve.assert_awaited_once_with(USER_ID, HANDLE)
    auth_meta.assert_awaited_once_with(THREAD_ID)
    extract.assert_awaited_once_with(THREAD_ID, 1, timezone="UTC")
    body = _payload(cmd)
    assert body["success"] is True
    assert body["thread_id"] == THREAD_ID
    assert "peer finding" in body["text"]


@pytest.mark.asyncio
async def test_colleague_workspace_read_thread_unknown_handle_returns_existing_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire_colleague_workspace(monkeypatch)
    resolve = create_autospec(th.resolve, return_value=None)
    auth_meta = create_autospec(
        threads_read.get_thread_auth_meta,
        side_effect=AssertionError("get_thread_auth_meta must not run"),
    )
    monkeypatch.setattr(th, "resolve", resolve)
    monkeypatch.setattr(cw_mod, "get_thread_auth_meta", auth_meta)

    tool = cw_mod.create_colleague_workspace_tools()[0]
    cmd = await tool.ainvoke(
        {
            "name": "colleague_workspace",
            "args": {"action": "read_thread", "thread_id": "ghost-thread-9999"},
            "id": "call-cw-2",
            "type": "tool_call",
        },
        config={
            "configurable": {
                "user_id": USER_ID,
                "workspace_id": WORKSPACE_ID,
                "workspace_owner_id": USER_ID,
            }
        },
    )

    resolve.assert_awaited_once_with(USER_ID, "ghost-thread-9999")
    assert _payload(cmd) == {"success": False, "error": "thread not found"}


def test_extract_workspace_id_ignores_handle_link_in_query_param() -> None:
    wid, err = cw_mod.extract_workspace_id(
        f"/chat/{WORKSPACE_ID}?next=/chat/t/budget-2026"
    )
    assert err is None
    assert wid == WORKSPACE_ID


def test_extract_thread_id_prefers_upstream_thread_ref_before_workspace_query_param() -> None:
    tid, err = cw_mod.extract_thread_id(
        f"/chat/t/budget-2026?next=/chat/{WORKSPACE_ID}"
    )
    assert err is None
    assert tid == "budget-2026"


# ---------------------------------------------------------------------------
# 4. Schema descriptions mention thread handles
# ---------------------------------------------------------------------------


def test_tool_descriptions_document_handle_support() -> None:
    cw_tool = cw_mod.create_colleague_workspace_tools()[0]
    assert "by handle or thread id" in cos_mod.agent_output.description
    assert "by handle or thread id" in cos_mod.chief_of_staff_threads.description
    assert "短名（handle）" in cw_tool.description


# ---------------------------------------------------------------------------
# 5. CLI switch wording (off -> server tools or neutral copy, on -> upstream la)
# ---------------------------------------------------------------------------


def _set_cli_switch(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    monkeypatch.setenv("DALTON_COMPUTER_CLI_TOKENS_ENABLED", "true" if enabled else "false")


@pytest.mark.parametrize(
    ("cli_enabled", "expected", "absent"),
    [
        (False, 'manage_threads(action="list")', "la threads show"),
        (True, PLACEHOLDER_NOTE, 'manage_threads(action="list")'),
    ],
    ids=["cli-off", "cli-on"],
)
def test_dispatch_placeholder_note_follows_cli_switch(
    monkeypatch: pytest.MonkeyPatch,
    cli_enabled: bool,
    expected: str,
    absent: str,
) -> None:
    from src.dalton.thread_handles import placeholder_note

    _set_cli_switch(monkeypatch, cli_enabled)
    note = placeholder_note(PLACEHOLDER_NOTE)
    assert expected in note
    assert absent not in note


@pytest.mark.parametrize(
    ("cli_enabled", "expected"),
    [
        (
            False,
            'No thread has the handle "ghost-9999"; use a handle or thread id from the thread list.',
        ),
        (
            True,
            'No thread has the handle "ghost-9999"; `la threads list` shows each thread\'s handle.',
        ),
    ],
    ids=["cli-off", "cli-on"],
)
def test_unknown_handle_message_follows_cli_switch(
    monkeypatch: pytest.MonkeyPatch, cli_enabled: bool, expected: str
) -> None:
    _set_cli_switch(monkeypatch, cli_enabled)
    msg = th.unknown("ghost-9999")
    assert msg == expected
    if not cli_enabled:
        assert "manage_threads" not in msg
        assert "agent_output" not in msg
        assert "la threads" not in msg


@pytest.mark.asyncio
async def test_analyst_message_agent_unknown_handle_omits_cos_tool_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_cli_switch(monkeypatch, False)
    resolve = create_autospec(th.resolve, return_value=None)
    send = create_autospec(
        agent_messages.send,
        side_effect=AssertionError("agent_messages.send must not run"),
    )
    monkeypatch.setattr(th, "resolve", resolve)
    monkeypatch.setattr(agent_messages, "send", send)

    tool = build_message_agent_tool("analyst")
    msg = await tool.ainvoke(
        {
            "name": tool.name,
            "args": {"to": "ghost-thread-9999", "message": "ping"},
            "id": "call-ma-analyst",
            "type": "tool_call",
        },
        config={"configurable": {"user_id": USER_ID, "thread_id": HOME_THREAD_ID}},
    )

    resolve.assert_awaited_once_with(USER_ID, "ghost-thread-9999")
    assert msg.content == (
        'Not sent: no thread has the handle "ghost-thread-9999"; '
        "use a handle or thread id from the thread list."
    )
    assert "manage_threads" not in msg.content
    assert "agent_output" not in msg.content
    assert "la threads" not in msg.content


@pytest.mark.parametrize(
    ("cli_enabled", "expected", "absent"),
    [
        (False, "which target, `agent_output`, and `manage_threads` take", "`la`"),
        (True, "which target and `la` take", "`agent_output`, and `manage_threads`"),
    ],
    ids=["cli-off", "cli-on"],
)
def test_delegate_to_analyst_returns_wording_follows_cli_switch(
    monkeypatch: pytest.MonkeyPatch,
    cli_enabled: bool,
    expected: str,
    absent: str,
) -> None:
    _set_cli_switch(monkeypatch, cli_enabled)
    tools = {t.name: t for t in chief_of_staff_tools(cos_mod.CHIEF_OF_STAFF_TOOLS)}
    desc = tools["delegate_to_analyst"].description
    assert expected in desc
    assert absent not in desc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cli_enabled", "expected", "absent"),
    [
        (False, 'read it with `agent_output(thread_id="nvda-margins-4821")`.', "la threads output"),
        (True, "read it with `la threads output nvda-margins-4821`.", "agent_output"),
    ],
    ids=["cli-off", "cli-on"],
)
async def test_handoff_report_back_messaged_before_follows_cli_switch(
    monkeypatch: pytest.MonkeyPatch,
    cli_enabled: bool,
    expected: str,
    absent: str,
) -> None:
    _set_cli_switch(monkeypatch, cli_enabled)
    monkeypatch.setattr(
        handoff_executor,
        "shown_one",
        create_autospec(handoff_executor.shown_one, return_value=HANDLE),
    )
    monkeypatch.setattr(
        handoff_executor,
        "_workspace_name",
        create_autospec(handoff_executor._workspace_name, return_value="Semis"),
    )
    monkeypatch.setattr(
        handoff_executor,
        "_workspace_owner_name",
        create_autospec(handoff_executor._workspace_owner_name, return_value=None),
    )
    monkeypatch.setattr(
        handoff_executor,
        "_reported_runs",
        create_autospec(handoff_executor._reported_runs, return_value=["run-1"]),
    )
    monkeypatch.setattr(
        handoff_executor,
        "_taken_hand_offs",
        create_autospec(handoff_executor._taken_hand_offs, return_value=[]),
    )
    owed = handoff_executor.OwedAnalystReport(
        origin={"ptc_workspace_id": WORKSPACE_ID, "user_id": USER_ID},
        dispatcher_thread_id=HOME_THREAD_ID,
        analyst_thread_id=THREAD_ID,
        final_status="completed",
        run_id="run-1",
        messaged_before=True,
    )
    message, _ = await handoff_executor.report_message(owed)
    assert expected in message
    assert absent not in message


@pytest.mark.parametrize(
    ("cli_enabled", "expected", "absent"),
    [
        (
            False,
            f"turns after them; any turns of {HANDLE} after its first 3 are not part of this one.]",
            ("la threads output", "agent_output", "manage_threads"),
        ),
        (
            True,
            f"`la threads output {HANDLE} --turns N` prints that chat's newest N turns; "
            "any after its first 3 are not part of this one.]",
            ("agent_output", "manage_threads"),
        ),
    ],
    ids=["cli-off", "cli-on"],
)
def test_forked_from_output_line_follows_cli_switch(
    monkeypatch: pytest.MonkeyPatch,
    cli_enabled: bool,
    expected: str,
    absent: tuple[str, ...],
) -> None:
    _set_cli_switch(monkeypatch, cli_enabled)
    lineage = ForkLineage(
        kind="branch",
        thread_id=THREAD_ID,
        cut="through_turn",
        turn_index=3,
        checkpoint_id="cp-1",
        copy_scratchpad=False,
        tasks=0,
        title="NVDA Margins",
        at=datetime.now(timezone.utc),
        by=USER_ID,
        borrow=Borrowing(
            turn_base=3,
            checkpoint_id="cp-1",
            ancestors=(
                BorrowedSegment(
                    thread_id=THREAD_ID,
                    first_turn=1,
                    through_turn=3,
                    response_id="resp-3",
                    run_horizon=3,
                    runs_through=3,
                ),
            ),
        ),
    )
    line = _forked_from_line(lineage, {THREAD_ID: HANDLE})
    assert expected in line
    for forbidden in absent:
        assert forbidden not in line


@pytest.mark.parametrize(("enabled", "has_la_groups"), [("false", False), ("true", True)])
def test_group_chats_access_line_follows_cli_switch(monkeypatch, enabled, has_la_groups):
    from src.dalton.thread_handles import group_chats_access_line

    upstream = "You can post in every chat listed, and read one with `la groups` once called."
    monkeypatch.setenv("DALTON_COMPUTER_CLI_TOKENS_ENABLED", enabled)

    line = group_chats_access_line(upstream)

    assert ("la groups" in line) is has_la_groups
    assert line.startswith("You can post in every chat listed")
