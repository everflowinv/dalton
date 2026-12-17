"""Real PostgreSQL: a member with no saved daily cap follows the team default (d079).

Run against a *_test database (TEST_DB_* or DALTON_TEST_PG_DSN), e.g.
  TEST_DB_NAME=lane469_test uv run pytest -m integration \
      tests/integration/dalton/test_budget_daily_cap_inherit_db.py -v
"""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import psycopg
import pytest
from alembic import command
from fastapi import HTTPException
from psycopg.rows import dict_row

import src.dalton.budget.gate as budget_gate
import src.dalton.budget.service as budget_service
import src.dalton.budget.team_defaults as team_defaults
from src.config.encryption import get_encryption_key
from tests.integration.dalton._isolated_migration_db import async_isolated_dalton_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _stored_row(get_conn, user_id: str) -> dict | None:
    async with get_conn() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT daily_cap_usd, default_task_cap_usd FROM dalton_budget_config WHERE user_id = %s",
                (user_id,),
            )
            return await cur.fetchone()


async def _effective_daily_cap(get_conn, user_id: str) -> Decimal:
    async with get_conn() as conn:
        cfg = await budget_service.resolve_user_budget_config(conn, user_id)
    return cfg["daily_cap_usd"]


async def test_member_without_daily_cap_follows_team_default_and_downgrade_fills_it(
    patched_get_db_connection,
    test_db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-budget-inherit-encryption-key-32b")
    get_conn = patched_get_db_connection
    inherits = f"inherit-{uuid.uuid4().hex[:8]}"
    pinned = f"pinned-{uuid.uuid4().hex[:8]}"
    admin = f"admin-{uuid.uuid4().hex[:8]}"

    try:
        await team_defaults.write_team_new_member_daily_cap(Decimal("40"), actor_user_id=admin)

        # Only the single-task cap is saved: the daily cap stays empty.
        await budget_service.save_budget_settings(inherits, default_task_cap_usd=Decimal("3"))
        row = await _stored_row(get_conn, inherits)
        assert row is not None
        assert row["daily_cap_usd"] is None
        assert Decimal(str(row["default_task_cap_usd"])) == Decimal("3")
        # Saving the cash fallback cap alone keeps it empty too.
        await budget_service.save_budget_settings(
            inherits, unattended_cash_daily_cap_usd=Decimal("1")
        )
        assert (await _stored_row(get_conn, inherits))["daily_cap_usd"] is None

        await budget_service.save_budget_settings(pinned, daily_cap_usd=Decimal("5"))
        # A later save of only the single-task cap leaves the daily cap at 5.
        await budget_service.save_budget_settings(pinned, default_task_cap_usd=Decimal("2"))
        row = await _stored_row(get_conn, pinned)
        assert Decimal(str(row["daily_cap_usd"])) == Decimal("5")
        assert Decimal(str(row["default_task_cap_usd"])) == Decimal("2")
        await budget_service.save_budget_settings(pinned, daily_cap_usd=Decimal("25"))
        # The cash fallback cap alone also leaves both other fields as saved.
        await budget_service.save_budget_settings(
            pinned, unattended_cash_daily_cap_usd=Decimal("1.5")
        )
        row = await _stored_row(get_conn, pinned)
        assert Decimal(str(row["daily_cap_usd"])) == Decimal("25")
        assert Decimal(str(row["default_task_cap_usd"])) == Decimal("2")

        assert await _effective_daily_cap(get_conn, inherits) == Decimal("40")
        assert await _effective_daily_cap(get_conn, pinned) == Decimal("25")

        # The admin changes the team default: only the inheriting member follows.
        await team_defaults.write_team_new_member_daily_cap(Decimal("55"), actor_user_id=admin)
        assert await _effective_daily_cap(get_conn, inherits) == Decimal("55")
        assert await _effective_daily_cap(get_conn, pinned) == Decimal("25")

        settings = await budget_service.get_budget_settings(inherits)
        assert settings["daily_cap_usd"] is None
        assert settings["team_default_daily_cap_usd"] == 55.0
        assert settings["configured"] is True

        # Clearing an existing personal daily cap writes NULL and follows team default again.
        cleared = await budget_service.save_budget_settings(pinned, daily_cap_usd=None)
        assert (await _stored_row(get_conn, pinned))["daily_cap_usd"] is None
        assert cleared["daily_cap_usd"] is None
        assert cleared["team_default_daily_cap_usd"] == 55.0
        assert cleared["configured"] is True
        assert await _effective_daily_cap(get_conn, pinned) == Decimal("55")

        await team_defaults.write_team_new_member_daily_cap(Decimal("65"), actor_user_id=admin)
        assert await _effective_daily_cap(get_conn, pinned) == Decimal("65")

        # Explicit $0 personal daily cap is rejected by the budget gate (HTTP 429).
        await budget_service.save_budget_settings(pinned, daily_cap_usd=Decimal("0"))
        assert Decimal(str((await _stored_row(get_conn, pinned))["daily_cap_usd"])) == Decimal("0")
        with pytest.raises(HTTPException) as zero_exc:
            await budget_gate.enforce_local_admission(pinned)
        assert zero_exc.value.status_code == 429
        assert zero_exc.value.detail["type"] == "dalton_daily_budget"

        # With neither personal value nor team/YAML default, admission fails closed (HTTP 429).
        await team_defaults.write_team_new_member_daily_cap(None, actor_user_id=admin)
        with monkeypatch.context() as mp:
            mp.setattr(
                budget_service.get_dalton_settings().budget,
                "default_daily_cap_usd",
                None,
                raising=False,
            )
            no_default_settings = await budget_service.get_budget_settings(inherits)
            assert no_default_settings["daily_cap_usd"] is None
            assert no_default_settings["team_default_daily_cap_usd"] is None
            assert no_default_settings["configured"] is False
            with pytest.raises(HTTPException) as unconf_exc:
                await budget_gate.enforce_local_admission(inherits)
            assert unconf_exc.value.status_code == 429
            assert unconf_exc.value.detail["type"] == "dalton_daily_budget"

        # Verify d079 -> d078 -> d079 downgrade fills empty caps with the team default in effect
        # and restores NOT NULL on an isolated DB (avoids crossing irreversible d082).
        async with async_isolated_dalton_db(
            test_db_uri, target_revision="d079", prefix="d079_mig"
        ) as (iso_dsn, iso_cfg):
            async with await psycopg.AsyncConnection.connect(iso_dsn, autocommit=False) as iso_conn:
                async with iso_conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO deployment_settings (name, value, updated_at)
                        VALUES (%s, pgp_sym_encrypt(%s, %s), NOW())
                        ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
                        """,
                        (
                            team_defaults.NEW_MEMBER_DAILY_CAP_SETTING_KEY,
                            "55",
                            get_encryption_key(),
                        ),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_budget_config (user_id, daily_cap_usd, default_task_cap_usd)
                        VALUES (%s, NULL, 3), (%s, 25, 2)
                        """,
                        (inherits, pinned),
                    )
                await iso_conn.commit()

            await asyncio.to_thread(command.downgrade, iso_cfg, "d078")
            async with await psycopg.AsyncConnection.connect(
                iso_dsn, autocommit=True, row_factory=dict_row
            ) as iso_conn:
                async with iso_conn.cursor() as cur:
                    await cur.execute(
                        "SELECT user_id, daily_cap_usd FROM dalton_budget_config WHERE user_id = ANY(%s)",
                        ([inherits, pinned],),
                    )
                    caps = {r["user_id"]: Decimal(str(r["daily_cap_usd"])) for r in await cur.fetchall()}
                    assert caps[inherits] == Decimal("55")
                    assert caps[pinned] == Decimal("25")
                    await cur.execute(
                        """
                        SELECT is_nullable FROM information_schema.columns
                        WHERE table_name = 'dalton_budget_config' AND column_name = 'daily_cap_usd'
                        """
                    )
                    assert (await cur.fetchone())["is_nullable"] == "NO"

            await asyncio.to_thread(command.upgrade, iso_cfg, "d079")
            async with await psycopg.AsyncConnection.connect(
                iso_dsn, autocommit=True, row_factory=dict_row
            ) as iso_conn:
                async with iso_conn.cursor() as cur:
                    await cur.execute(
                        """
                        SELECT is_nullable FROM information_schema.columns
                        WHERE table_name = 'dalton_budget_config' AND column_name = 'daily_cap_usd'
                        """
                    )
                    assert (await cur.fetchone())["is_nullable"] == "YES"
    finally:
        async with get_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM deployment_settings WHERE name = %s",
                    (team_defaults.NEW_MEMBER_DAILY_CAP_SETTING_KEY,),
                )
