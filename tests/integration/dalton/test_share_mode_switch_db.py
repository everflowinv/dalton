"""Real PostgreSQL checks for switching a file between a regular share and a dashboard.

Skipped when ``DALTON_TEST_PG_DSN`` is unset (run by Lead against a ``*_test`` DB).
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from fastapi import HTTPException
import psycopg
from psycopg.rows import dict_row
import pytest

from src.dalton.monitors import db as monitor_db
from src.dalton.monitors import shared_documents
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


async def _rows(dsn: str, artifact_id: str) -> dict[str, Any]:
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
        doc = await (await conn.execute(
            "SELECT * FROM dalton_shared_documents WHERE artifact_id = %s::uuid", (artifact_id,)
        )).fetchone()
        mon = await (await conn.execute(
            "SELECT * FROM dalton_monitors WHERE artifact_id = %s::uuid", (artifact_id,)
        )).fetchone()
        link = await (await conn.execute(
            "SELECT latest_seq FROM share_links WHERE artifact_id = %s::uuid", (artifact_id,)
        )).fetchone()
        members = await (await conn.execute(
            """
            SELECT 'doc' AS side, m.user_id FROM dalton_shared_document_members m
              JOIN dalton_shared_documents d USING (doc_id) WHERE d.artifact_id = %s::uuid
            UNION ALL
            SELECT 'mon', m.user_id FROM dalton_monitor_members m
              JOIN dalton_monitors d USING (monitor_id) WHERE d.artifact_id = %s::uuid
            """,
            (artifact_id, artifact_id),
        )).fetchall()
    return {"doc": doc, "mon": mon, "seq": link["latest_seq"], "members": {(m["side"], m["user_id"]) for m in members}}


@pytest.mark.asyncio
async def test_switching_back_and_forth_keeps_version_scope_members_and_slug(bind_db_pool: str) -> None:  # noqa: F811
    tag = uuid4().hex[:8]
    owner, mate = f"switch-owner-{tag}", f"switch-mate-{tag}"
    ws_id = str(uuid4())
    path = f"{tag}/index.html"
    artifact_id = ""
    try:
        async with await psycopg.AsyncConnection.connect(bind_db_pool, autocommit=True) as conn:
            for uid in (owner, mate):
                await conn.execute(
                    "INSERT INTO users (user_id, email, name) VALUES (%s, %s, %s)", (uid, f"{uid}@example.com", uid)
                )
                await conn.execute(
                    "INSERT INTO dalton_user_roles (user_id, tier) VALUES (%s, 'internal') ON CONFLICT DO NOTHING", (uid,)
                )
            await conn.execute(
                "INSERT INTO workspaces (workspace_id, user_id, name, status) VALUES (%s::uuid, %s, %s, 'running')",
                (ws_id, owner, f"switch {tag}"),
            )
        artifact_id = (await artifacts_db.ensure_artifact(ws_id, path)).artifact_id
        first, _ = await shared_documents.commit_shared_document_publish_tx(
            artifact_id=artifact_id, workspace_owner_id=owner, doc_owner_id=owner, title="Report",
            visibility="members", keep_updated=True, member_user_ids=[mate], files=[_vf(path, "<html>v1</html>")],
        )
        before = await _rows(bind_db_pool, artifact_id)

        async def switch(as_monitor: bool, slug: str | None = None) -> dict[str, Any]:
            await shared_documents.switch_share_mode_tx(
                artifact_id=artifact_id, workspace_owner_id=owner, caller_id=owner, as_monitor=as_monitor, new_slug=slug,
            )
            return await _rows(bind_db_pool, artifact_id)

        board = await switch(True, f"switch-{tag}")
        assert board["doc"] is None
        assert board["mon"]["visibility"] == "members"
        assert board["mon"]["keep_updated"] is True
        assert max(board["mon"]["published_seq"], board["mon"]["last_verified_seq"]) == first.published_seq
        assert board["members"] == {("mon", mate)}
        assert board["seq"] == before["seq"]

        with pytest.raises(HTTPException) as refused:
            await shared_documents.commit_shared_document_publish_tx(
                artifact_id=artifact_id, workspace_owner_id=owner, doc_owner_id=owner, title="Report",
                visibility="own", keep_updated=False, member_user_ids=[], files=[_vf(path, "<html>v2</html>")],
            )
        assert refused.value.status_code == 409
        assert (await _rows(bind_db_pool, artifact_id))["seq"] == before["seq"]

        shared = await switch(False)
        assert shared["doc"]["visibility"] == "members"
        assert shared["doc"]["keep_updated"] is True
        assert shared["doc"]["published_seq"] == first.published_seq
        assert shared["members"] == {("doc", mate)}
        assert shared["mon"]["visibility"] == "own"
        assert shared["mon"]["keep_updated"] is False

        with pytest.raises(HTTPException) as refused:
            await monitor_db.stage_monitor_candidate_version_tx(
                artifact_id=artifact_id, workspace_owner_id=owner, files=[_vf(path, "<html>v2</html>")],
                title="Report", monitor_id=str(shared["mon"]["monitor_id"]), visibility="own",
            )
        assert refused.value.status_code == 409

        again = await switch(True)
        assert again["mon"]["slug"] == f"switch-{tag}"
        revisions = [
            before["doc"]["acl_revision"], board["mon"]["acl_revision"],
            shared["doc"]["acl_revision"], again["mon"]["acl_revision"],
        ]
        assert revisions == sorted(set(revisions))
    finally:
        async with await psycopg.AsyncConnection.connect(bind_db_pool, autocommit=True) as conn:
            await conn.execute("DELETE FROM dalton_monitors WHERE artifact_id::text = %s", (artifact_id,))
            await conn.execute("DELETE FROM share_links WHERE artifact_id::text = %s", (artifact_id,))
            await conn.execute("DELETE FROM workspaces WHERE workspace_id = %s::uuid", (ws_id,))
        await _cleanup_test_rows(bind_db_pool, user_ids=[owner, mate])
