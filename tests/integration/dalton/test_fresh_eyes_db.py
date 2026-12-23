"""Real PostgreSQL integration tests for Dalton d094 (``dalton_fresh_eyes_runs``)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import uuid

from alembic import command
import psycopg
from psycopg.rows import dict_row
import pytest

from src.dalton.fresh_eyes import runner as fe_runner
from src.dalton.fresh_eyes import store as fe_store
from src.server.database import pool
from tests.integration.dalton._isolated_migration_db import async_isolated_dalton_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_d094_fresh_eyes_lifecycle_fences_recovery_retry_and_cascade(
    test_db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with async_isolated_dalton_db(
        test_db_uri, target_revision="d093", prefix="d094_fe"
    ) as (iso_dsn, dalton_cfg):
        await asyncio.to_thread(command.upgrade, dalton_cfg, "d094")

        owner = f"u-fe-{uuid.uuid4().hex[:8]}"
        ws_id = str(uuid.uuid4())
        thread_id = str(uuid.uuid4())
        resp_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc)

        with psycopg.connect(iso_dsn, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (user_id, email, name, created_at) VALUES (%s, %s, %s, %s)",
                    (owner, f"{owner}@example.com", "FE User", now),
                )
                cur.execute(
                    """
                    INSERT INTO workspaces (workspace_id, user_id, name, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (ws_id, owner, "FE Workspace", now, now),
                )
                cur.execute(
                    """
                    INSERT INTO conversation_threads
                        (conversation_thread_id, workspace_id, user_id, title, current_status, thread_index, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, 'completed', 0, %s, %s)
                    """,
                    (thread_id, ws_id, owner, "Parent Thread", now, now),
                )
                cur.execute(
                    """
                    INSERT INTO conversation_queries
                        (conversation_thread_id, turn_index, content, type, created_at)
                    VALUES (%s, 0, 'Original question', 'initial', %s)
                    """,
                    (thread_id, now),
                )
                cur.execute(
                    """
                    INSERT INTO conversation_responses
                        (conversation_response_id, conversation_thread_id, turn_index, status, created_at)
                    VALUES (%s, %s, 0, 'in_progress', %s)
                    """,
                    (resp_id, thread_id, now),
                )
            conn.commit()

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _iso_conn():
            async with await psycopg.AsyncConnection.connect(iso_dsn) as aconn:
                yield aconn

        async def _iso_session_conn():
            return await psycopg.AsyncConnection.connect(iso_dsn, autocommit=True)

        monkeypatch.setattr(pool, "get_db_connection", _iso_conn)
        monkeypatch.setattr(pool, "open_session_connection", _iso_session_conn)

        fid = str(uuid.uuid4())
        attempt_1 = str(uuid.uuid4())
        row = await fe_store.create_run(
            fresh_eyes_id=fid,
            parent_thread_id=thread_id,
            parent_response_id=resp_id,
            parent_turn_index=0,
            user_id=owner,
            question="Modified question",
            question_modified=True,
            model_name="model-a",
            reasoning_effort="medium",
            attempt_id=attempt_1,
        )
        assert row["status"] == "in_progress"
        assert row["current_attempt_id"] == attempt_1

        # While a separate session holds the advisory lock, pg_locks reports held
        # and crash recovery leaves the row in_progress without contending for the lock.
        holder = await pool.open_session_connection()
        try:
            assert await fe_store.try_acquire_session_lock(holder, fid) is True
            assert await fe_store.is_advisory_lock_held(fid) is True
            kept = await fe_runner.recover_if_orphaned(row)
            assert kept["status"] == "in_progress"
        finally:
            await fe_store.release_session_lock(holder, fid)
            await holder.close()

        assert await fe_store.is_advisory_lock_held(fid) is False

        # Crash recovery when advisory lock is free marks row interrupted.
        recovered = await fe_runner.recover_if_orphaned(row)
        assert recovered["status"] == "interrupted"

        # Stop on terminal row does nothing.
        assert await fe_store.request_cancel(fid, expected_attempt_id=attempt_1) is None

        # Retry in place swaps attempt_id and resets row to in_progress.
        attempt_2 = str(uuid.uuid4())
        retried = await fe_store.start_retry_attempt(
            fid, attempt_2, parent_thread_id=thread_id, user_id=owner
        )
        assert retried is not None
        assert retried["current_attempt_id"] == attempt_2
        assert retried["current_attempt_user_id"] == owner
        assert retried["status"] == "in_progress"
        assert retried["reply_text"] == ""

        # Stale attempt_1 CANNOT overwrite attempt_2.
        stale = await fe_store.finalize_attempt(
            fid,
            attempt_1,
            status="error",
            reply_text="stale",
            process_items=[],
            sources=[],
        )
        assert stale is None
        current = await fe_store.get_run(fid)
        assert current is not None and current["status"] == "in_progress"

        # Stop stamps cancel_requested_at on the active attempt.
        cancelled_intent = await fe_store.request_cancel(fid, expected_attempt_id=attempt_2)
        assert cancelled_intent is not None
        assert cancelled_intent["cancel_requested_at"] is not None
        assert await fe_store.is_cancel_requested(fid, attempt_2) is True

        # Database decides stop vs completed: when cancel_requested_at is set,
        # finalize_attempt(..., status='completed') persists and returns 'cancelled'.
        done = await fe_store.finalize_attempt(
            fid,
            attempt_2,
            status="completed",
            reply_text="Final answer",
            process_items=[],
            sources=[],
        )
        assert done is not None and done["status"] == "cancelled"

        with psycopg.connect(iso_dsn, autocommit=False, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                for aid in (attempt_1, attempt_2):
                    cur.execute(
                        """
                        INSERT INTO conversation_usages
                            (conversation_usage_id, conversation_response_id, user_id,
                             conversation_thread_id, workspace_id, msg_type, status,
                             token_usage, token_credits, infrastructure_credits,
                             total_credits, is_byok, credit_exempt, created_at)
                        VALUES (%s, %s, %s, %s, %s, 'agent', 'completed',
                                '{"between_turns":"fresh_eyes"}'::jsonb, 1.0, 0.0,
                                1.0, FALSE, FALSE, %s)
                        """,
                        (str(uuid.uuid4()), aid, owner, thread_id, ws_id, now),
                    )
                cur.execute(
                    """
                    SELECT DISTINCT conversation_response_id::text AS rid
                    FROM conversation_usages
                    WHERE conversation_response_id IN (%s, %s)
                    """,
                    (attempt_1, attempt_2),
                )
                rids = {r["rid"] for r in cur.fetchall()}
                assert rids == {attempt_1, attempt_2}

                # Deleting parent conversation_responses cascades to dalton_fresh_eyes_runs.
                cur.execute(
                    "DELETE FROM conversation_responses WHERE conversation_response_id = %s",
                    (resp_id,),
                )
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM dalton_fresh_eyes_runs WHERE fresh_eyes_id = %s",
                    (fid,),
                )
                assert cur.fetchone()["cnt"] == 0
            conn.commit()

        # Verify purge fence refuses create_run while personal_purge_in_progress is TRUE.
        from src.dalton.services.purge_fence import PersonalDataPurgeInProgressError

        with psycopg.connect(iso_dsn, autocommit=False) as conn:
            with conn.cursor() as cur:
                resp_id_2 = str(uuid.uuid4())
                cur.execute(
                    """
                    INSERT INTO conversation_queries
                        (conversation_thread_id, turn_index, content, type, created_at)
                    VALUES (%s, 1, 'Q2', 'follow_up', %s)
                    """,
                    (thread_id, now),
                )
                cur.execute(
                    """
                    INSERT INTO conversation_responses
                        (conversation_response_id, conversation_thread_id, turn_index, status, created_at)
                    VALUES (%s, %s, 1, 'in_progress', %s)
                    """,
                    (resp_id_2, thread_id, now),
                )
                cur.execute(
                    "UPDATE conversation_threads SET personal_purge_in_progress = TRUE WHERE conversation_thread_id = %s",
                    (thread_id,),
                )
            conn.commit()

        with pytest.raises(PersonalDataPurgeInProgressError):
            await fe_store.create_run(
                fresh_eyes_id=str(uuid.uuid4()),
                parent_thread_id=thread_id,
                parent_response_id=resp_id_2,
                parent_turn_index=1,
                user_id=owner,
                question="Q2",
                question_modified=False,
                model_name="model-a",
                reasoning_effort=None,
                attempt_id=str(uuid.uuid4()),
            )

        # Verify _cancel_and_drain_thread stamps cancel_requested_at and waits
        # until the fresh-eyes advisory lock is released before returning.
        from unittest.mock import create_autospec
        from src.dalton.fresh_eyes import stream as fe_stream
        from src.dalton.services import integration_data_purge as purge_mod

        with psycopg.connect(iso_dsn, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE conversation_threads SET personal_purge_in_progress = FALSE WHERE conversation_thread_id = %s",
                    (thread_id,),
                )
            conn.commit()

        fid_drain = str(uuid.uuid4())
        attempt_drain = str(uuid.uuid4())
        await fe_store.create_run(
            fresh_eyes_id=fid_drain,
            parent_thread_id=thread_id,
            parent_response_id=resp_id_2,
            parent_turn_index=1,
            user_id=owner,
            question="Q2",
            question_modified=False,
            model_name="model-a",
            reasoning_effort=None,
            attempt_id=attempt_drain,
        )
        publish_spy = create_autospec(fe_stream.publish_cancel, return_value=None)
        monkeypatch.setattr(purge_mod, "get_db_connection", _iso_conn)
        monkeypatch.setattr(fe_stream, "publish_cancel", publish_spy)

        holder = await pool.open_session_connection()
        try:
            assert await fe_store.try_acquire_session_lock(holder, fid_drain) is True
            with pytest.raises(TimeoutError):
                await purge_mod._cancel_and_drain_thread(
                    thread_id, min_turn=1, max_turn=1, timeout_s=0.15
                )
            publish_spy.assert_awaited_once_with(fid_drain, attempt_drain)
            assert await fe_store.is_cancel_requested(fid_drain, attempt_drain) is True
        finally:
            await fe_store.release_session_lock(holder, fid_drain)
            await holder.close()

        await purge_mod._cancel_and_drain_thread(
            thread_id, min_turn=1, max_turn=1, timeout_s=2.0
        )

        # Downgrade d094 -> d093 drops the table cleanly.
        await asyncio.to_thread(command.downgrade, dalton_cfg, "d093")
        with psycopg.connect(iso_dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass('public.dalton_fresh_eyes_runs')")
                assert cur.fetchone()[0] is None
