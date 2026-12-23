"""Unit tests for sync23d Dalton seams:

1. LatestStep cut compatibility in purge_fence and side-chat inheritance.
2. transcript_output Quote fallback when computer_cli_tokens is disabled.
3. atomic_update_thread_sharing applies upstream _sql.shareable_thread guard.
4. read_thread_first_personal_segment returns 1 for tainted side chats.
5. require_thread_access blocks non-creators (including workspace owner) with 404 on side chats / private_context forks.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import psycopg
import pytest
from fastapi import HTTPException

from src.dalton import share_redaction, sharing
from src.dalton.services import personal_integration_trace, purge_fence
from src.server.database import conversation as conv_db
from src.server.database import pool as db_pool
from src.server.database import thread_transcripts as transcript_db
from src.server.database.conversation import _sql
from src.server.models.transcript import Quote, Reference
from src.server.services import transcript_output
from src.server.services.forks.model import ForkLineage, LatestStep, SIDE_CHAT
from src.server.services.shared_workspaces.access import Access


def _make_fake_conn(
    *,
    fetchone_seq: list[Any] | None = None,
    fetchall_seq: list[Any] | None = None,
) -> tuple[Any, list[tuple[str, Any]]]:
    executed: list[tuple[str, Any]] = []
    one_iter = iter(fetchone_seq or [])
    all_iter = iter(fetchall_seq or [])

    cur = create_autospec(psycopg.AsyncCursor, instance=True)

    async def _execute(sql: str, params: Any = None) -> None:
        executed.append((sql, params))

    async def _fetchone() -> Any:
        return next(one_iter, None)

    async def _fetchall() -> Any:
        return next(all_iter, [])

    cur.execute.side_effect = _execute
    cur.fetchone.side_effect = _fetchone
    cur.fetchall.side_effect = _fetchall

    conn = create_autospec(psycopg.AsyncConnection, instance=True)

    @asynccontextmanager
    async def _cursor_cm(*args: Any, **kwargs: Any):
        yield cur

    conn.cursor.side_effect = _cursor_cm
    return conn, executed


def _side_chat_lineage(
    *,
    parent_id: str,
    turn_index: int = 3,
    checkpoint_id: str | None = "cp-3",
    by: str = "u-creator",
) -> ForkLineage:
    return ForkLineage(
        kind=SIDE_CHAT.name,
        private_context=False,
        thread_id=parent_id,
        cut="latest_step",
        turn_index=turn_index,
        checkpoint_id=checkpoint_id,
        copy_scratchpad=False,
        tasks=0,
        title="Side chat",
        at=datetime(2026, 12, 16, tzinfo=timezone.utc),
        by=by,
    )


def test_fork_max_inclusive_turn_supports_latest_step() -> None:
    parent_id = str(uuid4())
    with_cp = _side_chat_lineage(parent_id=parent_id, turn_index=4, checkpoint_id="cp-4")
    without_cp = _side_chat_lineage(parent_id=parent_id, turn_index=0, checkpoint_id=None)

    assert purge_fence.fork_max_inclusive_turn(LatestStep(), [], lineage=with_cp) == 4
    assert purge_fence.fork_max_inclusive_turn(LatestStep(), [], lineage=without_cp) is None
    assert purge_fence.fork_max_inclusive_turn(LatestStep(), [], lineage=None) is None


@pytest.mark.asyncio
async def test_copy_personal_integration_state_for_side_chat_inherits_flag_and_purges() -> None:
    src_id = str(uuid4())
    dst_id = str(uuid4())
    touch_rid = str(uuid4())
    lineage = _side_chat_lineage(parent_id=src_id, turn_index=3, checkpoint_id="cp-3")
    conn, executed = _make_fake_conn(
        fetchone_seq=[
            {
                "has_personal_integration_data": True,
                "personal_purged_turn_ranges": [[1, 5]],
            }
        ],
        fetchall_seq=[
            [
                {
                    "response_id": touch_rid,
                    "provider": "google",
                    "service": "calendar",
                    "auth_epoch": 1,
                    "turn_index": 2,
                    "user_id": "u-creator",
                    "provider_account_id": "acct-1",
                    "touched_at": datetime(2026, 12, 16, tzinfo=timezone.utc),
                    "purged_at": None,
                }
            ]
        ],
    )

    await purge_fence.copy_personal_integration_state_for_fork_tx(
        conn,
        source_thread_id=src_id,
        target_thread_id=dst_id,
        cut=LatestStep(),
        kept_turn_indexes=[],
        run_map={},
        lineage=lineage,
    )

    update_calls = [(sql, params) for sql, params in executed if "UPDATE conversation_threads" in sql]
    insert_calls = [(sql, params) for sql, params in executed if "INSERT INTO dalton_thread_integration_touches" in sql]
    assert len(update_calls) == 1
    assert "has_personal_integration_data = TRUE" in update_calls[0][0]
    # Side chats number their own turns from 0, so parent purged ranges do not apply
    # and inherited touches clamp to turn_index == 0 so disconnect purge clears the whole side chat.
    assert update_calls[0][1][0].obj == []
    assert len(insert_calls) == 1
    assert insert_calls[0][1][0] == dst_id
    assert insert_calls[0][1][5] == 0


@pytest.mark.asyncio
async def test_side_chat_inherited_personal_data_purges_root_checkpoint_completely() -> None:
    """Open side chat on tainted parent -> disconnect purge -> side chat root & turn 0 checkpoints cleared."""
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
    from langgraph.checkpoint.serde.types import _DeltaSnapshot

    from src.dalton.services import integration_data_purge as purge_mod

    parent_id = str(uuid4())
    side_id = str(uuid4())
    touch_rid = str(uuid4())
    lineage = _side_chat_lineage(parent_id=parent_id, turn_index=3, checkpoint_id="cp-parent-3")
    conn, executed = _make_fake_conn(
        fetchone_seq=[
            {
                "has_personal_integration_data": True,
                "personal_purged_turn_ranges": [],
            }
        ],
        fetchall_seq=[
            [
                {
                    "response_id": touch_rid,
                    "provider": "google",
                    "service": "calendar",
                    "auth_epoch": 1,
                    "turn_index": 2,
                    "user_id": "u-creator",
                    "provider_account_id": "acct-1",
                    "touched_at": datetime(2026, 12, 16, tzinfo=timezone.utc),
                    "purged_at": None,
                }
            ]
        ],
    )

    await purge_fence.copy_personal_integration_state_for_fork_tx(
        conn,
        source_thread_id=parent_id,
        target_thread_id=side_id,
        cut=LatestStep(),
        kept_turn_indexes=[],
        run_map={},
        lineage=lineage,
    )
    insert_calls = [
        params for sql, params in executed if "INSERT INTO dalton_thread_integration_touches" in sql
    ]
    assert len(insert_calls) == 1
    inherited_min_turn = insert_calls[0][5]
    assert inherited_min_turn == 0

    # Now simulate disconnect purge against the side chat's checkpoints:
    # - cp-root (source="fork", turn_base=0): holds parent's private calendar content
    # - cp-turn-0 (run_id=side_run_0, turn_index=0): holds side-chat follow-up
    serde = JsonPlusSerializer()
    root_snap = _DeltaSnapshot(
        [
            HumanMessage(id="m-parent-q", content="What is on my calendar?"),
            AIMessage(id="m-parent-a", content="Private M&A Board Call at 3pm"),
        ]
    )
    turn0_snap = _DeltaSnapshot(
        [
            HumanMessage(id="m-side-q", content="Summarize the M&A Board Call"),
            AIMessage(id="m-side-a", content="Confidential $500M deal terms"),
        ]
    )
    blob_store = {
        ("", "messages", "v-root"): serde.dumps_typed(root_snap),
        ("", "messages", "v-turn0"): serde.dumps_typed(turn0_snap),
    }
    side_run_0 = str(uuid4())

    cp_cur = create_autospec(psycopg.AsyncCursor, instance=True)
    last_rows: list[Any] = []

    async def _cp_execute(sql: str, params: Any = None) -> None:
        nonlocal last_rows
        norm = " ".join(sql.upper().split())
        if "FROM CHECKPOINTS" in norm:
            last_rows = [
                {
                    "checkpoint_ns": "",
                    "checkpoint_id": "cp-root",
                    "parent_checkpoint_id": None,
                    "checkpoint": {"channel_versions": {"messages": "v-root"}},
                    "metadata": {"source": "fork", "parents": {}},
                },
                {
                    "checkpoint_ns": "",
                    "checkpoint_id": "cp-turn-0",
                    "parent_checkpoint_id": "cp-root",
                    "checkpoint": {"channel_versions": {"messages": "v-turn0"}},
                    "metadata": {"source": "loop", "run_id": side_run_0},
                },
            ]
        elif "FROM CHECKPOINT_WRITES" in norm:
            last_rows = []
        elif "FROM CHECKPOINT_BLOBS" in norm:
            last_rows = [
                {
                    "checkpoint_ns": ns,
                    "channel": ch,
                    "version": ver,
                    "type": bt,
                    "blob": bb,
                }
                for (ns, ch, ver), (bt, bb) in blob_store.items()
            ]
        elif "UPDATE CHECKPOINT_BLOBS" in norm:
            bt, bb, _tid, ns, ch, ver = params
            blob_store[(ns, ch, ver)] = (bt, bb)
            last_rows = []

    async def _cp_fetchall() -> list[Any]:
        return list(last_rows)

    cp_cur.execute.side_effect = _cp_execute
    cp_cur.fetchall.side_effect = _cp_fetchall

    cp_conn = create_autospec(psycopg.AsyncConnection, instance=True)

    @asynccontextmanager
    async def _cp_cursor_cm(*args: Any, **kwargs: Any):
        yield cp_cur

    cp_conn.cursor.side_effect = _cp_cursor_cm

    updated = await purge_mod._purge_thread_checkpoints(
        cp_conn,
        serde,
        thread_id=side_id,
        min_turn=inherited_min_turn,
        max_turn=0,
        run_turn_map={side_run_0: 0},
        suffix_run_ids={side_run_0},
        suffix_task_ids=set(),
        fork_turn_base=0,
    )
    assert updated == 2
    for ver in ("v-root", "v-turn0"):
        redacted = serde.loads_typed(blob_store[("", "messages", ver)])
        assert isinstance(redacted, _DeltaSnapshot)
        joined = " ".join(str(m.content) for m in redacted.value)
        assert "Private M&A Board Call" not in joined
        assert "Confidential $500M deal terms" not in joined
        assert purge_mod.PURGED_PLACEHOLDER in joined


@pytest.mark.asyncio
async def test_side_chat_attachment_falls_back_to_quote_when_cli_tokens_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent_id = str(uuid4())
    side_id = str(uuid4())
    reader = "u-creator"
    lineage = _side_chat_lineage(parent_id=parent_id, turn_index=2, checkpoint_id="cp-2", by=reader)
    row = transcript_db.ThreadCheckpoint(
        workspace_id=str(uuid4()),
        checkpoint_id="cp-side-1",
        fork=lineage.model_dump(mode="json"),
    )

    monkeypatch.setattr(
        transcript_output,
        "thread_access",
        create_autospec(
            transcript_output.thread_access,
            return_value=Access(owner_id=reader, shared=None),
        ),
    )
    monkeypatch.setattr(
        transcript_output.db,
        "thread_checkpoint",
        create_autospec(transcript_output.db.thread_checkpoint, return_value=row),
    )
    monkeypatch.setattr(
        transcript_output,
        "get_thread_by_id",
        create_autospec(
            transcript_output.get_thread_by_id,
            return_value={"current_status": "completed"},
        ),
    )
    monkeypatch.setattr(
        transcript_output,
        "_entries",
        create_autospec(
            transcript_output._entries,
            return_value=[
                {
                    "turn": 1,
                    "file": "0001.jsonl",
                    "sha256": "abc",
                    "bytes": 64,
                    "through": "digest-1",
                }
            ],
        ),
    )
    monkeypatch.setattr(
        transcript_db,
        "own_agent_files",
        create_autospec(
            transcript_db.own_agent_files,
            return_value=[
                transcript_db.ListedFile(side_id, side_id[:8], "0001.jsonl", "abc", 64, reader)
            ],
        ),
    )
    monkeypatch.setattr(
        transcript_output,
        "_read_prefix",
        create_autospec(
            transcript_output._read_prefix,
            return_value=["Turn 1\nuser: hi\nassistant: hello"],
        ),
    )

    from src.dalton import computer_cli_guard
    from src.server.database.conversation import threads_read

    monkeypatch.setattr(
        threads_read,
        "get_thread_auth_meta",
        create_autospec(
            threads_read.get_thread_auth_meta,
            return_value={"has_personal_integration_data": False},
        ),
    )
    cli_toggle = create_autospec(
        computer_cli_guard.is_computer_cli_enabled, return_value=False
    )
    monkeypatch.setattr(computer_cli_guard, "is_computer_cli_enabled", cli_toggle)
    quoted = await transcript_output.side_chat_attachment(parent_id, side_id, reader)
    assert isinstance(quoted, Quote)
    assert "assistant: hello" in quoted.text

    cli_toggle.return_value = True
    referenced = await transcript_output.side_chat_attachment(parent_id, side_id, reader)
    assert isinstance(referenced, Reference)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["colleague_other_workspace", "own_personal_integration"])
async def test_side_chat_context_route_quotes_cross_user_and_private_threads(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Through POST /{thread_id}/side-chats/{side_id}/context, both a colleague's
    side chat in another user's workspace and an owner's personal-integration side
    chat inline Quote text even when COMPUTER_CLI is enabled."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.dalton import computer_cli_guard
    from src.server.app.threads import crud
    from src.server.database.conversation import threads_read
    from src.server.utils.api import get_current_user_id

    parent_id = str(uuid4())
    side_id = str(uuid4())
    reader = "u-colleague" if case == "colleague_other_workspace" else "u-owner"
    ws_owner = "u-owner"
    is_private = case == "own_personal_integration"
    lineage = _side_chat_lineage(parent_id=parent_id, turn_index=1, checkpoint_id="cp-1", by=reader)
    row = transcript_db.ThreadCheckpoint(
        workspace_id=str(uuid4()),
        checkpoint_id="cp-side-ctx",
        fork=lineage.model_dump(mode="json"),
    )

    monkeypatch.setattr(
        computer_cli_guard,
        "is_computer_cli_enabled",
        create_autospec(computer_cli_guard.is_computer_cli_enabled, return_value=True),
    )
    monkeypatch.setattr(
        transcript_output,
        "thread_access",
        create_autospec(
            transcript_output.thread_access,
            return_value=Access(owner_id=reader, shared=None),
        ),
    )
    monkeypatch.setattr(
        transcript_output.db,
        "thread_checkpoint",
        create_autospec(transcript_output.db.thread_checkpoint, return_value=row),
    )
    monkeypatch.setattr(
        transcript_output,
        "get_thread_by_id",
        create_autospec(
            transcript_output.get_thread_by_id,
            return_value={"current_status": "completed", "workspace_owner_id": ws_owner},
        ),
    )
    auth_meta_spy = create_autospec(
        threads_read.get_thread_auth_meta,
        return_value={"has_personal_integration_data": is_private},
    )
    monkeypatch.setattr(threads_read, "get_thread_auth_meta", auth_meta_spy)
    monkeypatch.setattr(
        transcript_output,
        "_entries",
        create_autospec(
            transcript_output._entries,
            return_value=[
                {"turn": 1, "file": "0001.jsonl", "sha256": "abc", "bytes": 32, "through": "d1"}
            ],
        ),
    )
    monkeypatch.setattr(
        transcript_db,
        "own_agent_files",
        create_autospec(
            transcript_db.own_agent_files,
            return_value=[
                transcript_db.ListedFile(side_id, side_id[:8], "0001.jsonl", "abc", 32, ws_owner)
            ],
        ),
    )
    monkeypatch.setattr(
        transcript_output,
        "_read_prefix",
        create_autospec(
            transcript_output._read_prefix,
            return_value=["Turn 1\nuser: check\nassistant: quoted body"],
        ),
    )

    app = FastAPI()
    app.include_router(crud.router)
    app.dependency_overrides[get_current_user_id] = lambda: reader
    resp = TestClient(app).post(
        f"/api/v1/threads/{parent_id}/side-chats/{side_id}/context",
        json={"share_keys": []},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["kind"] == "quote"
    assert "quoted body" in body["text"]
    if case == "own_personal_integration":
        auth_meta_spy.assert_awaited_once_with(side_id)
    else:
        auth_meta_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_colleague_side_chat_and_transcript_read_use_stored_blob_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a colleague's workspace, transcript reads use the stored workspace namespace, not thread owner."""
    parent_id = str(uuid4())
    side_id = str(uuid4())
    colleague_a = "u-colleague-a"
    ws_owner_b = "u-owner-b"
    lineage = _side_chat_lineage(parent_id=parent_id, turn_index=2, checkpoint_id="cp-2", by=colleague_a)
    row = transcript_db.ThreadCheckpoint(
        workspace_id=str(uuid4()),
        checkpoint_id="cp-side-1",
        fork=lineage.model_dump(mode="json"),
    )

    monkeypatch.setattr(
        transcript_output,
        "thread_access",
        create_autospec(
            transcript_output.thread_access,
            return_value=Access(owner_id=colleague_a, shared=None),
        ),
    )
    monkeypatch.setattr(
        transcript_output.db,
        "thread_checkpoint",
        create_autospec(transcript_output.db.thread_checkpoint, return_value=row),
    )
    monkeypatch.setattr(
        transcript_output,
        "get_thread_by_id",
        create_autospec(
            transcript_output.get_thread_by_id,
            return_value={"current_status": "completed"},
        ),
    )
    monkeypatch.setattr(
        transcript_output,
        "_entries",
        create_autospec(
            transcript_output._entries,
            return_value=[
                {
                    "turn": 1,
                    "file": "turn-0001.jsonl",
                    "sha256": "deadbeef",
                    "bytes": 128_000,
                    "through": "digest-1",
                }
            ],
        ),
    )
    monkeypatch.setattr(
        transcript_db,
        "own_agent_files",
        create_autospec(
            transcript_db.own_agent_files,
            return_value=[
                transcript_db.ListedFile(
                    side_id, side_id[:8], "turn-0001.jsonl", "deadbeef", 128_000, ws_owner_b
                )
            ],
        ),
    )
    read_prefix_spy = create_autospec(
        transcript_output._read_prefix,
        return_value=["Turn 1\nuser: hi\nassistant: large blob"],
    )
    monkeypatch.setattr(transcript_output, "_read_prefix", read_prefix_spy)
    from src.dalton import computer_cli_guard

    monkeypatch.setattr(
        computer_cli_guard,
        "is_computer_cli_enabled",
        create_autospec(computer_cli_guard.is_computer_cli_enabled, return_value=False),
    )

    quoted = await transcript_output.side_chat_attachment(parent_id, side_id, colleague_a)
    assert isinstance(quoted, Quote)
    passed_side_files = read_prefix_spy.await_args.args[1]
    assert [f.user_id for f in passed_side_files] == [ws_owner_b]

    read_prefix_spy.reset_mock()
    monkeypatch.setattr(
        transcript_output,
        "segment_states",
        create_autospec(transcript_output.segment_states, return_value={}),
    )
    out = await transcript_output.read_transcript(side_id, colleague_a, first=1, last=1)
    assert "large blob" in out.text
    passed_read_files = read_prefix_spy.await_args.args[1]
    assert [f.user_id for f in passed_read_files] == [ws_owner_b]


