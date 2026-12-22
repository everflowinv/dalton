"""Real-Postgres checks for computer CLI Step 1 guard SQL (run by lead outside sandbox)."""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid

import pytest
import pytest_asyncio

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def owned_computer(seed_workspace, patched_get_db_connection):
    """The seeded workspace, on a computer of its owner's."""
    computer_id = str(uuid.uuid4())
    async with patched_get_db_connection() as conn:
        await conn.execute(
            "INSERT INTO computers (computer_id, user_id, status) VALUES (%s, %s, 'running')",
            (computer_id, seed_workspace["user_id"]),
        )
        await conn.execute(
            "UPDATE workspaces SET computer_id = %s WHERE workspace_id = %s",
            (computer_id, seed_workspace["workspace_id"]),
        )
    return {**seed_workspace, "computer_id": computer_id}


async def _add_thread(conn, workspace_id: str, user_id: str, *, personal: bool = False) -> str:
    thread_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO conversation_threads
            (conversation_thread_id, workspace_id, user_id, current_status,
             has_personal_integration_data, thread_index)
        VALUES (%s, %s, %s, 'completed', %s,
                (SELECT COUNT(*) FROM conversation_threads WHERE workspace_id = %s))
        """,
        (thread_id, workspace_id, user_id, personal, workspace_id),
    )
    return thread_id


async def test_expire_in_place_preserves_attempted_at_and_row(
    owned_computer, patched_get_db_connection
):
    from src.dalton import computer_cli_guard

    computer_id = str(owned_computer["computer_id"])
    user_id = str(owned_computer["user_id"])
    digest_cur = hashlib.sha256(b"cur").digest()
    digest_prev = hashlib.sha256(b"prev").digest()
    now = dt.datetime.now(dt.UTC)
    attempted = now - dt.timedelta(minutes=3)

    async with patched_get_db_connection() as conn:
        await conn.execute(
            """
            INSERT INTO computer_cli_tokens
                (computer_id, user_id, token_sha256, expires_at,
                 prev_token_sha256, prev_expires_at, held_by, attempted_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, 'sbx-1', %s, %s)
            ON CONFLICT (computer_id) DO UPDATE
               SET token_sha256 = EXCLUDED.token_sha256,
                   expires_at = EXCLUDED.expires_at,
                   prev_token_sha256 = EXCLUDED.prev_token_sha256,
                   prev_expires_at = EXCLUDED.prev_expires_at,
                   held_by = EXCLUDED.held_by,
                   attempted_at = EXCLUDED.attempted_at,
                   updated_at = EXCLUDED.updated_at
            """,
            (
                computer_id,
                user_id,
                digest_cur,
                now + dt.timedelta(hours=1),
                digest_prev,
                now + dt.timedelta(minutes=30),
                attempted,
                now,
            ),
        )

    await computer_cli_guard.expire_in_place(computer_id)

    async with patched_get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT expires_at, updated_at, prev_token_sha256, prev_expires_at,
                       held_by, attempted_at
                FROM computer_cli_tokens WHERE computer_id = %s
                """,
                (computer_id,),
            )
            row = await cur.fetchone()
    assert row is not None
    assert row["expires_at"] == dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
    assert row["updated_at"] == dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
    assert row["prev_token_sha256"] is None
    assert row["prev_expires_at"] is None
    assert row["held_by"] is None
    assert row["attempted_at"] == attempted


async def test_expire_if_digest_only_expires_matching_slot(
    owned_computer, patched_get_db_connection
):
    from src.dalton import computer_cli_guard
    from src.server.database import computer_cli_tokens as cli_tokens_db

    computer_id = str(owned_computer["computer_id"])
    user_id = str(owned_computer["user_id"])
    digest_new = hashlib.sha256(b"new-owner-token").digest()
    digest_prev = hashlib.sha256(b"rotated-aborted-mint").digest()
    digest_other = hashlib.sha256(b"unrelated").digest()
    expiry = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)

    async with patched_get_db_connection() as conn:
        await conn.execute(
            """
            INSERT INTO computer_cli_tokens
                (computer_id, user_id, token_sha256, expires_at,
                 prev_token_sha256, prev_expires_at, held_by, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, 'sbx-1', NOW())
            ON CONFLICT (computer_id) DO UPDATE
               SET token_sha256 = EXCLUDED.token_sha256,
                   expires_at = EXCLUDED.expires_at,
                   prev_token_sha256 = EXCLUDED.prev_token_sha256,
                   prev_expires_at = EXCLUDED.prev_expires_at,
                   held_by = EXCLUDED.held_by
            """,
            (computer_id, user_id, digest_new, expiry, digest_prev, expiry),
        )

    # Non-matching digest must leave both slots untouched.
    await computer_cli_guard.expire_if_digest(computer_id, digest_other)
    row = await cli_tokens_db.current(computer_id)
    assert row.expires_at is not None and row.expires_at > dt.datetime.now(dt.UTC)
    assert row.held_by == "sbx-1"

    # Digest rotated into prev_token_sha256 clears ONLY prev_* and leaves current owner token intact.
    await computer_cli_guard.expire_if_digest(computer_id, digest_prev)
    async with patched_get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT expires_at, prev_token_sha256, prev_expires_at, held_by"
                " FROM computer_cli_tokens WHERE computer_id = %s",
                (computer_id,),
            )
            after_prev = await cur.fetchone()
    assert after_prev["expires_at"] > dt.datetime.now(dt.UTC)
    assert after_prev["held_by"] == "sbx-1"
    assert after_prev["prev_token_sha256"] is None
    assert after_prev["prev_expires_at"] is None

    # Matching current slot expires it in place.
    await computer_cli_guard.expire_if_digest(computer_id, digest_new)
    row_after = await cli_tokens_db.current(computer_id)
    assert row_after.expires_at == dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
    assert row_after.held_by is None


