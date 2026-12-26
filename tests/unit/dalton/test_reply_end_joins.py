"""How a reply ended, carried through Dalton's own reading of replies: shares
that hide files, chained Claude Code replies, and a colleague's task frames."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import create_autospec, patch

from fastapi import HTTPException, Request, Response
from langchain_core.messages import AIMessage, HumanMessage
import pytest

from src.dalton import settings as dalton_settings
from src.dalton import share_media
from src.dalton import sharing as dalton_sharing
from src.dalton.channels import deliverable_text
from src.dalton.channels.deliverable_text import (
    CONTINUED_FROM_KWARG,
    automation_result_text,
    extract_deliverable_text_from_messages,
)
from src.dalton.llm import near_empty_reply
from src.dalton.middleware.refusal_fallback import settled_metadata
from src.dalton.share_redaction import StrictNoFilesShareRedactor
from src.dalton.sharing_hooks import authorize_replay_rows
from src.llms.claude_code import MESSAGE_ID_KEY
from src.llms.reply_end import early_end, leading_note
from src.server.app.threads import tasks as tasks_module
from src.server.services.automation_excerpt import read_run_answer
from src.server.services.history.reader import CheckpointHistoryReader
from src.server.services.history.replay import deferred
from src.server.services.history.replay.lines import line_of

THREAD = "11111111-1111-1111-1111-111111111111"


@pytest.mark.parametrize("finish", ["stop", "length", "refusal"])
@pytest.mark.parametrize("phase", [None, "final_answer"])
def test_a_share_without_files_keeps_an_answer_that_stopped_short(finish: str, phase: str | None) -> None:
    data = {
        "thread_id": THREAD,
        "turn_index": 0,
        "agent": "main",
        "role": "assistant",
        "id": "m-1",
        "content": "结论的前半段",
        "content_type": "text",
        "finish_reason": finish,
    }
    if phase:
        data["phase"] = phase
    items = [
        {"event": "user_message", "data": {"thread_id": THREAD, "turn_index": 0, "content": "总结"}},
        {"event": "message_chunk", "data": data},
    ]
    redactor = StrictNoFilesShareRedactor(thread_id=THREAD, responses_by_turn={0: {"status": "completed"}})
    out = list(redactor.iter_redacted_events([line_of(item) for item in items]))
    shown = [e["data"] for e in out if e["event"] == "message_chunk"]
    assert [(d["content"], d["finish_reason"]) for d in shown] == [("结论的前半段", finish)]


def test_a_share_without_files_says_a_wordless_reply_was_declined() -> None:
    items = [
        {"event": "user_message", "data": {"thread_id": THREAD, "turn_index": 0, "content": "总结"}},
        {
            "event": "message_chunk",
            "data": {
                "thread_id": THREAD, "turn_index": 0, "agent": "main", "role": "assistant", "id": "m-1",
                "content": "", "content_type": "text", "finish_reason": "refusal",
            },
        },
    ]
    redactor = StrictNoFilesShareRedactor(thread_id=THREAD, responses_by_turn={0: {"status": "completed"}})
    out = list(redactor.iter_redacted_events([line_of(item) for item in items]))
    assert [(e["data"]["content"], e["data"]["finish_reason"]) for e in out[1:]] == [("", "refusal")]


def _claude_code_piece(piece_id: str, text: str, reason: str) -> AIMessage:
    return AIMessage(
        id=piece_id,
        content=text,
        response_metadata={MESSAGE_ID_KEY: f"msg_{piece_id}", "normalized_finish_reason": reason},
    )


def test_claude_code_pieces_stored_without_a_link_are_still_one_reply() -> None:
    messages = [_claude_code_piece("a", "前半，", "length"), _claude_code_piece("b", "后半。", "stop")]
    assert extract_deliverable_text_from_messages(messages).text == "前半，后半。"
    apart = [_claude_code_piece("a", "前一条。", "stop"), _claude_code_piece("b", "后一条。", "stop")]
    assert extract_deliverable_text_from_messages(apart).text == "后一条。"
    steered = [messages[0], HumanMessage(content="改成只给结论"), messages[1]]
    assert extract_deliverable_text_from_messages(steered).text == "后半。"


def test_a_run_whose_only_call_was_cut_off_says_how_it_ended() -> None:
    call = {"name": "send_message", "args": {"target": "x"}, "id": "c1"}
    declined = AIMessage(content="", response_metadata={"normalized_finish_reason": "refusal"})
    cut = AIMessage(content="", tool_calls=[call], response_metadata={"normalized_finish_reason": "length"})
    assert leading_note(automation_result_text([cut, declined], sent=None))
    ran = AIMessage(content="", tool_calls=[call])
    assert automation_result_text([ran, declined], sent=None) == ""


def test_a_claude_code_reply_written_in_pieces_is_delivered_whole() -> None:
    emit = create_autospec(near_empty_reply.emit_continuation_link)
    messages: list = [HumanMessage(id="h", content="写一份长报告")]
    with patch.object(near_empty_reply, "emit_continuation_link", new=emit):
        for piece in (
            _claude_code_piece("a", "第一段，", "length"),
            _claude_code_piece("b", "第二段，", "length"),
            _claude_code_piece("c", "第三段。", "stop"),
        ):
            near_empty_reply.link_claude_code_reply(messages, piece)
            messages.append(piece)

    assert [m.additional_kwargs.get(CONTINUED_FROM_KWARG) for m in messages[1:]] == [None, "a", "b"]
    # Only a piece that was cut announces the next one.
    assert [call.args[0].id for call in emit.call_args_list] == ["a", "b"]
    assert extract_deliverable_text_from_messages(messages).text == "第一段，第二段，第三段。"


def test_a_reply_continued_by_a_retry_does_not_also_read_as_cut() -> None:
    cut = AIMessage(id="m", content="写到一半", response_metadata={"normalized_finish_reason": "length"})
    kept = near_empty_reply.sanitize_output_cap_reply(cut)
    assert kept is not None and kept.content == "写到一半"
    assert early_end(cut.response_metadata) == "length"
    assert early_end(kept.response_metadata) is None


def test_a_notice_of_ours_is_not_marked_as_declined_again() -> None:
    blocked = AIMessage(content="", response_metadata={"prompt_feedback": {"block_reason": "SAFETY"}})
    declined = AIMessage(content="", response_metadata={"normalized_finish_reason": "refusal"})
    for message in (blocked, declined):
        assert early_end(message.response_metadata) == "refusal"
        assert early_end(settled_metadata(message)) is None


@pytest.mark.asyncio
async def test_what_a_run_sent_is_its_result_when_the_last_reply_was_declined(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    messages = [
        AIMessage(id="s", content="", tool_calls=[{"name": "send_message", "args": {"target": "x"}, "id": "c1"}]),
        AIMessage(id="r", content="", response_metadata={"normalized_finish_reason": "refusal"}),
    ]
    monkeypatch.setattr(
        deliverable_text,
        "prepare_automation_turn_messages",
        create_autospec(
            deliverable_text.prepare_automation_turn_messages, return_value=(messages, {}, False)
        ),
    )
    reader = create_autospec(CheckpointHistoryReader, instance=True)
    reader.aget_run_turn.return_value = SimpleNamespace(run_id="run-1", messages=messages)
    monkeypatch.setattr(
        CheckpointHistoryReader, "get_instance", create_autospec(CheckpointHistoryReader.get_instance, return_value=reader)
    )
    # Left empty, the settle goes on to look up what was delivered.
    assert (await read_run_answer("thread-1", "run-1")).text is None


def test_the_pages_of_one_read_share_one_media_session(monkeypatch: pytest.MonkeyPatch) -> None:
    mint = create_autospec(share_media.mint_oss_media_session_cookie, return_value=("sid", "origin"))
    prepare = create_autospec(share_media.prepare_owner_replay_media, return_value=([], []))
    monkeypatch.setattr(share_media, "mint_oss_media_session_cookie", mint)
    monkeypatch.setattr(share_media, "prepare_owner_replay_media", prepare)
    rewrite = share_media.owner_media_rewriter(
        create_autospec(Request, instance=True), Response(), _rows(), thread_id=THREAD, viewer_id="owner-1"
    )

    async def two_pages() -> None:
        await rewrite(None, [])
        await rewrite(None, [])

    asyncio.run(two_pages())
    mint.assert_called_once()
    assert [call.kwargs["oss_session"] for call in prepare.await_args_list] == [("sid", "origin")] * 2


def _rows(owner: str = "owner-1") -> SimpleNamespace:
    return SimpleNamespace(owner_id=owner, workspace_owner_id=owner, thread={"workspace_id": "ws-1"})


@pytest.mark.asyncio
@pytest.mark.parametrize(("reader", "is_colleague"), [("owner-1", False), ("colleague-1", True)])
async def test_a_colleagues_replay_read_is_told_from_the_owners(
    monkeypatch: pytest.MonkeyPatch, reader: str, is_colleague: bool
) -> None:
    allow = create_autospec(dalton_sharing.require_thread_access, return_value="owner-1")
    monkeypatch.setattr(dalton_sharing, "require_thread_access", allow)
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(dalton_settings.is_dalton_multiuser_auth_enabled, return_value=True),
    )
    assert (
        await authorize_replay_rows(_rows(), THREAD, reader, thread_access_fn=create_autospec(tasks_module.thread_access)) is is_colleague
    )
    allow.assert_awaited_once_with(
        THREAD, reader, owner_id="owner-1", workspace_owner_id="owner-1", workspace_id="ws-1"
    )


@pytest.mark.asyncio
async def test_a_colleague_opens_a_task_the_replay_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    read = create_autospec(deferred.read_task_frames, return_value=[])
    allow = create_autospec(dalton_sharing.require_thread_access, return_value="owner-1")
    monkeypatch.setattr(deferred, "read_task_frames", read)
    monkeypatch.setattr(dalton_sharing, "require_thread_access", allow)
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(dalton_settings.is_dalton_multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        tasks_module,
        "get_replay_thread_data",
        create_autospec(tasks_module.get_replay_thread_data, return_value=_rows()),
    )

    body = await tasks_module.get_subagent_task_frames(THREAD, "abc123", "colleague-1", [2])
    assert body == {"task_id": "abc123", "turns": [{"turn_index": 2, "items": []}]}
    # A colleague's read writes nothing back, and its media links are rewritten.
    assert read.await_args.kwargs["persist"] is False
    assert callable(read.await_args.kwargs["rewrite"])

    allow.side_effect = HTTPException(status_code=403, detail="no")
    with pytest.raises(HTTPException) as refused:
        await tasks_module.get_subagent_task_frames(THREAD, "abc123", "stranger", [2])
    assert refused.value.status_code == 403