@pytest.mark.asyncio
async def test_served_on_computer_excludes_side_chats_from_index_and_transcript_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Owner's computer thread index and transcript list exclude side chats and private_context forks."""
    from src.server.database.conversation import thread_reach, threads_read

    assert _sql.shareable_thread("t") in thread_reach.served_on_computer_sql("t")
    assert _sql.shareable_thread("t") in transcript_db.ON_COMPUTER.condition

    conn, executed = _make_fake_conn(
        fetchall_seq=[[{"digest": "digest-hex", "conversation_thread_id": None}], [], []]
    )

    @asynccontextmanager
    async def _get_conn(*args: Any, **kwargs: Any):
        yield conn

    monkeypatch.setattr(
        db_pool,
        "get_db_connection",
        create_autospec(db_pool.get_db_connection, side_effect=_get_conn),
    )
    monkeypatch.setattr(
        transcript_db,
        "get_db_connection",
        create_autospec(transcript_db.get_db_connection, side_effect=_get_conn),
    )

    ws_id = str(uuid4())
    await threads_read.list_computer_threads("comp-owner", rows=False)
    index_sql = executed[0][0]
    # Both regular workspace branch and Home stand-in branch exclude side chats & private_context forks
    assert index_sql.count(_sql.shareable_thread("t")) >= 2

    await transcript_db.workspace_transcripts(ws_id, scope=transcript_db.ON_COMPUTER)
    assert _sql.shareable_thread("t") in executed[1][0]

    await transcript_db.list_transcript_tree(ws_id, None, 20, scope=transcript_db.ON_COMPUTER)
    assert _sql.shareable_thread("t") in executed[2][0]


