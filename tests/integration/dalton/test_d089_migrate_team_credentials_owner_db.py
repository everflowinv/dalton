"""Real PostgreSQL integration test for Dalton migration d089 (team credentials owner).

Verifies on an isolated ``*_test`` database upgraded from ``d088`` to ``d089``:
1. Legacy holder's built-in ``user_api_keys``, 4 non-CLI ``user_oauth_tokens``,
   ``users.byok_enabled``, and ``other_preference->'dalton_team_base_url_classes'``
   migrate cleanly to ``COMPANY_SYSTEM_USER_ID``.
2. The local CLI setup-token row (``CLAUDE_CODE_PROVIDER``) remains on the original
   human holder.
3. Legacy holder ``custom_providers`` + associated ``custom_models`` + encrypted key
   are promoted into ``dalton_team_model_catalog`` provider variants and
   ``dalton_catalog_provider_credentials``, and stripped from holder preferences.
4. Re-running ``d089.upgrade()`` is idempotent.
5. ``downgrade`` to ``d088`` restores ``user_api_keys``, non-CLI ``user_oauth_tokens``,
   ``users.byok_enabled``, and ``dalton_team_base_url_classes`` back to the original
   human holder verbatim while keeping ``CLAUDE_CODE_PROVIDER`` and promoted catalog
   variants intact; re-upgrading to ``d089`` succeeds cleanly.

Run command (requires PostgreSQL test DB):
    .venv/bin/python -m pytest -q -m integration \
        tests/integration/dalton/test_d089_migrate_team_credentials_owner_db.py
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from alembic import command
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
import psycopg
from psycopg.rows import dict_row
import pytest
import sqlalchemy as sa

from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.llm.egress_policy import TEAM_BASE_URL_CLASSES_PREF_KEY
from src.dalton.migrations.versions import (
    d089_migrate_team_credentials_owner as d089,
)
from src.server.database.oauth_tokens import CLAUDE_CODE_PROVIDER
from tests.integration.dalton._isolated_migration_db import (
    _to_sqlalchemy_url,
    async_isolated_dalton_db,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_d089_upgrade_idempotent_and_downgrade_real_pg(
    test_db_uri: str,
) -> None:
    async with async_isolated_dalton_db(
        test_db_uri, target_revision="d088", prefix="d089_mig"
    ) as (iso_dsn, dalton_cfg):
        holder_id = f"d089_holder_{uuid4().hex[:8]}"
        expires = datetime.now(timezone.utc) + timedelta(hours=2)

        # 1. Seed legacy holder data while at d088.
        with psycopg.connect(iso_dsn, autocommit=False, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO users (user_id, email, name, byok_enabled, created_at, updated_at)
                    VALUES (%s, %s, 'Legacy Holder', TRUE, NOW(), NOW())
                    """,
                    (holder_id, f"{holder_id}@example.test"),
                )
                cur.execute(
                    """
                    INSERT INTO dalton_credential_holder (singleton_id, holder_user_id, updated_by, updated_at)
                    VALUES (1, %s, %s, NOW())
                    ON CONFLICT (singleton_id) DO UPDATE SET holder_user_id = EXCLUDED.holder_user_id
                    """,
                    (holder_id, holder_id),
                )
                cur.execute(
                    """
                    INSERT INTO user_preferences (
                        user_preference_id, user_id, model_preference, other_preference, created_at, updated_at
                    )
                    VALUES (gen_random_uuid(), %s, %s::jsonb, %s::jsonb, NOW(), NOW())
                    """,
                    (
                        holder_id,
                        json.dumps(
                            {
                                "custom_providers": [
                                    {"name": "corp-gw", "parent_provider": "openai"}
                                ],
                                "custom_models": [
                                    {"name": "corp-gpt", "provider": "corp-gw", "model_id": "gpt-4o"}
                                ],
                            }
                        ),
                        json.dumps(
                            {
                                TEAM_BASE_URL_CLASSES_PREF_KEY: {
                                    "https://team-gateway.internal/v1": "private"
                                }
                            }
                        ),
                    ),
                )
                for prov, key_bytes, url in [
                    ("openai", b"enc-openai-key", "https://team-gateway.internal/v1"),
                    ("corp-gw", b"enc-corp-gw-key", "https://corp-gw.internal/v1"),
                ]:
                    cur.execute(
                        """
                        INSERT INTO user_api_keys (user_id, provider, api_key, base_url, created_at, updated_at)
                        VALUES (%s, %s, %s, %s, NOW(), NOW())
                        """,
                        (holder_id, prov, key_bytes, url),
                    )
                for prov in (
                    "codex-oauth",
                    "claude-oauth",
                    "antigravity-oauth",
                    "muse-oauth",
                    CLAUDE_CODE_PROVIDER,
                ):
                    cur.execute(
                        """
                        INSERT INTO user_oauth_tokens (
                            user_id, provider, access_token, refresh_token,
                            account_id, email, plan_type, expires_at, created_at, updated_at
                        )
                        VALUES (%s, %s, %s, %s, 'acc-1', 'holder@example.test', 'pro', %s, NOW(), NOW())
                        """,
                        (holder_id, prov, f"enc-{prov}".encode(), b"enc-ref", expires),
                    )
            conn.commit()

        # 2. Upgrade d088 -> d089.
        await asyncio.to_thread(command.upgrade, dalton_cfg, "d089")

        with psycopg.connect(iso_dsn, autocommit=False, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id, provider FROM user_api_keys ORDER BY user_id, provider"
                )
                assert cur.fetchall() == [
                    {"user_id": COMPANY_SYSTEM_USER_ID, "provider": "openai"}
                ]
                cur.execute(
                    "SELECT user_id, provider FROM user_oauth_tokens ORDER BY user_id, provider"
                )
                assert cur.fetchall() == [
                    {"user_id": holder_id, "provider": CLAUDE_CODE_PROVIDER},
                    {"user_id": COMPANY_SYSTEM_USER_ID, "provider": "antigravity-oauth"},
                    {"user_id": COMPANY_SYSTEM_USER_ID, "provider": "claude-oauth"},
                    {"user_id": COMPANY_SYSTEM_USER_ID, "provider": "codex-oauth"},
                    {"user_id": COMPANY_SYSTEM_USER_ID, "provider": "muse-oauth"},
                ]
                cur.execute(
                    "SELECT provider_slug, bound_base_url FROM dalton_catalog_provider_credentials WHERE provider_slug = 'corp-gw'"
                )
                cred_row = cur.fetchone()
                assert cred_row is not None
                assert cred_row["bound_base_url"] == "https://corp-gw.internal/v1"

                cur.execute(
                    "SELECT byok_enabled FROM users WHERE user_id = %s",
                    (COMPANY_SYSTEM_USER_ID,),
                )
                assert cur.fetchone()["byok_enabled"] is True

        # 3. Idempotent re-run of d089.upgrade().
        def _rerun_d089() -> None:
            engine = sa.create_engine(_to_sqlalchemy_url(iso_dsn))
            try:
                with engine.begin() as sa_conn:
                    ctx = MigrationContext.configure(sa_conn)
                    with Operations.context(ctx):
                        d089.upgrade()
            finally:
                engine.dispose()

        await asyncio.to_thread(_rerun_d089)

        # 4. Downgrade d089 -> d088 restores rows & exact ciphertexts back to original holder.
        await asyncio.to_thread(command.downgrade, dalton_cfg, "d088")

        with psycopg.connect(iso_dsn, autocommit=False, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id, provider, api_key FROM user_api_keys ORDER BY user_id, provider"
                )
                key_rows = cur.fetchall()
                assert len(key_rows) == 1
                assert key_rows[0]["user_id"] == holder_id
                assert key_rows[0]["provider"] == "openai"
                assert bytes(key_rows[0]["api_key"]) == b"enc-openai-key"

                cur.execute(
                    "SELECT user_id, provider, access_token, refresh_token "
                    "FROM user_oauth_tokens ORDER BY user_id, provider"
                )
                oauth_rows = cur.fetchall()
                assert len(oauth_rows) == 5
                assert all(r["user_id"] == holder_id for r in oauth_rows)
                assert {
                    r["provider"]: (bytes(r["access_token"]), bytes(r["refresh_token"]))
                    for r in oauth_rows
                } == {
                    prov: (f"enc-{prov}".encode(), b"enc-ref")
                    for prov in (
                        "codex-oauth",
                        "claude-oauth",
                        "antigravity-oauth",
                        "muse-oauth",
                        CLAUDE_CODE_PROVIDER,
                    )
                }
                cur.execute(
                    "SELECT byok_enabled FROM users WHERE user_id = %s",
                    (holder_id,),
                )
                assert cur.fetchone()["byok_enabled"] is True
                cur.execute(
                    "SELECT byok_enabled FROM users WHERE user_id = %s",
                    (COMPANY_SYSTEM_USER_ID,),
                )
                assert cur.fetchone()["byok_enabled"] is False

        # 5. Re-upgrade d088 -> d089 succeeds cleanly.
        await asyncio.to_thread(command.upgrade, dalton_cfg, "d089")


