"""Real-Postgres integration tests for Step 2a (multi-sender continuation in shared threads).

Run by lead against a live Postgres DB using the standard ``dalton_schema`` +
``patched_get_db_connection`` fixtures (skipped in sandboxes without Postgres).
Verifies:
- Solo 1 turn -> ``thread_has_other_senders`` is False (compares against ``w.user_id``)
- Second internal user speaks -> ``thread_has_other_senders`` is True
- Item 3: ``list_steerable_report_jobs`` & ``hold_steered_report_jobs`` filter by sender
- Item 4: ``list_returned_task_steers(..., user_id=...)`` returns only caller's steers
- Item 6: ``reassign_thread_llm_models`` only updates threads inside ``user_id``'s own workspaces
- Revocation (``shared = FALSE``) immediately denies colleague with 404 while keeping ``checks_senders``
"""

from __future__ import annotations

import json
import uuid

from unittest.mock import create_autospec

import psycopg
import pytest
from fastapi import HTTPException

from src.dalton import settings as dalton_settings
from src.dalton import sharing as dalton_sharing
from src.dalton import sharing_hooks
from src.server.database.conversation import senders as senders_db
from src.server.database.conversation.threads_read import get_thread_auth_meta
from src.server.database.conversation import thread_settings
from src.server.database.runs import report_holds, task_steers
from src.server.database.runs.command_runs import notice_ordering_key
from tests.integration.thread_fixtures import app_rows

pytestmark = pytest.mark.integration


async def _owner_turn_flags(thread_id: str, owner_id: str, ws_id: str) -> tuple[bool, bool]:
    return await sharing_hooks.turn_identity_flags(
        thread_id,
        await get_thread_auth_meta(thread_id),
        user_id=owner_id,
        ws_owner_id=owner_id,
        workspace_id=ws_id,
        workspace=None,
    )