async def test_five_list_queries_execute_on_real_postgres(
    owned_computer, patched_get_db_connection
):
    from src.server.database import (
        agent_messages as agent_messages_db,
        automation as automation_db,
        automation_executions as automation_exec_db,
    )
    from src.server.database.conversation import threads_read

    user_id = str(owned_computer["user_id"])
    ws_id = str(owned_computer["workspace_id"])
    comp_id = str(owned_computer["computer_id"])
    dummy_tid = str(uuid.uuid4())

    async with patched_get_db_connection() as conn:
        plain = await _add_thread(conn, ws_id, user_id)
        await _add_thread(conn, ws_id, user_id, personal=True)
        await _add_thread(conn, ws_id, f"colleague-{uuid.uuid4().hex[:8]}")

    # One page of one: the private and the colleague's thread are gone from the count too.
    for rows, total in (
        await threads_read.get_workspace_threads(
            ws_id, viewer_user_id=user_id, for_computer_token=True, limit=1, offset=0
        ),
        await threads_read.get_threads_for_user(
            user_id, for_computer_token=True, limit=1, offset=0
        ),
    ):
        assert [str(row["conversation_thread_id"]) for row in rows] == [plain]
        assert total == 1
    await threads_read.get_side_chats(
        dummy_tid, ws_id, user_id, for_computer_token=True
    )
    await agent_messages_db.read_reached_bots(
        user_id, sender_thread_id=dummy_tid, workspace_id=None, for_computer_token=True
    )
    await agent_messages_db.read_reached_page(
        user_id,
        sender_thread_id=dummy_tid,
        started_by=None,
        workspace_id=None,
        limit=10,
        offset=0,
        for_computer_token=True,
    )
    await automation_db.list_automations(
        user_id, for_computer_token=True, limit=10, offset=0
    )
    await automation_exec_db.list_executions(
        user_id, for_computer_token=True, limit=10, offset=0
    )
    await automation_exec_db.list_executions(
        user_id, computer_id=comp_id, for_computer_token=True, limit=10, offset=0
    )


