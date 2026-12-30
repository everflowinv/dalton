"""DB-backed integration test for single-switch colleague sharing (`shared` column)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi import HTTPException
from psycopg.rows import tuple_row

from src.config import settings as app_settings
from src.dalton import sharing as dalton_sharing
from src.server.database import pool as db_pool

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("patched_get_db_connection"),
]


@pytest.mark.asyncio
async def test_single_switch_sharing_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify real Postgres `shared` reads, writes and revocation."""
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setenv("DALTON_CAP_COLLEAGUE_SHARING", "1")

    owner_id = f"test-owner-{uuid4().hex[:8]}"
    colleague_id = f"test-col-{uuid4().hex[:8]}"
    ext_id = f"test-ext-{uuid4().hex[:8]}"
    ws_id = str(uuid4())

    async with db_pool.get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=tuple_row) as cur:
                for uid, tier in (
                    (owner_id, "internal"),
                    (colleague_id, "internal"),
                    (ext_id, "external"),
                ):
                    await cur.execute(
                        "INSERT INTO users (user_id, email, name) VALUES (%s, %s, %s)",
                        (uid, f"{uid}@dalton.test", uid),
                    )
                    await cur.execute(
                        "INSERT INTO dalton_user_roles (user_id, tier) VALUES (%s, %s)",
                        (uid, tier),
                    )
                await cur.execute(
                    """
                    INSERT INTO workspaces (workspace_id, user_id, name, status, config)
                    VALUES (%s::uuid, %s, %s, 'running', '{}'::jsonb)
                    """,
                    (ws_id, owner_id, "Single Switch WS"),
                )

    try:
        # 1. Default (no row) -> shared=False, non-owner gets 404, owner passes
        s0 = await dalton_sharing.get_workspace_sharing(ws_id)
        assert s0["shared"] is False
        assert str((await dalton_sharing.require_workspace_access(ws_id, owner_id))["workspace_id"]) == ws_id
        with pytest.raises(HTTPException) as exc_closed:
            await dalton_sharing.require_workspace_access(ws_id, colleague_id)
        assert exc_closed.value.status_code == 404

        # 2. Enable via shared=True
        saved_on = await dalton_sharing.upsert_workspace_sharing(
            ws_id, shared=True, updated_by=owner_id
        )
        assert saved_on["shared"] is True
        assert set(saved_on.keys()) == {"workspace_id", "shared", "updated_by", "updated_at"}
        assert str((await dalton_sharing.require_workspace_access(ws_id, colleague_id))["workspace_id"]) == ws_id
        with pytest.raises(HTTPException) as exc_ext:
            await dalton_sharing.require_workspace_access(ws_id, ext_id)
        assert exc_ext.value.status_code == 404

        # 3. Verify raw DB column
        async with db_pool.get_db_connection() as conn:
            async with conn.cursor(row_factory=tuple_row) as cur:
                await cur.execute(
                    "SELECT shared FROM dalton_workspace_sharing WHERE workspace_id = %s::uuid",
                    (ws_id,),
                )
                row = await cur.fetchone()
        assert row == (True,)

        # 4. Revoke via shared=False -> colleague immediately gets 404
        saved_off = await dalton_sharing.upsert_workspace_sharing(
            ws_id, shared=False, updated_by=owner_id
        )
        assert saved_off["shared"] is False
        assert set(saved_off.keys()) == {"workspace_id", "shared", "updated_by", "updated_at"}
        with pytest.raises(HTTPException) as exc_revoked:
            await dalton_sharing.require_workspace_access(ws_id, colleague_id)
        assert exc_revoked.value.status_code == 404

        async with db_pool.get_db_connection() as conn:
            async with conn.cursor(row_factory=tuple_row) as cur:
                await cur.execute(
                    "SELECT shared FROM dalton_workspace_sharing WHERE workspace_id = %s::uuid",
                    (ws_id,),
                )
                row2 = await cur.fetchone()
        assert row2 == (False,)
    finally:
        async with db_pool.get_db_connection() as conn:
            async with conn.transaction():
                async with conn.cursor(row_factory=tuple_row) as cur:
                    await cur.execute("DELETE FROM dalton_workspace_sharing WHERE workspace_id = %s::uuid", (ws_id,))
                    await cur.execute("DELETE FROM workspaces WHERE workspace_id = %s::uuid", (ws_id,))
                    await cur.execute(
                        "DELETE FROM dalton_user_roles WHERE user_id = ANY(%s::text[])",
                        ([owner_id, colleague_id, ext_id],),
                    )
                    await cur.execute(
                        "DELETE FROM users WHERE user_id = ANY(%s::text[])",
                        ([owner_id, colleague_id, ext_id],),
                    )