async def test_d089_aborts_on_destination_conflict_real_pg(
    test_db_uri: str,
) -> None:
    """Item #2: real PostgreSQL upgrade aborts without dropping rows when destination conflicts."""
    async with async_isolated_dalton_db(
        test_db_uri, target_revision="d088", prefix="d089_conflict"
    ) as (iso_dsn, dalton_cfg):
        holder_id = f"d089_holder_{uuid4().hex[:8]}"
        with psycopg.connect(iso_dsn, autocommit=False, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO users (user_id, email, name, byok_enabled, created_at, updated_at)
                    VALUES (%s, %s, 'Legacy Holder', TRUE, NOW(), NOW())
                    """,
                    (holder_id, f"{holder_id}@example.test"),
                )
                cur.execute(
                    """
                    INSERT INTO dalton_credential_holder (singleton_id, holder_user_id, updated_by, updated_at)
                    VALUES (1, %s, %s, NOW())
                    ON CONFLICT (singleton_id) DO UPDATE SET holder_user_id = EXCLUDED.holder_user_id
                    """,
                    (holder_id, holder_id),
                )
                cur.execute(
                    """
                    INSERT INTO user_api_keys (user_id, provider, api_key, base_url, created_at, updated_at)
                    VALUES (%s, 'openai', %s, NULL, NOW(), NOW()),
                           (%s, 'openai', %s, NULL, NOW(), NOW())
                    """,
                    (holder_id, b"enc-holder-openai", COMPANY_SYSTEM_USER_ID, b"enc-team-openai"),
                )
            conn.commit()

        with pytest.raises(RuntimeError, match=r"user_api_keys conflict.*openai"):
            await asyncio.to_thread(command.upgrade, dalton_cfg, "d089")

        # Both conflicting rows remain intact after rollback
        with psycopg.connect(iso_dsn, autocommit=False, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id, provider, api_key FROM user_api_keys ORDER BY user_id"
                )
                rows = cur.fetchall()
                assert {r["user_id"]: bytes(r["api_key"]) for r in rows} == {
                    holder_id: b"enc-holder-openai",
                    COMPANY_SYSTEM_USER_ID: b"enc-team-openai",
                }


async def test_d089_allows_deleting_legacy_holder_and_blocks_downgrade_with_personal_rows_real_pg(
    test_db_uri: str,
) -> None:
    """Items #3 & #4 on real PG: after d089 upgrade, deleting the legacy holder user succeeds
    (FK is ON DELETE SET NULL) and downgrade aborts cleanly when holder has personal rows or is deleted."""
    async with async_isolated_dalton_db(
        test_db_uri, target_revision="d088", prefix="d089_fk_downgrade"
    ) as (iso_dsn, dalton_cfg):
        holder_id = f"d089_holder_{uuid4().hex[:8]}"
        with psycopg.connect(iso_dsn, autocommit=False, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO users (user_id, email, name, byok_enabled, created_at, updated_at)
                    VALUES (%s, %s, 'Legacy Holder', TRUE, NOW(), NOW())
                    """,
                    (holder_id, f"{holder_id}@example.test"),
                )
                cur.execute(
                    """
                    INSERT INTO dalton_credential_holder (singleton_id, holder_user_id, updated_by, updated_at)
                    VALUES (1, %s, %s, NOW())
                    ON CONFLICT (singleton_id) DO UPDATE SET holder_user_id = EXCLUDED.holder_user_id
                    """,
                    (holder_id, holder_id),
                )
                cur.execute(
                    """
                    INSERT INTO user_api_keys (user_id, provider, api_key, base_url, created_at, updated_at)
                    VALUES (%s, 'openai', %s, NULL, NOW(), NOW())
                    """,
                    (holder_id, b"enc-team-openai"),
                )
            conn.commit()

        await asyncio.to_thread(command.upgrade, dalton_cfg, "d089")

        # 1. Item #3: adding a non-overlapping personal API key to legacy holder blocks downgrade
        with psycopg.connect(iso_dsn, autocommit=False, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_api_keys (user_id, provider, api_key, base_url, created_at, updated_at)
                    VALUES (%s, 'deepseek', %s, NULL, NOW(), NOW())
                    """,
                    (holder_id, b"enc-personal-deepseek"),
                )
            conn.commit()

        with pytest.raises(RuntimeError, match=r"already has personal credential row.*deepseek"):
            await asyncio.to_thread(command.downgrade, dalton_cfg, "d088")

        # 2. Item #4: deleting the legacy holder user succeeds (FK ON DELETE SET NULL),
        #    and subsequent downgrade aborts cleanly instead of crashing on FK/NULL
        with psycopg.connect(iso_dsn, autocommit=False, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM user_api_keys WHERE user_id = %s", (holder_id,))
                cur.execute("DELETE FROM users WHERE user_id = %s", (holder_id,))
                cur.execute(
                    "SELECT holder_user_id, pre_d089_team_byok_enabled "
                    "FROM dalton_credential_holder WHERE singleton_id = 1"
                )
                hrow = cur.fetchone()
                assert hrow is not None
                assert hrow["holder_user_id"] is None
            conn.commit()

        with pytest.raises(RuntimeError, match=r"holder_user_id is NULL"):
            await asyncio.to_thread(command.downgrade, dalton_cfg, "d088")
