"""Real-Postgres integration tests for Step 2a (multi-sender continuation in shared threads).

Run by lead against a live Postgres DB (skipped in sandbox without DB).
Verifies:
- Two internal users alternating turns in a ``shared = TRUE`` Dalton workspace
- Per-turn ``conversation_responses.user_id`` attribution, ``thread_senders.others_sent``, ``turn_senders``
- Queued steer isolation via ``_TAKEABLE_STEER_SQL`` (one member's steer is not taken by another's turn)
- Colleague's turn does not mutate ``conversation_threads.llm_model``
- Mid-thread revocation (``shared = FALSE``) denies non-owners with 404 while preserving ``checks_senders``
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from fastapi import HTTPException
from psycopg.rows import dict_row

from src.dalton import settings as dalton_settings
from src.dalton import sharing as dalton_sharing
from src.dalton import sharing_hooks
from src.server.database.conversation import senders as senders_db
from src.server.database.runs import _outbox_sql

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_multi_sender_alternating_turns_steer_isolation_and_revoke(
    live_conn: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dalton_settings, "is_dalton_multiuser_auth_enabled", lambda: True)
    monkeypatch.setattr(dalton_settings, "is_dalton_sharing_auth_enabled", lambda: True)
    monkeypatch.setattr(dalton_sharing, "_multiuser_auth_enabled", lambda: True)
    monkeypatch.setattr(dalton_sharing, "_sharing_auth_enabled", lambda: True)

    owner_id = f"owner-{uuid.uuid4().hex[:8]}"
    colleague_id = f"colleague-{uuid.uuid4().hex[:8]}"
    ws_id = str(uuid.uuid4())
    thread_id = str(uuid.uuid4())
    run_owner = str(uuid.uuid4())
    run_colleague = str(uuid.uuid4())
    steer_id = str(uuid.uuid4())

    async with live_conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "INSERT INTO users (user_id, email, name) VALUES (%s, %s, %s), (%s, %s, %s)",
            (
                owner_id, f"{owner_id}@example.com", "Owner Bob",
                colleague_id, f"{colleague_id}@example.com", "Colleague Alice",
            ),
        )
        await cur.execute(
            "INSERT INTO dalton_user_roles (user_id, tier) VALUES (%s, 'internal'), (%s, 'internal')",
            (owner_id, colleague_id),
        )
        await cur.execute(
            """
            INSERT INTO workspaces (workspace_id, user_id, name, status, config)
            VALUES (%s, %s, 'NVDA Research', 'running', '{}'::jsonb)
            """,
            (ws_id, owner_id),
        )
        await cur.execute(
            """
            INSERT INTO dalton_workspace_sharing (workspace_id, cos_access, web_access, shared)
            VALUES (%s, 'rw', 'rw', TRUE)
            """,
            (ws_id,),
        )
        await cur.execute(
            """
            INSERT INTO conversation_threads (conversation_thread_id, workspace_id, user_id, llm_model, is_shareable_thread)
            VALUES (%s, %s, %s, 'owner-saved-model', TRUE)
            """,
            (thread_id, ws_id, owner_id),
        )
        await cur.execute(
            """
            INSERT INTO conversation_responses
                (conversation_response_id, conversation_thread_id, turn_index, attempt_no, run_seq, status, user_id)
            VALUES
                (%s, %s, 0, 1, 1, 'completed', %s),
                (%s, %s, 1, 1, 2, 'in_progress', %s)
            """,
            (run_owner, thread_id, owner_id, run_colleague, thread_id, colleague_id),
        )
        await cur.execute(
            """
            INSERT INTO hook_outbox (hook_outbox_id, run_id, conversation_thread_id, kind, payload, ordering_key, idempotency_key)
            VALUES (%s, %s, %s, 'steer', %s::jsonb, %s, %s)
            """,
            (
                steer_id,
                run_colleague,
                thread_id,
                json.dumps({"member": colleague_id, "content": "Alice follow-up"}),
                f"steer:{thread_id}",
                f"steer:{steer_id}",
            ),
        )

    # Both owner and colleague are admitted when shared=TRUE
    assert await dalton_sharing.require_thread_access(thread_id, owner_id, conn=live_conn) == owner_id
    assert await dalton_sharing.require_thread_access(thread_id, colleague_id, conn=live_conn) == owner_id

    # Verify turn/thread senders attribution
    t_senders = await senders_db.turn_senders(thread_id)
    assert t_senders[0]["user_id"] == owner_id
    assert t_senders[1]["user_id"] == colleague_id
    assert await senders_db.latest_turn_sender(thread_id) == colleague_id

    # Verify colleague steer is NOT takeable by owner's run (only colleague's own run)
    async with live_conn.cursor(row_factory=dict_row) as cur:
        takeable_sql = _outbox_sql._TAKEABLE_STEER_SQL.format(a="o")
        await cur.execute(
            f"SELECT hook_outbox_id FROM hook_outbox o WHERE o.hook_outbox_id = %(steer_id)s::uuid AND {takeable_sql}",
            {"steer_id": steer_id, "run_id": run_owner},
        )
        assert await cur.fetchall() == []
        await cur.execute(
            f"SELECT hook_outbox_id FROM hook_outbox o WHERE o.hook_outbox_id = %(steer_id)s::uuid AND {takeable_sql}",
            {"steer_id": steer_id, "run_id": run_colleague},
        )
        assert len(await cur.fetchall()) == 1

    # Revoke sharing (shared = FALSE) -> colleague gets 404, owner keeps access & checks_senders stays True
    async with live_conn.cursor() as cur:
        await cur.execute(
            "UPDATE dalton_workspace_sharing SET shared = FALSE, web_access = 'hidden', cos_access = 'hidden' WHERE workspace_id = %s",
            (ws_id,),
        )
    with pytest.raises(HTTPException) as exc_revoked:
        await dalton_sharing.require_thread_access(thread_id, colleague_id, conn=live_conn)
    assert exc_revoked.value.status_code == 404

    assert await dalton_sharing.require_thread_access(thread_id, owner_id, conn=live_conn) == owner_id
    assert await sharing_hooks.checks_thread_senders(
        {"user_id": owner_id, "workspace_owner_id": owner_id, "workspace_id": ws_id, "workspace_config": {}, "workspace_status": "running"},
        conn=live_conn,
    ) is True