async def test_automation_pinned_to_private_thread_hidden_from_computer_token(
    owned_computer, patched_get_db_connection
):
    from src.server.database import automation as automation_db

    user_id = str(owned_computer["user_id"])
    ws_id = str(owned_computer["workspace_id"])
    comp_id = str(owned_computer["computer_id"])
    pinned_auto_id = str(uuid.uuid4())
    exec_auto_id = str(uuid.uuid4())
    priv_exec_id = str(uuid.uuid4())
    plain_exec_id = str(uuid.uuid4())

    async with patched_get_db_connection() as conn:
        plain_tid = await _add_thread(conn, ws_id, user_id, personal=False)
        priv_tid = await _add_thread(conn, ws_id, user_id, personal=True)
        await conn.execute(
            """
            INSERT INTO automations
                (automation_id, user_id, workspace_id, conversation_thread_id,
                 name, trigger_type, instruction, status, thread_strategy, file_name)
            VALUES (%s, %s, %s, %s, 'Pinned private', 'manual', 'run', 'active', 'continue', %s),
                   (%s, %s, %s, %s, 'Plain with private exec', 'manual', 'run', 'active', 'continue', %s)
            """,
            (
                pinned_auto_id, user_id, ws_id, priv_tid, f"pinned-{uuid.uuid4().hex[:8]}.json",
                exec_auto_id, user_id, ws_id, plain_tid, f"plain-{uuid.uuid4().hex[:8]}.json",
            ),
        )
        await conn.execute(
            """
            INSERT INTO automation_executions
                (automation_execution_id, automation_id, conversation_thread_id, status, scheduled_at, created_at)
            VALUES (%s, %s, %s, 'completed', NOW(), NOW() - INTERVAL '1 minute'),
                   (%s, %s, %s, 'completed', NOW(), NOW())
            """,
            (plain_exec_id, exec_auto_id, plain_tid, priv_exec_id, exec_auto_id, priv_tid),
        )

    # Computer token: pinned automation invisible in list & detail; last_execution skips private run.
    comp_rows, comp_total = await automation_db.list_automations(
        user_id, for_computer_token=True, limit=10, offset=0
    )
    assert [str(r["automation_id"]) for r in comp_rows] == [exec_auto_id]
    assert comp_total == 1
    assert str((comp_rows[0]["last_execution"] or {}).get("automation_execution_id")) == plain_exec_id
    assert await automation_db.get_automation(pinned_auto_id, user_id, computer_id=comp_id) is None
    comp_detail = await automation_db.get_automation(exec_auto_id, user_id, computer_id=comp_id)
    assert comp_detail is not None
    assert str((comp_detail["last_execution"] or {}).get("automation_execution_id")) == plain_exec_id

    # Web session: sees both automations and the newest (private-thread) last_execution.
    web_rows, web_total = await automation_db.list_automations(
        user_id, for_computer_token=False, limit=10, offset=0
    )
    assert web_total == 2
    assert {str(r["automation_id"]) for r in web_rows} == {pinned_auto_id, exec_auto_id}
    assert await automation_db.get_automation(pinned_auto_id, user_id) is not None
    web_detail = await automation_db.get_automation(exec_auto_id, user_id)
    assert web_detail is not None
    assert str((web_detail["last_execution"] or {}).get("automation_execution_id")) == priv_exec_id


async def test_computer_has_active_cross_user_run_detects_command_runs(
    owned_computer, patched_get_db_connection
):
    from src.dalton.colleague_outbound_guard import computer_has_active_cross_user_run

    owner_id = str(owned_computer["user_id"])
    ws_id = str(owned_computer["workspace_id"])
    comp_id = str(owned_computer["computer_id"])
    colleague_id = f"colleague-{uuid.uuid4().hex[:8]}"
    cmd_id = f"bg-{uuid.uuid4().hex[:12]}"

    async with patched_get_db_connection() as conn:
        thread_id = await _add_thread(conn, ws_id, colleague_id)
        await conn.execute(
            """
            INSERT INTO command_runs
                (command_id, conversation_thread_id, user_id, workspace_id, computer_id,
                 tool, log_path, job_ref, status, started_at, next_check_at)
            VALUES (%s, %s::uuid, %s, %s::uuid, %s::uuid,
                    'Bash', 'tmp/run.log', '{}'::jsonb, 'running', NOW(), NOW())
            """,
            (cmd_id, thread_id, colleague_id, ws_id, comp_id),
        )

    assert await computer_has_active_cross_user_run(comp_id, owner_id) is True
    assert await computer_has_active_cross_user_run(comp_id, colleague_id) is False


async def test_rollback_to_a_private_thread_refused_for_computer_token(
    owned_computer, patched_get_db_connection
):
    from fastapi import HTTPException

    from src.dalton.services.automation_recycle import rollback_task
    from src.server.database.automation import create_automation, update_automation
    from src.server.dependencies.principal import Principal

    user_id = str(owned_computer["user_id"])
    ws_id = str(owned_computer["workspace_id"])
    async with patched_get_db_connection() as conn:
        plain_tid = await _add_thread(conn, ws_id, user_id)
        priv_tid = await _add_thread(conn, ws_id, user_id, personal=True)
    auto = await create_automation(
        user_id=user_id,
        name="Moved off a private thread",
        trigger_type="cron",
        cron_expression="0 9 * * 1-5",
        instruction="run",
        workspace_id=ws_id,
        thread_strategy="continue",
        conversation_thread_id=priv_tid,
    )
    auto_id = str(auto["automation_id"])
    updated = await update_automation(auto_id, user_id, conversation_thread_id=plain_tid)
    target = {"expected_config_version": int(updated["config_version"]), "target_version": 1}

    computer = Principal(user_id, "computer", computer_id=str(owned_computer["computer_id"]))
    with pytest.raises(HTTPException) as refused:
        await rollback_task(computer, auto_id, **target)
    assert refused.value.status_code == 404
    assert (await rollback_task(Principal(user_id, "session"), auto_id, **target)).name == auto["name"]
