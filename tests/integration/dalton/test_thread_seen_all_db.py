"""Mark all read, on real PostgreSQL: it clears the caller's unread set only."""

from __future__ import annotations

import uuid

import pytest

from tests.integration.test_shared_thread_reads_db import _thread_row, _turn, _unseen

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _tuple_rows(patched_get_db_connection, monkeypatch):
    from tests.integration.thread_fixtures import app_rows

    app_rows(monkeypatch)


async def _thread(conn, workspace: uuid.UUID, index: int, *, archived: bool = False) -> str:
    thread = uuid.uuid4()
    await conn.execute(
        "INSERT INTO conversation_threads"
        " (conversation_thread_id, workspace_id, current_status, thread_index, archived_at)"
        " VALUES (%s, %s, 'completed', %s, CASE WHEN %s THEN NOW() END)",
        (thread, workspace, index, archived),
    )
    return str(thread)


async def test_marks_every_finished_thread_of_the_caller(
    patched_get_db_connection, cleanup_tables, monkeypatch
):
    from src.dalton.database import thread_seen
    from src.server.database.conversation.threads_read import get_thread_lifecycle_rows

    monkeypatch.setattr(thread_seen, "get_db_connection", patched_get_db_connection)
    me, other = "seen-all-me", "seen-all-other"
    async with patched_get_db_connection() as conn:
        workspaces = {}
        for user in (me, other):
            workspaces[user] = uuid.uuid4()
            await conn.execute("INSERT INTO users (user_id) VALUES (%s)", (user,))
            await conn.execute(
                "INSERT INTO workspaces (workspace_id, user_id, name, status) VALUES (%s, %s, 'W', 'running')",
                (workspaces[user], user),
            )
        finished = [await _thread(conn, workspaces[me], i) for i in range(3)]
        seqs = [(await _turn(conn, t, me, "completed"))[1] for t in finished]
        waiting = await _thread(conn, workspaces[me], 3)
        await _turn(conn, waiting, me, "interrupted", "user_input")
        archived = await _thread(conn, workspaces[me], 4, archived=True)
        await _turn(conn, archived, me, "completed")
        theirs = await _thread(conn, workspaces[other], 0)
        await _turn(conn, theirs, other, "completed")

    assert await thread_seen.mark_all_threads_seen(me) == 3
    assert await thread_seen.mark_all_threads_seen(me) == 0

    assert _unseen((await get_thread_lifecycle_rows(me))[0]) == set()
    assert _unseen((await get_thread_lifecycle_rows(other))[0]) == {theirs}
    async with patched_get_db_connection() as conn:
        assert [(await _thread_row(conn, t))[0] for t in finished] == seqs
        assert (await _thread_row(conn, waiting))[0] == 0
        assert (await _thread_row(conn, archived))[0] == 0


async def test_the_snapshot_names_each_runs_origin(
    patched_get_db_connection, cleanup_tables, monkeypatch
):
    from src.dalton.database import thread_seen

    monkeypatch.setattr(thread_seen, "get_db_connection", patched_get_db_connection)
    workspace = uuid.uuid4()
    async with patched_get_db_connection() as conn:
        await conn.execute("INSERT INTO users (user_id) VALUES ('origin-me')")
        await conn.execute(
            "INSERT INTO workspaces (workspace_id, user_id, name, status) VALUES (%s, 'origin-me', 'W', 'running')",
            (workspace,),
        )
        own, _ = await _turn(conn, await _thread(conn, workspace, 0), "origin-me", "completed")
        scheduled, _ = await _turn(conn, await _thread(conn, workspace, 1), "origin-me", "completed")
        await conn.execute(
            """UPDATE conversation_responses SET metadata = '{"automation_id": "a"}'"""
            " WHERE conversation_response_id = %s",
            (scheduled,),
        )

    entries = [{"run_id": own}, {"run_id": scheduled}]
    await thread_seen.add_run_origin(entries)
    assert entries == [{"run_id": own, "origin": "turn"}, {"run_id": scheduled, "origin": "automation"}]