@pytest.mark.asyncio
async def test_atomic_update_thread_sharing_enforces_upstream_shareable_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid = str(uuid4())
    conn, executed = _make_fake_conn(fetchone_seq=[None, {"conversation_thread_id": tid, "is_shared": False}])

    @asynccontextmanager
    async def _get_conn(*args: Any, **kwargs: Any):
        yield conn

    monkeypatch.setattr(
        db_pool,
        "get_db_connection",
        create_autospec(db_pool.get_db_connection, side_effect=_get_conn),
    )

    res_enable = await share_redaction.atomic_update_thread_sharing(tid, True)
    assert res_enable is None
    assert _sql.shareable_thread("conversation_threads") in executed[0][0]

    res_disable = await share_redaction.atomic_update_thread_sharing(tid, False)
    assert res_disable is not None
    assert "AND TRUE" in executed[1][0]


@pytest.mark.asyncio
async def test_read_thread_first_personal_segment_starts_at_1_for_side_chat() -> None:
    tid = str(uuid4())
    # Side chat (second column True) with has_personal_integration_data=True -> 1 immediately
    side_conn, side_executed = _make_fake_conn(fetchone_seq=[(True, True)])
    seg_side = await personal_integration_trace.read_thread_first_personal_segment(
        tid, conn=side_conn
    )
    assert seg_side == 1
    assert _sql.shareable_thread("conversation_threads") in side_executed[0][0]
    # Did not fall through to MIN(turn_index) query
    assert len(side_executed) == 1

    # Ordinary thread (second column False) still offsets by MIN(turn_index) + 1
    normal_conn, _ = _make_fake_conn(fetchone_seq=[(True, False), (3,)])
    seg_normal = await personal_integration_trace.read_thread_first_personal_segment(
        tid, conn=normal_conn
    )
    assert seg_normal == 4


