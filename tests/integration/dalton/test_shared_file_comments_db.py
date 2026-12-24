"""Real PostgreSQL checks for shared file comments (d096).

Skipped when ``DALTON_TEST_PG_DSN`` is unset (run by Lead against a ``*_test`` DB).
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
import pytest

import src.server.app.setup  # noqa: F401  (loads the app before the comment routes, as the server does)
from src.dalton.database import member_purge_sql as purge_sql
from src.dalton.monitors import shared_documents
from src.dalton.shared_comments import db as comments_db
from src.dalton.shared_comments.db import SharedCommentConflict, SharedCommentNotFound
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


async def _seed_shared_html(dsn: str) -> tuple[str, str, str, str, str, str]:
    tag = uuid4().hex[:8]
    owner, mate, other = f"sfc-owner-{tag}", f"sfc-mate-{tag}", f"sfc-other-{tag}"
    ws_id = str(uuid4())
    path = f"{tag}/index.html"
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        for uid, name in ((owner, "Owner Name"), (mate, "Mate Name"), (other, "Other Name")):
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
            (ws_id, owner, f"sfc {tag}"),
        )
    artifact_id = (await artifacts_db.ensure_artifact(ws_id, path)).artifact_id
    await shared_documents.commit_shared_document_publish_tx(
        artifact_id=artifact_id,
        workspace_owner_id=owner,
        doc_owner_id=owner,
        title="SFC Report",
        visibility="company",
        keep_updated=False,
        member_user_ids=[],
        files=[_vf(path, "<!doctype html><html><body>v1</body></html>")],
    )
    return owner, mate, other, ws_id, artifact_id, path


@pytest.mark.asyncio
async def test_concurrent_creates_unique_numbers_and_request_key_idempotency(
    bind_db_pool: str,  # noqa: F811
) -> None:
    _owner, mate, other, _ws_id, artifact_id, path = await _seed_shared_html(bind_db_pool)

    # Two users create comments concurrently -> distinct sequential numbers 1 and 2
    (_d1, c1, _t1), (_d2, c2, _t2) = await asyncio.gather(
        comments_db.create_comment_tx(
            artifact_id=artifact_id,
            caller_id=mate,
            anchor={"kind": "text", "quote": "a"},
            body="from mate",
        ),
        comments_db.create_comment_tx(
            artifact_id=artifact_id,
            caller_id=other,
            anchor={"kind": "text", "quote": "b"},
            body="from other",
        ),
    )
    assert sorted([c1.number, c2.number]) == [1, 2]
    assert c1.path == path
    assert c1.file_sha256 is not None and len(c1.file_sha256) == 64

    # request_key replay returns original comment without inserting duplicate
    rk = str(uuid4())
    _d3, first, _t3 = await comments_db.create_comment_tx(
        artifact_id=artifact_id,
        caller_id=mate,
        anchor={"kind": "text", "quote": "rk"},
        body="idempotent",
        request_key=rk,
    )
    _d4, replay, _t4 = await comments_db.create_comment_tx(
        artifact_id=artifact_id,
        caller_id=mate,
        anchor={"kind": "text", "quote": "rk"},
        body="idempotent",
        request_key=rk,
    )
    assert replay.comment_id == first.comment_id
    assert len(replay.messages) == 1

    # Reusing the same request_key on another comment raises conflict
    with pytest.raises(SharedCommentConflict) as exc:
        await comments_db.add_message_tx(
            artifact_id=artifact_id,
            comment_id=c1.comment_id,
            caller_id=mate,
            body="wrong reuse",
            request_key=rk,
        )
    assert exc.value.code == "request_key_conflict"


@pytest.mark.asyncio
async def test_resolve_reply_reopens_cross_artifact_404_and_member_purge_names(
    bind_db_pool: str,  # noqa: F811
) -> None:
    owner, mate, other, ws_id, artifact_id, _path = await _seed_shared_html(bind_db_pool)
    other_path = f"other-{uuid4().hex[:6]}.html"
    other_art = (await artifacts_db.ensure_artifact(ws_id, other_path)).artifact_id
    await shared_documents.commit_shared_document_publish_tx(
        artifact_id=other_art,
        workspace_owner_id=owner,
        doc_owner_id=owner,
        title="Other",
        visibility="company",
        keep_updated=False,
        member_user_ids=[],
        files=[_vf(other_path, "<html>other</html>")],
    )

    _doc, created, _tier = await comments_db.create_comment_tx(
        artifact_id=artifact_id,
        caller_id=mate,
        anchor={"kind": "text", "quote": "rev"},
        body="question",
    )
    # Cross-artifact lookup fails as NotFound
    with pytest.raises(SharedCommentNotFound):
        await comments_db.update_status_tx(
            artifact_id=other_art,
            comment_id=created.comment_id,
            caller_id=owner,
            status="resolved",
            check_resolve=lambda _d, _c, _t: None,
        )

    # Resolve -> reply automatically reopens
    _doc, resolved, _tier = await comments_db.update_status_tx(
        artifact_id=artifact_id,
        comment_id=created.comment_id,
        caller_id=mate,
        status="resolved",
        check_resolve=lambda _d, _c, _t: None,
    )
    assert resolved.status == "resolved"
    assert resolved.resolved_at is not None

    _doc, reopened, _tier = await comments_db.add_message_tx(
        artifact_id=artifact_id,
        comment_id=created.comment_id,
        caller_id=other,
        body="follow up",
    )
    assert reopened.status == "open"
    assert reopened.resolved_at is None
    assert len(reopened.messages) == 2

    # Open comment count batch query
    counts = await comments_db.count_open_comments_by_artifact([artifact_id, other_art])
    assert counts == {artifact_id: 1}

    # Member purge clears name snapshots while preserving comments and bodies
    async with await psycopg.AsyncConnection.connect(bind_db_pool) as conn:
        async with conn.transaction():
            await purge_sql.execute_purge_db_in_tx(conn, target_user_id=mate)
    async with await psycopg.AsyncConnection.connect(bind_db_pool, autocommit=True, row_factory=dict_row) as conn:
        c_row = await (
            await conn.execute(
                "SELECT created_by_name, created_by_user_id FROM dalton_shared_file_comments WHERE comment_id = %s::uuid",
                (created.comment_id,),
            )
        ).fetchone()
        m_rows = await (
            await conn.execute(
                "SELECT written_by_user_id, written_by_name, body FROM dalton_shared_file_comment_messages WHERE comment_id = %s::uuid ORDER BY seq",
                (created.comment_id,),
            )
        ).fetchall()
    assert c_row["created_by_user_id"] == mate
    assert c_row["created_by_name"] is None
    assert m_rows[0]["written_by_user_id"] == mate
    assert m_rows[0]["written_by_name"] is None
    assert m_rows[0]["body"] == "question"
    assert m_rows[1]["written_by_user_id"] == other
    assert m_rows[1]["written_by_name"] == "Other Name"