@pytest.mark.asyncio
async def test_multi_sender_step2a_real_postgres(
    dalton_schema,
    patched_get_db_connection,
    test_db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_rows(monkeypatch)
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
        "_multiuser_auth_enabled",
        create_autospec(dalton_sharing._multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "_sharing_auth_enabled",
        create_autospec(dalton_sharing._sharing_auth_enabled, return_value=True),
    )

    owner_id = f"owner-{uuid.uuid4().hex[:8]}"
    colleague_id = f"colleague-{uuid.uuid4().hex[:8]}"
    ws_owner = str(uuid.uuid4())
    ws_colleague = str(uuid.uuid4())
    computer_id = str(uuid.uuid4())
    thread_id = str(uuid.uuid4())
    colleague_own_thread = str(uuid.uuid4())
    run_owner = str(uuid.uuid4())
    run_colleague = str(uuid.uuid4())
    run_owner_next = str(uuid.uuid4())
    report_owner = str(uuid.uuid4())
    cmd_notice_id = str(uuid.uuid4())
    cmd_id = f"bg-{uuid.uuid4().hex[:12]}"
    steer_owner = str(uuid.uuid4())
    steer_colleague = str(uuid.uuid4())

    async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
        await conn.execute(
            "INSERT INTO users (user_id, email, name) VALUES (%s, %s, %s), (%s, %s, %s)",
            (
                owner_id, f"{owner_id}@example.com", "Owner Bob",
                colleague_id, f"{colleague_id}@example.com", "Colleague Alice",
            ),
        )
        await conn.execute(
            "INSERT INTO dalton_user_roles (user_id, tier) VALUES (%s, 'internal'), (%s, 'internal')",
            (owner_id, colleague_id),
        )
        await conn.execute(
            """
            INSERT INTO workspaces (workspace_id, user_id, name, status, config)
            VALUES (%s, %s, 'NVDA Research', 'running', '{}'::jsonb),
                   (%s, %s, 'Alice Own', 'running', '{}'::jsonb)
            """,
            (ws_owner, owner_id, ws_colleague, colleague_id),
        )
        await conn.execute(
            """
            INSERT INTO dalton_workspace_sharing (workspace_id, cos_access, web_access, shared)
            VALUES (%s, 'rw', 'rw', TRUE)
            """,
            (ws_owner,),
        )
        await conn.execute(
            """
            INSERT INTO conversation_threads
                (conversation_thread_id, workspace_id, user_id, current_status, thread_index, llm_model)
            VALUES (%s, %s, %s, 'completed', 0, 'old-default'),
                   (%s, %s, %s, 'completed', 0, 'old-default')
            """,
            (thread_id, ws_owner, owner_id, colleague_own_thread, ws_colleague, colleague_id),
        )
        await conn.execute(
            """
            INSERT INTO conversation_responses
                (conversation_response_id, conversation_thread_id, turn_index, attempt_no, status, user_id, created_at)
            VALUES (%s, %s, 0, 1, 'in_progress', %s, NOW())
            """,
            (run_owner, thread_id, owner_id),
        )
        await conn.execute(
            "UPDATE conversation_responses SET status = 'completed' WHERE conversation_response_id = %s",
            (run_owner,),
        )

    # Solo 1 turn: created_by is NULL, yet w.user_id == r.user_id -> MUST be False
    assert await sharing_hooks.thread_has_other_senders(thread_id, workspace_owner_id=owner_id) is False
    # The owner's own next turn, through the row the send path reads.
    assert await _owner_turn_flags(thread_id, owner_id, ws_owner) == (True, False)

    # Add colleague's turn + owner's pending report + owner's command_notice + two returned task steers
    async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
        await conn.execute(
            """
            INSERT INTO conversation_responses
                (conversation_response_id, conversation_thread_id, turn_index, attempt_no, status, user_id, created_at)
            VALUES (%s, %s, 1, 1, 'in_progress', %s, NOW())
            """,
            (run_colleague, thread_id, colleague_id),
        )
        await conn.execute(
            """
            INSERT INTO command_runs
                (command_id, conversation_thread_id, user_id, workspace_id, computer_id, tool, log_path, job_ref, status, started_at, ended_at)
            VALUES (%s, %s, %s, %s, %s, 'Bash', '/tmp/bg.log', '{}'::jsonb, 'completed', NOW(), NOW())
            """,
            (cmd_id, thread_id, owner_id, ws_owner, computer_id),
        )
        await conn.execute(
            """
            INSERT INTO hook_outbox
                (hook_outbox_id, run_id, conversation_thread_id, hook_type, payload, ordering_key, idempotency_key, status)
            VALUES
                (%s, %s, %s, 'report_back', %s::jsonb, %s, %s, 'pending'),
                (%s, %s, %s, 'steer', %s::jsonb, %s, %s, 'done'),
                (%s, %s, %s, 'steer', %s::jsonb, %s, %s, 'done')
            """,
            (
                report_owner, run_owner, thread_id,
                json.dumps({"user_id": owner_id, "summary": "owner task finished"}),
                thread_id, f"rb:{report_owner}",
                steer_owner, run_owner, thread_id,
                json.dumps({"target": "task", "task_id": "t1", "outcome": "returned", "returned_run_id": "tr-1", "user_id": owner_id, "content": "owner secret"}),
                f"steer:{thread_id}:t1", f"steer:{steer_owner}",
                steer_colleague, run_colleague, thread_id,
                json.dumps({"target": "task", "task_id": "t1", "outcome": "returned", "returned_run_id": "tr-1", "user_id": colleague_id, "content": "alice own"}),
                f"steer:{thread_id}:t1", f"steer:{steer_colleague}",
            ),
        )
        await conn.execute(
            """
            INSERT INTO hook_outbox
                (hook_outbox_id, run_id, conversation_thread_id, hook_type, payload, ordering_key, idempotency_key, status)
            VALUES (%s, NULL, %s, 'command_notice', %s::jsonb, %s, %s, 'pending')
            """,
            (
                cmd_notice_id,
                thread_id,
                json.dumps({"command_id": cmd_id}),
                notice_ordering_key(thread_id),
                f"cmd:{cmd_notice_id}",
            ),
        )

    assert await sharing_hooks.thread_has_other_senders(thread_id, workspace_owner_id=owner_id) is True
    # The owner's own next turn, through the row the send path reads.
    assert await _owner_turn_flags(thread_id, owner_id, ws_owner) == (True, True)
    assert await senders_db.latest_turn_sender(thread_id) == colleague_id

    # Item 3: colleague's running turn does NOT list or claim owner's pending report OR command_notice
    colleague_visible_reports = await report_holds.list_steerable_report_jobs(
        thread_id, match_sender_of_run=run_colleague
    )
    assert colleague_visible_reports == []
    held_by_colleague = await report_holds.hold_steered_report_jobs(
        [report_owner, cmd_notice_id], run_id=run_colleague, match_sender=True
    )
    assert held_by_colleague == []

    # Owner's own run DOES list and claim owner's command_notice (resolved via command_runs.user_id)
    async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
        await conn.execute(
            "UPDATE conversation_responses SET status = 'completed' WHERE conversation_response_id = %s",
            (run_colleague,),
        )
        await conn.execute(
            """
            INSERT INTO conversation_responses
                (conversation_response_id, conversation_thread_id, turn_index, attempt_no, status, user_id, created_at)
            VALUES (%s, %s, 2, 1, 'in_progress', %s, NOW())
            """,
            (run_owner_next, thread_id, owner_id),
        )
    # A fork inherits the other senders of the turns it borrows, and only of those.
    fork_with, fork_before = str(uuid.uuid4()), str(uuid.uuid4())
    async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
        for idx, (fork_id, through) in enumerate(((fork_with, 1), (fork_before, 0))):
            borrow = {"ancestors": [{"thread_id": thread_id, "first_turn": 0, "through_turn": through}]}
            await conn.execute(
                """
                INSERT INTO conversation_threads
                    (conversation_thread_id, workspace_id, current_status, thread_index, metadata)
                VALUES (%s, %s, 'completed', %s, %s::jsonb)
                """,
                (fork_id, ws_owner, 90 + idx, json.dumps({"fork": {"borrow": borrow}})),
            )
    assert await sharing_hooks.thread_has_other_senders(fork_with, workspace_owner_id=owner_id) is True
    assert await sharing_hooks.thread_has_other_senders(fork_before, workspace_owner_id=owner_id) is False

    owner_visible_reports = await report_holds.list_steerable_report_jobs(
        thread_id, match_sender_of_run=run_owner_next
    )
    assert {str(r["hook_outbox_id"]) for r in owner_visible_reports} >= {cmd_notice_id}
    held_by_owner = await report_holds.hold_steered_report_jobs(
        [cmd_notice_id], run_id=run_owner_next, match_sender=True
    )
    assert held_by_owner == [cmd_notice_id]

    # Item 4: returned_steers returns ONLY the caller's own steer
    alice_returned = await task_steers.list_returned_task_steers(
        thread_id, "t1", "tr-1", user_id=colleague_id
    )
    assert [s["content"] for s in alice_returned] == ["alice own"]
    bob_returned = await task_steers.list_returned_task_steers(
        thread_id, "t1", "tr-1", user_id=owner_id
    )
    assert [s["content"] for s in bob_returned] == ["owner secret"]

    # Item 6: reassign_thread_llm_models updates ONLY threads inside user_id's own workspaces
    async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
        await conn.execute(
            "UPDATE conversation_threads SET user_id = %s WHERE conversation_thread_id = %s",
            (colleague_id, thread_id),
        )
    moved = await thread_settings.reassign_thread_llm_models(colleague_id, "old-default", "new-default")
    assert moved == 1
    async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT conversation_thread_id::text, llm_model FROM conversation_threads WHERE conversation_thread_id = ANY(%s::uuid[])",
                ([thread_id, colleague_own_thread],),
            )
            models = dict(await cur.fetchall())
    assert models[thread_id] == "old-default"
    assert models[colleague_own_thread] == "new-default"

    # Revoke sharing -> colleague denied 404, owner allowed, checks_senders stays True
    async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
        await conn.execute(
            "UPDATE dalton_workspace_sharing SET shared = FALSE, web_access = 'hidden', cos_access = 'hidden' WHERE workspace_id = %s",
            (ws_owner,),
        )
    with pytest.raises(HTTPException) as exc_revoked:
        await dalton_sharing.require_thread_access(thread_id, colleague_id)
    assert exc_revoked.value.status_code == 404
    # The conversation now carries the colleague's id (set above), which is what admission returns.
    assert await dalton_sharing.require_thread_access(thread_id, owner_id) == colleague_id
    assert await sharing_hooks.checks_thread_senders(
        {"user_id": owner_id, "workspace_owner_id": owner_id, "workspace_id": ws_owner, "workspace_config": {}, "workspace_status": "running"}
    ) is True