@pytest.mark.asyncio
async def test_require_thread_access_denies_side_chat_and_private_context_to_non_creators(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    side_id = str(uuid4())
    fork_id = str(uuid4())
    ws_id = str(uuid4())
    creator = "u-colleague-a"
    ws_owner = "u-owner-b"

    monkeypatch.setattr(
        sharing,
        "_multiuser_auth_enabled",
        create_autospec(sharing._multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        sharing,
        "_sharing_auth_enabled",
        create_autospec(sharing._sharing_auth_enabled, return_value=True),
    )

    # 1. Side chat (is_shareable_thread=False from get_thread_auth_meta): workspace owner B gets 404
    side_meta = {
        "user_id": creator,
        "thread_user_id": creator,
        "workspace_owner_id": ws_owner,
        "workspace_id": ws_id,
        "is_side_chat": True,
        "is_shareable_thread": False,
        "metadata": _side_chat_lineage(parent_id=str(uuid4()), by=creator).as_metadata(),
        "has_personal_integration_data": False,
    }
    get_meta_mock = create_autospec(conv_db.get_thread_auth_meta, return_value=side_meta)
    monkeypatch.setattr(conv_db, "get_thread_auth_meta", get_meta_mock)
    with pytest.raises(HTTPException) as exc_side:
        await sharing.require_thread_access(side_id, ws_owner, channel="web", need="read")
    assert exc_side.value.status_code == 404

    # 2. Regular fork carrying private_context=True (is_shareable_thread=False): workspace owner B gets 404
    private_fork_lineage = ForkLineage(
        kind="durable",
        private_context=True,
        thread_id=side_id,
        cut="through_turn",
        turn_index=1,
        checkpoint_id="cp-1",
        copy_scratchpad=True,
        tasks=0,
        title="Fork of side",
        at=datetime(2026, 12, 16, tzinfo=timezone.utc),
        by=creator,
    )
    fork_meta = {
        "user_id": creator,
        "thread_user_id": creator,
        "workspace_owner_id": ws_owner,
        "workspace_id": ws_id,
        "is_side_chat": False,
        "is_shareable_thread": False,
        "metadata": private_fork_lineage.as_metadata(),
        "has_personal_integration_data": False,
    }
    get_meta_mock.return_value = fork_meta
    with pytest.raises(HTTPException) as exc_fork:
        await sharing.require_thread_access(fork_id, ws_owner, channel="web", need="read")
    assert exc_fork.value.status_code == 404

    # 3. Fail-closed when metadata is missing/unreadable or DB is unavailable (never allows)
    get_meta_mock.return_value = {
        "user_id": creator,
        "thread_user_id": creator,
        "workspace_owner_id": ws_owner,
        "workspace_id": ws_id,
        "has_personal_integration_data": False,
    }
    with pytest.raises(HTTPException) as exc_unreadable:
        await sharing.require_thread_access(fork_id, ws_owner, channel="web", need="read")
    assert exc_unreadable.value.status_code == 404

    get_meta_mock.side_effect = RuntimeError("Conversation database pool is not open")
    with pytest.raises(HTTPException) as exc_db_down:
        await sharing.require_thread_access(
            side_id,
            ws_owner,
            channel="web",
            need="read",
            owner_id=creator,
            workspace_owner_id=ws_owner,
            workspace_id=ws_id,
        )
    assert exc_db_down.value.status_code == 404
    get_meta_mock.side_effect = None

    # 3b. Authoritative get_thread_auth_meta SQL computes is_shareable_thread via upstream _sql.shareable_thread
    from src.server.database.conversation import threads_read

    meta_conn, meta_executed = _make_fake_conn(fetchone_seq=[{"is_shareable_thread": False}])
    await threads_read.get_thread_auth_meta(side_id, conn=meta_conn)
    assert f"{_sql.shareable_thread('t')} AS is_shareable_thread" in meta_executed[0][0]

    # 4. Creator accessing their own side chat is allowed
    monkeypatch.setattr(
        sharing,
        "get_user_tier",
        create_autospec(sharing.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        sharing,
        "require_team_reader",
        create_autospec(sharing.require_team_reader, return_value=None),
    )
    monkeypatch.setattr(
        sharing,
        "is_colleague_dispatch_enabled",
        create_autospec(sharing.is_colleague_dispatch_enabled, return_value=True),
    )
    monkeypatch.setattr(
        sharing,
        "_guard_thread_not_foreign_home_stand_in",
        create_autospec(sharing._guard_thread_not_foreign_home_stand_in, return_value=None),
    )
    owner_out = await sharing.require_thread_access(
        side_id, creator, channel="web", need="read", meta=side_meta
    )
    assert owner_out == creator


@pytest.mark.asyncio
async def test_fork_thread_side_chat_passes_read_through_to_purge_fence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.server.database import thread_fork
    from src.server.database.conversation import threads_read
    from src.server.services import writer_guard
    from src.server.services.forks import service as fork_service
    from src.server.services.forks.model import ForkRequest
    from src.server.services.forks.snapshot import Snapshot

    source_id = str(uuid4())
    ws_id = str(uuid4())
    caller = "u-creator"
    source_meta = {
        "user_id": caller,
        "thread_user_id": caller,
        "workspace_owner_id": caller,
        "workspace_id": ws_id,
        "title": "Main chat",
        "llm_model": "gpt-5",
        "reasoning_effort": None,
        "fast_mode": False,
        "is_side_chat": False,
        "metadata": {},
        "has_personal_integration_data": True,
    }
    snap = Snapshot(
        source_thread_id=source_id,
        checkpoint_id=None,
        turn_indexes=[],
        read_through=5,
        run_horizon=5,
        tip_read=None,
        prefill=None,
    )
    plan = thread_fork.LedgerPlan(source_thread_id=source_id)
    fake_conn, _ = _make_fake_conn()

    @asynccontextmanager
    async def _tx():
        yield

    fake_conn.transaction.side_effect = _tx

    @asynccontextmanager
    async def _get_conn(*args: Any, **kwargs: Any):
        yield fake_conn

    assert_fence = create_autospec(
        purge_fence.assert_fork_source_not_purging_tx, return_value=None
    )
    monkeypatch.setattr(
        threads_read,
        "get_thread_auth_meta",
        create_autospec(threads_read.get_thread_auth_meta, return_value=source_meta),
    )
    monkeypatch.setattr(
        fork_service,
        "thread_access",
        create_autospec(
            fork_service.thread_access, return_value=Access(owner_id=caller, shared=None)
        ),
    )
    monkeypatch.setattr(
        fork_service,
        "check_colleague_workspace_write",
        create_autospec(fork_service.check_colleague_workspace_write, return_value=None),
    )
    monkeypatch.setattr(
        purge_fence,
        "read_expected_purge_generation",
        create_autospec(purge_fence.read_expected_purge_generation, return_value=7),
    )
    monkeypatch.setattr(purge_fence, "assert_fork_source_not_purging_tx", assert_fence)
    monkeypatch.setattr(
        purge_fence,
        "copy_personal_integration_state_for_fork_tx",
        create_autospec(
            purge_fence.copy_personal_integration_state_for_fork_tx, return_value=None
        ),
    )
    monkeypatch.setattr(
        fork_service,
        "take_snapshot",
        create_autospec(fork_service.take_snapshot, return_value=snap),
    )
    monkeypatch.setattr(
        threads_read,
        "read_thread_subagents_allowed",
        create_autospec(threads_read.read_thread_subagents_allowed, return_value=None),
    )
    monkeypatch.setattr(
        fork_service, "_plan", create_autospec(fork_service._plan, return_value=plan)
    )
    monkeypatch.setattr(
        writer_guard,
        "guard_enabled",
        create_autospec(writer_guard.guard_enabled, return_value=True),
    )
    monkeypatch.setattr(
        fork_service,
        "get_db_connection",
        create_autospec(fork_service.get_db_connection, side_effect=_get_conn),
    )
    monkeypatch.setattr(
        fork_service,
        "_hold_source",
        create_autospec(fork_service._hold_source, return_value=None),
    )
    monkeypatch.setattr(
        thread_fork,
        "check_source",
        create_autospec(thread_fork.check_source, return_value=None),
    )
    monkeypatch.setattr(
        fork_service,
        "_write_checkpoints",
        create_autospec(fork_service._write_checkpoints, return_value=None),
    )
    monkeypatch.setattr(
        fork_service,
        "create_thread",
        create_autospec(fork_service.create_thread, return_value=None),
    )
    monkeypatch.setattr(
        thread_fork,
        "write_tasks",
        create_autospec(thread_fork.write_tasks, return_value=None),
    )
    monkeypatch.setattr(
        thread_fork,
        "finish_thread",
        create_autospec(thread_fork.finish_thread, return_value=None),
    )
    monkeypatch.setattr(
        thread_fork,
        "hold_thread_row",
        create_autospec(thread_fork.hold_thread_row, return_value=None),
    )

    result = await fork_service.fork_thread(
        ForkRequest(
            source_thread_id=source_id,
            cut=LatestStep(),
            user_id=caller,
            kind=SIDE_CHAT,
        )
    )
    assert result.thread_id
    assert_fence.assert_awaited_once_with(
        fake_conn,
        source_id,
        cut_turn_index=5,
        expected_purge_gen=7,
    )

