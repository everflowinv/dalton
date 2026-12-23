"""Real PostgreSQL integration test for Dalton migration d093 (``dalton_workspace_sharing.shared``).

Uses an isolated ``*_test`` database upgraded from ``d092`` to ``d093`` and downgraded back
to ``d092``, following the same pattern as ``test_d082_drop_legacy_weixin_migration_db.py``.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import create_autospec, patch
import uuid

from alembic import command
import psycopg
from psycopg.rows import dict_row
import pytest

from src.dalton import settings as dalton_settings
from src.dalton import sharing as dalton_sharing
from src.server.database.home_workspace import (
    HOME_STAND_IN_KEY,
    get_home_stand_in_id,
    get_home_workspace_id,
)
from tests.integration.dalton._isolated_migration_db import async_isolated_dalton_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_d093_upgrade_backfill_switch_and_downgrade(
    test_db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with async_isolated_dalton_db(
        test_db_uri, target_revision="d092", prefix="d093_mig"
    ) as (iso_dsn, dalton_cfg):
        owner = f"u-d093-{uuid.uuid4().hex[:8]}"
        ws_normal_rw = str(uuid.uuid4())
        ws_normal_ro = str(uuid.uuid4())
        ws_normal_hidden = str(uuid.uuid4())
        ws_home = get_home_workspace_id(owner)
        ws_stand_in = get_home_stand_in_id(owner)
        ws_former_home = str(uuid.uuid4())
        ws_unbound = str(uuid.uuid4())
        ws_alias_home = str(uuid.uuid4())
        all_ws = [
            ws_normal_rw,
            ws_normal_ro,
            ws_normal_hidden,
            ws_home,
            ws_stand_in,
            ws_former_home,
            ws_unbound,
            ws_alias_home,
        ]

        monkeypatch.setenv("DALTON_HOME_WORKSPACE_ALIASES", f"{owner}:{ws_alias_home}")
        dalton_settings.get_home_workspace_aliases.cache_clear()
        try:
            with psycopg.connect(iso_dsn, autocommit=False, row_factory=dict_row) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO users (user_id, email, name) VALUES (%s, %s, %s)",
                        (owner, f"{owner}@example.com", "D093 Test"),
                    )
                    for wid, status, cfg in [
                        (ws_normal_rw, "stopped", "{}"),
                        (ws_normal_ro, "stopped", "{}"),
                        (ws_normal_hidden, "stopped", "{}"),
                        (ws_home, "stopped", "{}"),
                        (ws_stand_in, "stopped", f'{{"{HOME_STAND_IN_KEY}": true}}'),
                        (ws_former_home, "stopped", '{"former_home": true}'),
                        (ws_unbound, "unbound", "{}"),
                        (ws_alias_home, "stopped", "{}"),
                    ]:
                        cur.execute(
                            """
                            INSERT INTO workspaces (workspace_id, user_id, name, status, config)
                            VALUES (%s::uuid, %s, %s, %s, %s::jsonb)
                            """,
                            (wid, owner, f"ws-{wid[:6]}", status, cfg),
                        )
                    for wid, web_access in [
                        (ws_normal_rw, "rw"),
                        (ws_normal_ro, "ro"),
                        (ws_normal_hidden, "hidden"),
                        (ws_home, "rw"),
                        (ws_stand_in, "rw"),
                        (ws_former_home, "rw"),
                        (ws_unbound, "rw"),
                        (ws_alias_home, "rw"),
                    ]:
                        cur.execute(
                            """
                            INSERT INTO dalton_workspace_sharing (workspace_id, cos_access, web_access)
                            VALUES (%s::uuid, 'ro', %s)
                            """,
                            (wid, web_access),
                        )
                conn.commit()

            # Upgrade d092 -> d093
            await asyncio.to_thread(command.upgrade, dalton_cfg, "d093")

            with psycopg.connect(iso_dsn, autocommit=True, row_factory=dict_row) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT workspace_id::text AS workspace_id, shared
                        FROM dalton_workspace_sharing
                        WHERE workspace_id = ANY(%s::uuid[])
                        """,
                        (all_ws,),
                    )
                    got = {r["workspace_id"]: r["shared"] for r in cur.fetchall()}

            assert got[ws_normal_rw] is True
            assert got[ws_normal_ro] is False
            assert got[ws_normal_hidden] is False
            assert got[ws_home] is False
            assert got[ws_stand_in] is False
            assert got[ws_former_home] is False
            assert got[ws_unbound] is False
            assert got[ws_alias_home] is False

            # Switch sharing via upsert_workspace_sharing against the isolated DB
            @asynccontextmanager
            async def _iso_conn(conn=None):
                if conn is not None:
                    yield conn
                    return
                async with await psycopg.AsyncConnection.connect(iso_dsn) as aconn:
                    yield aconn

            with patch.object(
                dalton_sharing,
                "get_db_connection",
                create_autospec(dalton_sharing.get_db_connection, side_effect=_iso_conn),
            ):
                await dalton_sharing.upsert_workspace_sharing(
                    ws_normal_ro, shared=True, updated_by=owner
                )
                await dalton_sharing.upsert_workspace_sharing(
                    ws_normal_rw, shared=False, updated_by=owner
                )

            with psycopg.connect(iso_dsn, autocommit=True, row_factory=dict_row) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT workspace_id::text AS workspace_id, shared
                        FROM dalton_workspace_sharing
                        WHERE workspace_id = ANY(%s::uuid[])
                        """,
                        ([ws_normal_ro, ws_normal_rw],),
                    )
                    updated = {r["workspace_id"]: r["shared"] for r in cur.fetchall()}
            assert updated[ws_normal_ro] is True
            assert updated[ws_normal_rw] is False

            # d095 drops the old level columns and its downgrade restores them from ``shared``
            def _levels() -> dict[str, dict[str, object]]:
                with psycopg.connect(iso_dsn, autocommit=True, row_factory=dict_row) as conn:
                    rows = conn.execute(
                        "SELECT * FROM dalton_workspace_sharing WHERE workspace_id = ANY(%s::uuid[])",
                        ([ws_normal_ro, ws_normal_rw],),
                    ).fetchall()
                return {str(r["workspace_id"]): r for r in rows}

            await asyncio.to_thread(command.upgrade, dalton_cfg, "d095")
            dropped = _levels()
            assert not {"web_access", "cos_access"} & set(dropped[ws_normal_ro])
            assert (dropped[ws_normal_ro]["shared"], dropped[ws_normal_rw]["shared"]) == (True, False)
            await asyncio.to_thread(command.downgrade, dalton_cfg, "d093")
            restored = _levels()
            assert restored[ws_normal_ro]["web_access"] == "rw"
            assert restored[ws_normal_rw]["web_access"] == "hidden"

            # Downgrade d093 -> d092 drops the column cleanly
            await asyncio.to_thread(command.downgrade, dalton_cfg, "d092")
            with psycopg.connect(iso_dsn, autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT EXISTS (
                            SELECT 1 FROM information_schema.columns
                            WHERE table_name = 'dalton_workspace_sharing'
                              AND column_name = 'shared'
                        )
                        """
                    )
                    assert cur.fetchone()[0] is False
        finally:
            dalton_settings.get_home_workspace_aliases.cache_clear()
