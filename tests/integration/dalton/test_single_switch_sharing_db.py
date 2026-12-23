"""DB-backed integration test for single-switch colleague sharing (`shared` column)."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.config import settings as app_settings
from src.dalton import sharing as dalton_sharing
from src.server.database.pool import get_db_connection

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.getenv("DATABASE_URL"),
        reason="Requires PostgreSQL DATABASE_URL (to be run by lead).",
    ),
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

    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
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
        assert (await dalton_sharing.require_workspace_access(ws_id, owner_id))["workspace_id"] == ws_id
        with pytest.raises(HTTPException) as exc_closed:
            await dalton_sharing.require_workspace_access(ws_id, colleague_id)
        assert exc_closed.value.status_code == 404

        # 2. Enable via shared=True
        saved_on = await dalton_sharing.upsert_workspace_sharing(
            ws_id, shared=True, updated_by=owner_id
        )
        assert saved_on["shared"] is True
        assert set(saved_on.keys()) == {"workspace_id", "shared", "updated_by", "updated_at"}
        assert (await dalton_sharing.require_workspace_access(ws_id, colleague_id))["workspace_id"] == ws_id
        with pytest.raises(HTTPException) as exc_ext:
            await dalton_sharing.require_workspace_access(ws_id, ext_id)
        assert exc_ext.value.status_code == 404

        # 3. Verify raw DB column
        async with get_db_connection() as conn:
            async with conn.cursor() as cur:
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

        async with get_db_connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT shared FROM dalton_workspace_sharing WHERE workspace_id = %s::uuid",
                    (ws_id,),
                )
                row2 = await cur.fetchone()
        assert row2 == (False,)
    finally:
        async with get_db_connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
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
