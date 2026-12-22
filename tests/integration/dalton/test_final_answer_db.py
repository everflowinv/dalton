"""One question, one suggestion: only the answer nothing follows is final, on real PostgreSQL."""

from __future__ import annotations

import json
import uuid

import pytest
import pytest_asyncio

from src.dalton.conversations.final_answer import not_final_reason
from tests.integration.dalton.test_thread_seen_all_db import _thread
from tests.integration.test_shared_thread_reads_db import _turn

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _tuple_rows(patched_get_db_connection, monkeypatch):
    from tests.integration.thread_fixtures import app_rows

    app_rows(monkeypatch)


async def _run(conn, thread: str, *, kind: str | None = None, **meta) -> str:
    run, _ = await _turn(conn, thread, "final-me", "completed")
    await conn.execute(
        "UPDATE conversation_responses SET metadata = %s::jsonb WHERE conversation_response_id = %s",
        (json.dumps(meta), run),
    )
    if kind:
        await conn.execute(
            "INSERT INTO conversation_queries (conversation_thread_id, turn_index, content, type, metadata, created_at)"
            " SELECT conversation_thread_id, turn_index, 'q', 'system', %s::jsonb, now()"
            " FROM conversation_responses WHERE conversation_response_id = %s",
            (json.dumps({"report_source": {"kind": kind}}), run),
        )
    return run


async def _report_job(conn, thread: str, key: str, dispatched: str | None = None) -> None:
    """A subagent's report as its outbox row stands: waiting, or its run dispatched and not yet acknowledged."""
    await conn.execute(
        "INSERT INTO hook_outbox (conversation_thread_id, hook_type, ordering_key, idempotency_key, status, payload)"
        " VALUES (%s, 'task_report_back', %s, %s, %s, %s::jsonb)",
        (thread, thread, key, "claimed" if dispatched else "pending", json.dumps({"dispatched_run_id": dispatched})),
    )


@pytest_asyncio.fixture
async def thread(patched_get_db_connection, cleanup_tables):
    workspace = uuid.uuid4()
    async with patched_get_db_connection() as conn:
        await conn.execute("INSERT INTO users (user_id) VALUES ('final-me')")
        await conn.execute(
            "INSERT INTO workspaces (workspace_id, user_id, name, status) VALUES (%s, 'final-me', 'W', 'running')",
            (workspace,),
        )
        return await _thread(conn, workspace, 0)


ASKED = {"run_origin": "turn", "unwatched": False}
REPORT = {"run_origin": "report", "unwatched": True}


async def test_only_the_answer_after_the_last_subagent_is_final(patched_get_db_connection, thread):
    async with patched_get_db_connection() as conn:
        await _run(conn, thread, **ASKED)
    assert await not_final_reason(thread) is None

    async with patched_get_db_connection() as conn:
        await conn.execute("INSERT INTO subagent_tasks (thread_id, task_id) VALUES (%s, 't1')", (thread,))
        await conn.execute("INSERT INTO subagent_runs (thread_id, task_id) VALUES (%s, 't1')", (thread,))
    assert await not_final_reason(thread) == "more_to_come"

    async with patched_get_db_connection() as conn:
        await conn.execute("UPDATE subagent_runs SET status = 'completed' WHERE thread_id = %s", (thread,))
        await _report_job(conn, thread, "last")
    assert await not_final_reason(thread) == "more_to_come"

    # The last report's own run has ended; its row is acknowledged a little later.
    async with patched_get_db_connection() as conn:
        last = await _run(conn, thread, kind="task", **REPORT)
        await conn.execute("DELETE FROM hook_outbox WHERE idempotency_key = 'last'")
        await _report_job(conn, thread, "last", dispatched=last)
    assert await not_final_reason(thread) is None


@pytest.mark.parametrize("asked", [{"run_origin": "automation", "unwatched": True}, {**ASKED, "unwatched": True}, None])
async def test_a_report_on_work_no_person_sent_is_nobodys(patched_get_db_connection, thread, asked):
    async with patched_get_db_connection() as conn:
        if asked:
            await _run(conn, thread, **asked)
        await _run(conn, thread, kind="task", **REPORT)
    assert await not_final_reason(thread) == "nobody_asked"


@pytest.mark.parametrize("kind", ["agent_message", "automation_stopped"])
async def test_a_notice_does_not_borrow_an_earlier_question(patched_get_db_connection, thread, kind):
    async with patched_get_db_connection() as conn:
        await _run(conn, thread, **ASKED)
        await _run(conn, thread, kind=kind, **REPORT)
        await _run(conn, thread, kind="task", **REPORT)
    assert await not_final_reason(thread) == "nobody_asked"
