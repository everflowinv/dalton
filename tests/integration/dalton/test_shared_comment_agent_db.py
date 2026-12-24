"""Real PostgreSQL tests for Round 5: agent replies on shared file comments.

Skipped when ``DALTON_TEST_PG_DSN`` is unset (run by Lead against a ``*_test`` DB).
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
import pytest

import src.server.app.setup  # noqa: F401
from src.dalton.fresh_eyes import store as fe_store
from src.dalton.monitors import shared_documents
from src.dalton.shared_comments import agent as comment_agent
from src.dalton.shared_comments import db as comments_db
from src.dalton.shared_comments.db import SharedCommentConflict
from src.server.database import artifacts as artifacts_db
from tests.integration.dalton.test_monitors_publish_verify_db import (  # noqa: F401
    _cleanup_test_rows,
    _vf,
    bind_db_pool,
    cleanup_dalton_tables,
    dalton_schema,
    migrated_monitor_dsn,
    pytestmark,
)


@pytest.fixture(autouse=True)
def _enable_multiuser_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")


async def _seed(dsn: str) -> tuple[str, str, str, str, str]:
    tag = uuid4().hex[:8]
    owner, mate, other = f"sca-owner-{tag}", f"sca-mate-{tag}", f"sca-other-{tag}"
    ws_id = str(uuid4())
    path = f"{tag}/index.html"
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        for uid, name in ((owner, "Owner"), (mate, "Mate"), (other, "Other")):
            await conn.execute(
                "INSERT INTO users (user_id, email, name) VALUES (%s, %s, %s)",
                (uid, f"{uid}@example.com", name),
            )
            await conn.execute(
                "INSERT INTO dalton_user_roles (user_id, tier) VALUES (%s, 'internal') ON CONFLICT DO NOTHING",
                (uid,),
            )
        await conn.execute(
            "INSERT INTO workspaces (workspace_id, user_id, name, status) VALUES (%s::uuid, %s, %s, 'running')",
            (ws_id, owner, f"sca {tag}"),
        )
    artifact_id = (await artifacts_db.ensure_artifact(ws_id, path)).artifact_id
    await shared_documents.commit_shared_document_publish_tx(
        artifact_id=artifact_id,
        workspace_owner_id=owner,
        doc_owner_id=owner,
        title="SCA Report",
        visibility="company",
        keep_updated=False,
        member_user_ids=[],
        files=[_vf(path, "<!doctype html><html><body>v1</body></html>")],
    )
    return owner, mate, other, ws_id, artifact_id


@pytest.mark.asyncio
async def test_concurrent_ask_agent_unique_active_and_request_key_replay(
    bind_db_pool: str,  # noqa: F811
) -> None:
    _owner, mate, other, _ws_id, artifact_id = await _seed(bind_db_pool)
    _doc, created, _tier = await comments_db.create_comment_tx(
        artifact_id=artifact_id,
        caller_id=mate,
        anchor={"kind": "text", "quote": "v1"},
        body="initial comment",
    )

    # Two concurrent ask_agent replies on the same comment: exactly one wins, other gets 409 conflict.
    results = await asyncio.gather(
        comments_db.add_message_tx(
            artifact_id=artifact_id,
            comment_id=created.comment_id,
            caller_id=mate,
            body="ask 1",
            asked_agent=True,
            agent_message_id=str(uuid4()),
            attempt_id=str(uuid4()),
            model_name="claude-sonnet-5-6-code",
        ),
        comments_db.add_message_tx(
            artifact_id=artifact_id,
            comment_id=created.comment_id,
            caller_id=other,
            body="ask 2",
            asked_agent=True,
            agent_message_id=str(uuid4()),
            attempt_id=str(uuid4()),
            model_name="claude-sonnet-5-6-code",
        ),
        return_exceptions=True,
    )
    ok = [r for r in results if not isinstance(r, BaseException)]
    errs = [r for r in results if isinstance(r, BaseException)]
    assert len(ok) == 1
    assert len(errs) == 1
    assert isinstance(errs[0], SharedCommentConflict)
    assert errs[0].code == "agent_run_in_progress"

    # Replaying request_key on create returns the original comment without duplicate agent rows.
    rk = str(uuid4())
    am1 = str(uuid4())
    _d1, c1, _t1 = await comments_db.create_comment_tx(
        artifact_id=artifact_id,
        caller_id=mate,
        anchor={"kind": "text", "quote": "rk"},
        body="rk ask",
        request_key=rk,
        asked_agent=True,
        agent_message_id=am1,
        attempt_id=str(uuid4()),
        model_name="gpt-5",
    )
    _d2, c2, _t2 = await comments_db.create_comment_tx(
        artifact_id=artifact_id,
        caller_id=mate,
        anchor={"kind": "text", "quote": "rk"},
        body="rk ask",
        request_key=rk,
        asked_agent=True,
        agent_message_id=str(uuid4()),
        attempt_id=str(uuid4()),
        model_name="gpt-5",
    )
    assert c1.comment_id == c2.comment_id
    assert len(c2.messages) == 2
    assert c2.messages[1].message_id == am1

    # Mismatched expected_version_seq raises file_version_changed before inserting.
    with pytest.raises(SharedCommentConflict) as exc_ver:
        await comments_db.create_comment_tx(
            artifact_id=artifact_id,
            caller_id=mate,
            anchor={"kind": "text", "quote": "stale"},
            body="stale ask",
            asked_agent=True,
            agent_message_id=str(uuid4()),
            attempt_id=str(uuid4()),
            model_name="gpt-5",
            expected_version_seq=999,
        )
    assert exc_ver.value.code == "file_version_changed"


@pytest.mark.asyncio
async def test_lock_recovery_count_live_claude_code_and_cancel_triggers(
    bind_db_pool: str,  # noqa: F811
) -> None:
    owner, mate, other, _ws_id, artifact_id = await _seed(bind_db_pool)
    am_mate = str(uuid4())
    att_mate = str(uuid4())
    am_other = str(uuid4())
    att_other = str(uuid4())

    lock_conn = await psycopg.AsyncConnection.connect(bind_db_pool, autocommit=True)
    try:
        assert await fe_store.try_acquire_session_lock(
            lock_conn, am_mate, namespace=fe_store.SHARED_COMMENT_LOCK_NAMESPACE
        )
        _doc, _c_mate, _tier = await comments_db.create_comment_tx(
            artifact_id=artifact_id,
            caller_id=mate,
            anchor={"kind": "text", "quote": "cc"},
            body="check with cc",
            asked_agent=True,
            agent_message_id=am_mate,
            attempt_id=att_mate,
            model_name="claude-sonnet-5-6-code",
        )
        _doc2, _c_other, _tier2 = await comments_db.create_comment_tx(
            artifact_id=artifact_id,
            caller_id=other,
            anchor={"kind": "text", "quote": "keep"},
            body="other member ask",
            asked_agent=True,
            agent_message_id=am_other,
            attempt_id=att_other,
            model_name="gpt-5",
        )
        # Advisory lock held -> counted in count_live_claude_code_runs and NOT recovered.
        assert await fe_store.count_live_claude_code_runs(mate) >= 1
        assert await comment_agent.count_active_member_comment_runs(mate) == 1
        assert await comment_agent.count_active_member_comment_runs(owner) == 2
        kept = await comment_agent.recover_orphaned_comment_run(am_mate, att_mate)
        assert kept is None or kept.get("status") == "in_progress"

        # Narrowing company -> members=[other] cancels mate in the SAME tx and leaves other untouched.
        cancelled: list[tuple[str, str]] = []
        await shared_documents.update_shared_document_settings_tx(
            _doc.doc_id,
            artifact_id=artifact_id,
            owner_user_id=owner,
            caller_id=owner,
            visibility="members",
            member_user_ids=[other],
            cancelled_runs=cancelled,
        )
        assert (am_mate, att_mate) in cancelled
        assert (am_other, att_other) not in cancelled
        assert await comment_agent.comment_agent_store.is_cancel_requested(am_mate, att_mate) is True
        assert await comment_agent.comment_agent_store.is_cancel_requested(am_other, att_other) is False

        # Removing owner cancels remaining active comment run on owner's file.
        assert await comment_agent.cancel_member_comment_runs(owner) >= 1
        assert await comment_agent.comment_agent_store.is_cancel_requested(am_other, att_other) is True
        # No process holds other's run, so it is closed at once; mate's is still live.
        assert await comment_agent.count_active_member_comment_runs(owner) == 1

        await fe_store.release_session_lock(
            lock_conn, am_mate, namespace=fe_store.SHARED_COMMENT_LOCK_NAMESPACE
        )
    finally:
        await lock_conn.close()

    # Create a third orphaned run (no lock held) -> recovery marks interrupted.
    am2 = str(uuid4())
    att2 = str(uuid4())
    _d2, _c2, _t2 = await comments_db.create_comment_tx(
        artifact_id=artifact_id,
        caller_id=other,
        anchor={"kind": "text", "quote": "orphan"},
        body="orphan q",
        asked_agent=True,
        agent_message_id=am2,
        attempt_id=att2,
        model_name="gpt-5",
    )
    recovered = await comment_agent.recover_orphaned_comment_run(am2, att2)
    assert recovered is not None
    assert recovered["status"] == "interrupted"

    async with await psycopg.AsyncConnection.connect(
        bind_db_pool, autocommit=True, row_factory=dict_row
    ) as conn:
        row = await (
            await conn.execute(
                "SELECT run_status, run_error FROM dalton_shared_file_comment_messages WHERE message_id = %s::uuid",
                (am2,),
            )
        ).fetchone()
    assert row is not None and row["run_status"] == "interrupted"