@pytest.mark.asyncio
async def test_own_computer_move_revokes_sharing_and_blocks_colleague_surfaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Moving a shared docker workspace to ssh via real move commit hides it from
    colleagues and admins across all sharing surfaces, keeps thread replay live,
    and requires the owner to re-enable sharing after moving back to docker."""
    from src.dalton import share_redaction, sharing_hooks
    from src.dalton.app import router as dalton_router
    from src.dalton.database import coverage_units as cu_db
    from src.server.database import computer as computer_db
    from src.server.database import workspace as ws_db
    from src.server.database.workspace_move import (
        advance_workspace_move,
        commit_workspace_move,
        finish_workspace_move,
        stage_workspace_move,
    )
    from src.server.app.threads import sharing as threads_sharing
    from src.server.models.conversation import SharePermissions, ThreadShareRequest
    from src.server.services.workspace_move import claim_workspace_move

    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setenv("DALTON_CAP_COLLEAGUE_SHARING", "1")

    owner_id = f"test-own-owner-{uuid4().hex[:8]}"
    colleague_id = f"test-own-col-{uuid4().hex[:8]}"
    admin_id = f"test-own-adm-{uuid4().hex[:8]}"
    thread_id = str(uuid4())
    share_token = f"tok-{uuid4().hex[:16]}"
    docker_comp_id = ""
    ssh_comp_id = ""
    ws_id = ""

    async with db_pool.get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=tuple_row) as cur:
                for uid, tier in (
                    (owner_id, "internal"),
                    (colleague_id, "internal"),
                    (admin_id, "admin"),
                ):
                    await cur.execute(
                        "INSERT INTO users (user_id, email, name) VALUES (%s, %s, %s)",
                        (uid, f"{uid}@example.test", uid),
                    )
                    await cur.execute(
                        "INSERT INTO dalton_user_roles (user_id, tier) VALUES (%s, %s)",
                        (uid, tier),
                    )

    try:
        docker_comp = await computer_db.create_computer(
            owner_id,
            kind="docker",
            name="Cloud",
            is_primary=True,
            status="running",
            provider_ref=f"own-docker-{uuid4().hex[:8]}",
        )
        ssh_comp = await computer_db.create_computer(
            owner_id,
            kind="ssh",
            name="Laptop",
            is_primary=False,
            status="running",
            provider_ref=f"own-ssh-{uuid4().hex[:8]}",
        )
        docker_comp_id = str(docker_comp["computer_id"])
        ssh_comp_id = str(ssh_comp["computer_id"])

        ws = await ws_db.create_workspace_on_computer(
            owner_id, "Research Alpha", docker_comp_id
        )
        assert ws is not None
        ws_id = str(ws["workspace_id"])

        await dalton_sharing.upsert_workspace_sharing(
            ws_id, shared=True, updated_by=owner_id
        )
        async with db_pool.get_db_connection() as conn:
            async with conn.transaction():
                async with conn.cursor(row_factory=tuple_row) as cur:
                    await cur.execute(
                        """
                        INSERT INTO conversation_threads (
                            conversation_thread_id, workspace_id, user_id, title, thread_index, current_status,
                            is_shared, share_token, share_permissions
                        )
                        VALUES (
                            %s::uuid, %s::uuid, %s, 'Shared Thread', 0, 'completed',
                            TRUE, %s, '{"audience": "organization", "allow_files": true, "allow_download": true}'::jsonb
                        )
                        """,
                        (thread_id, ws_id, owner_id, share_token),
                    )

        # Baseline on docker: colleague and admin can reach the shared workspace.
        assert str((await dalton_sharing.require_workspace_access(ws_id, colleague_id))["workspace_id"]) == ws_id
        assert str((await dalton_sharing.require_workspace_access(ws_id, admin_id))["workspace_id"]) == ws_id
        assert await cu_db.can_write_bound_unit_workspace(
            await ws_db.get_workspace(ws_id), admin_id, is_pm=True
        ) is True

        thread_row = {
            "workspace_id": ws_id,
            "user_id": owner_id,
            "share_permissions": {
                "audience": "organization", "allow_files": True, "allow_download": True,
            },
        }
        eff_docker = await share_redaction.resolve_effective_share_permissions(
            thread_row, await ws_db.get_workspace(ws_id)
        )
        assert eff_docker.allow_files is True
        assert eff_docker.allow_download is True

        async def _run_move(target_id: str) -> None:
            move = await claim_workspace_move(
                workspace_id=ws_id,
                user_id=owner_id,
                target_computer_id=target_id,
            )
            mid = str(move["move_id"])
            runner_id = str(move["runner_id"])
            source_folder = str(move.get("source_folder") or "Research Alpha")
            assert await advance_workspace_move(mid, runner_id, "backing_up") is not None
            assert await stage_workspace_move(
                mid, runner_id, source_folder=source_folder, leftovers_path=None
            ) is not None
            assert await commit_workspace_move(mid, runner_id) is not None
            assert await finish_workspace_move(mid, runner_id, "done") is not None

        # Move docker -> ssh through the real commit path.
        await _run_move(ssh_comp_id)

        async with db_pool.get_db_connection() as conn:
            async with conn.cursor(row_factory=tuple_row) as cur:
                await cur.execute(
                    "SELECT shared FROM dalton_workspace_sharing WHERE workspace_id = %s::uuid",
                    (ws_id,),
                )
                assert await cur.fetchone() == (False,)
                await cur.execute(
                    """
                    SELECT is_shared, share_permissions
                    FROM conversation_threads
                    WHERE conversation_thread_id = %s::uuid
                    """,
                    (thread_id,),
                )
                is_shared_flag, perms = await cur.fetchone()
                assert is_shared_flag is True
                assert perms["allow_files"] is False
                assert perms["allow_download"] is False

        # Colleague and admin are blocked across all surfaces while on ssh.
        for viewer in (colleague_id, admin_id):
            with pytest.raises(HTTPException) as exc:
                await dalton_sharing.require_workspace_access(ws_id, viewer)
            assert exc.value.status_code == 404
            team = await dalton_sharing.list_team_workspaces(viewer)
            assert all(
                w["workspace_id"] != ws_id
                for m in team
                for w in m.get("workspaces", [])
            )
            with pytest.raises(HTTPException) as exc_sw:
                await dalton_router.get_workspace_sharing_endpoint(ws_id, user_id=viewer)
            assert exc_sw.value.status_code == 404

        vis_sql, _ = sharing_hooks.visible_thread_workspace_sql("w", "%s")
        async with db_pool.get_db_connection() as conn:
            async with conn.cursor(row_factory=tuple_row) as cur:
                await cur.execute(
                    f"""
                    SELECT t.conversation_thread_id::text
                    FROM conversation_threads t
                    JOIN workspaces w ON w.workspace_id = t.workspace_id
                    WHERE t.conversation_thread_id = %s::uuid {vis_sql}
                    """,
                    (thread_id, colleague_id),
                )
                assert await cur.fetchone() is None

        ssh_ws = await ws_db.get_workspace(ws_id)
        assert await cu_db.can_write_bound_unit_workspace(ssh_ws, admin_id, is_pm=True) is False
        assert await cu_db.can_write_bound_unit_workspaces_batch(
            [ssh_ws], admin_id, is_pm=True
        ) == {ws_id: False}

        eff_ssh = await share_redaction.resolve_effective_share_permissions(
            thread_row, ssh_ws
        )
        assert eff_ssh.allow_files is False
        assert eff_ssh.allow_download is False

        owner_sw = await dalton_router.get_workspace_sharing_endpoint(ws_id, user_id=owner_id)
        assert owner_sw["shared"] is False
        assert owner_sw["can_edit"] is False
        assert owner_sw["disabled_reason"] == dalton_sharing.OWN_COMPUTER_SHARING_REASON

        # Requests that read the workspace before the move leave nothing to open later.
        late = await dalton_sharing.upsert_workspace_sharing(
            ws_id, shared=True, updated_by=owner_id
        )
        assert late["shared"] is False
        answer = await threads_sharing.update_thread_share(
            thread_id,
            ThreadShareRequest(
                is_shared=True,
                permissions=SharePermissions(
                    audience="organization", allow_files=True, allow_download=True
                ),
            ),
            x_user_id=owner_id,
        )
        assert answer.permissions.allow_files is False
        assert answer.permissions.allow_download is False

        # Move back ssh -> docker: stays hidden until owner turns sharing back on.
        await _run_move(docker_comp_id)
        for viewer in (colleague_id, admin_id):
            with pytest.raises(HTTPException) as exc_back:
                await dalton_sharing.require_workspace_access(ws_id, viewer)
            assert exc_back.value.status_code == 404
        moved_back = await threads_sharing.get_thread_by_id(thread_id)
        eff_back = await share_redaction.resolve_effective_share_permissions(
            moved_back, await ws_db.get_workspace(ws_id)
        )
        assert eff_back.allow_files is False
        assert eff_back.allow_download is False

        await dalton_sharing.upsert_workspace_sharing(
            ws_id, shared=True, updated_by=owner_id
        )
        assert str((await dalton_sharing.require_workspace_access(ws_id, colleague_id))["workspace_id"]) == ws_id
    finally:
        async with db_pool.get_db_connection() as conn:
            async with conn.transaction():
                async with conn.cursor(row_factory=tuple_row) as cur:
                    if ws_id:
                        await cur.execute("DELETE FROM workspace_moves WHERE workspace_id = %s::uuid", (ws_id,))
                        await cur.execute("DELETE FROM conversation_threads WHERE workspace_id = %s::uuid", (ws_id,))
                        await cur.execute("DELETE FROM dalton_workspace_sharing WHERE workspace_id = %s::uuid", (ws_id,))
                        await cur.execute("DELETE FROM workspaces WHERE workspace_id = %s::uuid", (ws_id,))
                    for cid in (docker_comp_id, ssh_comp_id):
                        if cid:
                            await cur.execute("DELETE FROM computers WHERE computer_id = %s::uuid", (cid,))
                    await cur.execute(
                        "DELETE FROM dalton_user_roles WHERE user_id = ANY(%s::text[])",
                        ([owner_id, colleague_id, admin_id],),
                    )
                    await cur.execute(
                        "DELETE FROM users WHERE user_id = ANY(%s::text[])",
                        ([owner_id, colleague_id, admin_id],),
                    )
