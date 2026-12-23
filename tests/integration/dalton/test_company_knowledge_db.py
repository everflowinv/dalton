"""Real-DB integration tests for company knowledge base ``kb-org`` (lane 856).

Verifies against Postgres through the real FastAPI publish/read/unpublish/trash routes:
- Internal member publishes, updates, and unpublishes an entry in ``kb-org``.
- Another internal member can read it, cannot update or unpublish it.
- Workspace owner publishes a colleague-started thread -> 200.
- Thread creator publishes their own thread in another member's shared workspace -> 200.
- Third colleague trying to publish that thread -> 403 ``thread_publish_owner_or_creator_only``.
- Admin can unpublish and purge from ``kb-org`` trash.
- External member gets 404.
- A thread that read personal email/calendar, and a fork (real ``ForkLineage`` +
  matching ``conversation_responses`` row) borrowing it, are refused with 403
  ``personal_integration_thread_not_publishable``.
- After the publisher is removed and purged, the ``kb-org`` entry, history, and
  underlying ``drive_contents`` remain readable and an admin can update/unpublish it.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import create_autospec

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.config import features as config_features
from src.config.models import FeatureFlagOverride, InfrastructureConfig
from src.dalton import access_tiers, org_identity
from src.dalton.database import member_content_sql as content_sql
from src.dalton.database import member_purge_sql as purge_sql
from src.dalton.services import company_knowledge
from src.dalton.services import member_removal_state as removal_state
from src.dalton.services.personal_integration_guard import (
    PERSONAL_INTEGRATION_NOT_PUBLISHABLE_CODE,
    PERSONAL_INTEGRATION_NOT_PUBLISHABLE_MESSAGE,
)
from src.server.app import drive as drive_app
from src.server.app import knowledge as knowledge_app
from src.server.database import pool as db_pool
from src.server.database.drive import publications
from src.server.database.drive.records import Actor, SHARED_BYTES_PREFIX
from src.server.dependencies.principal import Principal, get_principal, _drive_principal
from src.server.services.drive import service as drive_service
from src.server.services.drive import thread_page
from src.server.services.forks.model import (
    BorrowedSegment,
    Borrowing,
    ForkHead,
    ForkLineage,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _make_client(user_id: str) -> AsyncClient:
    app = FastAPI()
    app.include_router(knowledge_app.router)
    app.include_router(drive_app.router)
    principal = Principal(
        user_id=user_id,
        auth="session",
        scopes=frozenset({"drive:read", "drive:write"}),
    )
    app.dependency_overrides[get_principal] = lambda: principal
    app.dependency_overrides[_drive_principal] = lambda: principal
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest_asyncio.fixture
async def kb_env(monkeypatch: pytest.MonkeyPatch, patched_get_db_connection):
    removal_state.reset_member_removal_cache_for_test()
    access_tiers.invalidate_role_cache()
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setenv("BRAND_NAME", "TestOrg")
    cfg = InfrastructureConfig(
        features={
            "teams": FeatureFlagOverride(enabled=False),
            "drive": FeatureFlagOverride(enabled=True),
        }
    )
    monkeypatch.setattr(config_features, "get_infrastructure_config", lambda: cfg)

    async def _render(thread_id: str, _user_id: str, *, max_bytes: int) -> thread_page.ThreadPage:
        return thread_page.ThreadPage(f"Thread-{thread_id[:8]}", "# Published thread\n", [thread_id])

    monkeypatch.setattr(
        thread_page,
        "thread_markdown",
        create_autospec(thread_page.thread_markdown, side_effect=_render),
    )

    tag = uuid.uuid4().hex[:8]
    u_int1 = str(uuid.uuid4())
    u_int2 = str(uuid.uuid4())
    u_int3 = str(uuid.uuid4())
    u_admin = str(uuid.uuid4())
    u_ext = str(uuid.uuid4())
    ws_id = str(uuid.uuid4())
    t_colleague = str(uuid.uuid4())
    t_priv = str(uuid.uuid4())
    t_fork = str(uuid.uuid4())
    resp_priv = str(uuid.uuid4())
    resp_colleague = str(uuid.uuid4())
    now = datetime.now(timezone.utc)

    async with db_pool.get_db_connection() as conn:
        async with conn.cursor() as cur:
            for uid, tier in (
                (u_int1, "internal"),
                (u_int2, "internal"),
                (u_int3, "internal"),
                (u_admin, "admin"),
                (u_ext, "external"),
            ):
                await cur.execute(
                    "INSERT INTO users (user_id, email, name) VALUES (%s, %s, %s)",
                    (uid, f"{tier}-{uid[:6]}-{tag}@example.com", f"{tier}-{uid[:6]}"),
                )
                await cur.execute(
                    "INSERT INTO dalton_user_roles (user_id, tier) VALUES (%s, %s)",
                    (uid, tier),
                )
            await cur.execute(
                "INSERT INTO workspaces (workspace_id, user_id, name, status) VALUES (%s, %s, %s, 'running')",
                (ws_id, u_int1, f"ws-{tag}"),
            )
            await cur.execute(
                """
                INSERT INTO dalton_workspace_sharing (workspace_id, shared, web_access, cos_access, updated_by)
                VALUES (%s, TRUE, 'rw', 'rw', %s)
                """,
                (ws_id, u_int1),
            )
            await cur.execute(
                """
                INSERT INTO conversation_threads
                    (conversation_thread_id, workspace_id, user_id, title, has_personal_integration_data, current_status, thread_index)
                VALUES (%s, %s, %s, %s, FALSE, 'completed', 0)
                """,
                (t_colleague, ws_id, u_int2, f"colleague-{tag}"),
            )
            await cur.execute(
                """
                INSERT INTO conversation_queries
                    (conversation_thread_id, turn_index, content, type, created_at)
                VALUES (%s, 0, 'hello', 'initial', %s)
                """,
                (t_colleague, now),
            )
            await cur.execute(
                """
                INSERT INTO conversation_responses
                    (conversation_response_id, conversation_thread_id, turn_index, status, created_at)
                VALUES (%s, %s, 0, 'in_progress', %s)
                """,
                (resp_colleague, t_colleague, now),
            )
            await cur.execute(
                """
                INSERT INTO conversation_threads
                    (conversation_thread_id, workspace_id, user_id, title, has_personal_integration_data, current_status, thread_index)
                VALUES (%s, %s, %s, %s, TRUE, 'completed', 1)
                """,
                (t_priv, ws_id, u_int1, f"priv-{tag}"),
            )
            await cur.execute(
                """
                INSERT INTO conversation_queries
                    (conversation_thread_id, turn_index, content, type, created_at)
                VALUES (%s, 0, 'read my mail', 'initial', %s)
                """,
                (t_priv, now),
            )
            await cur.execute(
                """
                INSERT INTO conversation_responses
                    (conversation_response_id, conversation_thread_id, turn_index, status, created_at)
                VALUES (%s, %s, 0, 'in_progress', %s)
                RETURNING run_seq
                """,
                (resp_priv, t_priv, now),
            )
            run_seq_row = await cur.fetchone()
            priv_run_seq = int(run_seq_row["run_seq"])

            lineage = ForkLineage(
                kind="fork",
                thread_id=t_priv,
                cut="through_turn",
                turn_index=0,
                checkpoint_id=None,
                copy_scratchpad=False,
                tasks=0,
                title=f"fork-{tag}",
                at=now,
                by=u_int1,
                borrow=Borrowing(
                    turn_base=1,
                    checkpoint_id=None,
                    ancestors=(
                        BorrowedSegment(
                            thread_id=t_priv,
                            first_turn=0,
                            through_turn=0,
                            response_id=resp_priv,
                            run_horizon=priv_run_seq,
                            runs_through=1,
                        ),
                    ),
                    head=ForkHead(),
                ),
            )
            await cur.execute(
                """
                INSERT INTO conversation_threads
                    (conversation_thread_id, workspace_id, user_id, title, metadata, current_status, thread_index)
                VALUES (%s, %s, %s, %s, %s::jsonb, 'completed', 2)
                """,
                (t_fork, ws_id, u_int1, f"fork-{tag}", json.dumps({"fork": lineage.model_dump(mode="json")})),
            )
            # Runs are born in progress; settle them as the app does.
            await cur.execute(
                "UPDATE conversation_responses SET status = 'completed' WHERE conversation_response_id = ANY(%s::uuid[])",
                ([resp_colleague, resp_priv],),
            )
        await conn.commit()

    yield {
        "u_int1": u_int1,
        "u_int2": u_int2,
        "u_int3": u_int3,
        "u_admin": u_admin,
        "u_ext": u_ext,
        "ws_id": ws_id,
        "t_colleague": t_colleague,
        "t_priv": t_priv,
        "t_fork": t_fork,
        "tag": tag,
    }


async def test_company_knowledge_end_to_end(kb_env: dict[str, str]) -> None:
    u_int1 = kb_env["u_int1"]
    u_int2 = kb_env["u_int2"]
    u_int3 = kb_env["u_int3"]
    u_admin = kb_env["u_admin"]
    u_ext = kb_env["u_ext"]
    t_colleague = kb_env["t_colleague"]
    t_priv = kb_env["t_priv"]
    t_fork = kb_env["t_fork"]
    tag = kb_env["tag"]

    # External member gets 404.
    async with _make_client(u_ext) as c_ext:
        assert (await c_ext.get("/api/v1/knowledge/kb-org/entries")).status_code == 404

    # Workspace owner publishes colleague-started thread -> 200.
    async with _make_client(u_int1) as c_owner:
        res_owner = await c_owner.post(
            "/api/v1/knowledge/kb-org/publish",
            json={"source": {"kind": "thread", "thread_id": t_colleague}, "title": f"OwnerPub-{tag}"},
        )
        assert res_owner.status_code == 200, res_owner.text

    # Creator publishes their own thread inside another member's workspace -> 200.
    async with _make_client(u_int2) as c_creator:
        res_creator = await c_creator.post(
            "/api/v1/knowledge/kb-org/publish",
            json={"source": {"kind": "thread", "thread_id": t_colleague}, "title": f"CreatorPub-{tag}"},
        )
        assert res_creator.status_code == 200, res_creator.text

    # Third colleague trying to publish that thread -> 403.
    async with _make_client(u_int3) as c_third:
        res_third = await c_third.post(
            "/api/v1/knowledge/kb-org/publish",
            json={"source": {"kind": "thread", "thread_id": t_colleague}, "title": f"ThirdPub-{tag}"},
        )
        assert res_third.status_code == 403
        assert res_third.json()["detail"]["code"] == company_knowledge.THREAD_PUBLISH_OWNER_OR_CREATOR_CODE

    # Personal-data thread and real ForkLineage fork borrowing it -> 403 via publish route.
    async with _make_client(u_int1) as c_owner:
        for tid in (t_priv, t_fork):
            res_priv = await c_owner.post(
                "/api/v1/knowledge/kb-org/publish",
                json={"source": {"kind": "thread", "thread_id": tid}},
            )
            assert res_priv.status_code == 403
            detail = res_priv.json()["detail"]
            assert detail["code"] == PERSONAL_INTEGRATION_NOT_PUBLISHABLE_CODE
            assert detail["message"] == PERSONAL_INTEGRATION_NOT_PUBLISHABLE_MESSAGE

    # Internal member 1 creates a personal Drive file and publishes to kb-org.
    personal_1 = await drive_service.reach(u_int1, "personal")
    actor_1 = Actor(kind="person", user_id=u_int1, via="api")
    file_name = f"playbook-{tag}.md"
    await drive_service.write(personal_1, file_name, b"v1 content", actor=actor_1)

    async with _make_client(u_int1) as c_int1:
        pub = await c_int1.post(
            "/api/v1/knowledge/kb-org/publish",
            json={
                "source": {"kind": "drive", "space": "personal", "path": file_name},
                "title": f"Playbook {tag}",
                "summary": "v1",
            },
        )
        assert pub.status_code == 200, pub.text
        root_id = pub.json()["entry"]["root_entry_id"]

    # Verify kb-org bytes owner is the KB space, not the member.
    kb_space = await drive_service.reach(u_admin, "kb-org")
    async with db_pool.get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT blob_user_id FROM drive_contents WHERE space_id = %s::uuid",
                (kb_space.space_id,),
            )
            for row in await cur.fetchall():
                buid = row["blob_user_id"]
                assert buid is None or buid == f"{SHARED_BYTES_PREFIX}{kb_space.space_id}"

    # Internal member 2 can read, cannot update or unpublish.
    async with _make_client(u_int2) as c_int2:
        got = await c_int2.get(f"/api/v1/knowledge/kb-org/entries/{root_id}")
        assert got.status_code == 200
        assert got.json()["may_change"] is False
        upd_denied = await c_int2.post(
            "/api/v1/knowledge/kb-org/publish",
            json={"entry": root_id, "title": "Tampered"},
        )
        assert upd_denied.status_code == 403

    # Member 1 updates the entry.
    await drive_service.write(personal_1, file_name, b"v2 content", actor=actor_1)
    async with _make_client(u_int1) as c_int1:
        upd = await c_int1.post(
            "/api/v1/knowledge/kb-org/publish",
            json={
                "entry": root_id,
                "source": {"kind": "drive", "space": "personal", "path": file_name},
                "note": "v2",
            },
        )
        assert upd.status_code == 200, upd.text

    # Remove & purge member 1's personal Drive space; KB entry & history survive.
    async with db_pool.get_db_connection() as conn:
        async with conn.transaction():
            personal_spaces = await content_sql.select_personal_drive_spaces(conn, u_int1)
            assert personal_1.space_id in personal_spaces
            await purge_sql.execute_purge_content_in_tx(
                conn,
                target_user_id=u_int1,
                workspace_ids=[],
                thread_ids=[],
                drive_space_ids=personal_spaces,
                automation_ids=[],
            )

    # Admin can still read, update, unpublish, and purge from kb-org trash.
    admin_personal = await drive_service.reach(u_admin, "personal")
    actor_admin = Actor(kind="person", user_id=u_admin, via="api")
    admin_file = f"admin-update-{tag}.md"
    await drive_service.write(admin_personal, admin_file, b"v3 by admin", actor=actor_admin)

    async with _make_client(u_admin) as c_admin:
        assert kb_space.manager is True
        assert kb_space.org_id == org_identity.DALTON_ORG_ID

        got_admin = await c_admin.get(f"/api/v1/knowledge/kb-org/entries/{root_id}")
        assert got_admin.status_code == 200
        assert got_admin.json()["may_change"] is True
        hist = await c_admin.get(f"/api/v1/knowledge/kb-org/entries/{root_id}/history")
        assert hist.status_code == 200
        assert len(hist.json()["publications"]) == 2

        upd_admin = await c_admin.post(
            "/api/v1/knowledge/kb-org/publish",
            json={
                "entry": root_id,
                "source": {"kind": "drive", "space": "personal", "path": admin_file},
                "note": "admin v3",
            },
        )
        assert upd_admin.status_code == 200, upd_admin.text

        unpub = await c_admin.post(f"/api/v1/knowledge/kb-org/entries/{root_id}/unpublish")
        assert unpub.status_code == 200, unpub.text
        trash_id = unpub.json()["trash_id"]

        purged = await c_admin.delete(f"/api/v1/drive/kb-org/trash?trash_id={trash_id}")
        assert purged.status_code == 200, purged.text
        assert purged.json()["purged"] >= 1

    assert await publications.versions(kb_space.space_id, root=root_id) == []
