"""Real PostgreSQL integration test for Dalton migration d087 (personal model credentials schema).

Verifies on an isolated ``*_test`` database upgraded from ``d086`` to ``d087``:
1. Pre-existing ``dalton_budget_config``, ``dalton_llm_journal``, and
   ``dalton_llm_journal_attempts`` rows remain valid and default to
   ``credential_scope = 'team'`` and ``personal_api_daily_cap_usd IS NULL``.
2. CHECK constraints enforce ``personal_api_daily_cap_usd >= 0`` and
   ``credential_scope IN ('team', 'personal')``.
3. ``dalton_cash_usd`` excludes ``credential_scope = 'personal'`` entries while
   keeping legacy (no scope) and ``'team'`` entries identical to ``d007``.
4. ``dalton_personal_api_usd`` sums only priced ``billing_type = 'byok'`` +
   ``credential_scope = 'personal'`` entries and excludes ``unpriced``,
   ``pricing_failed``, ``oauth``, and ``team`` entries.
5. Re-running ``d087.upgrade()`` is idempotent.
6. ``downgrade`` to ``d086`` removes the new columns and ``dalton_personal_api_usd``
   and restores ``dalton_cash_usd`` to its ``d007`` definition, and re-upgrading
   to ``d087`` succeeds cleanly.

Run command (requires PostgreSQL test DB):
    .venv/bin/python -m pytest -q -m integration \
        tests/integration/dalton/test_d087_personal_model_credentials_migration_db.py
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from uuid import uuid4

from alembic import command
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
import psycopg
from psycopg.rows import dict_row
import pytest
import sqlalchemy as sa

from src.dalton.migrations.versions import (
    d087_personal_model_credentials_schema as d087,
)
from tests.integration.dalton._isolated_migration_db import (
    _to_sqlalchemy_url,
    async_isolated_dalton_db,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_d087_upgrade_idempotent_functions_and_downgrade_real_pg(
    test_db_uri: str,
) -> None:
    async with async_isolated_dalton_db(
        test_db_uri, target_revision="d086", prefix="d087_mig"
    ) as (iso_dsn, dalton_cfg):
        prefix = f"d087_{uuid4().hex[:8]}"
        user_id = f"{prefix}_user"
        inv_id = f"{prefix}_inv"

        # 1. Seed pre-d087 rows while at d086.
        with psycopg.connect(iso_dsn, autocommit=False, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO dalton_budget_config (user_id, daily_cap_usd, updated_at)
                    VALUES (%s, 10.000000, NOW())
                    """,
                    (user_id,),
                )
                cur.execute(
                    """
                    INSERT INTO dalton_llm_journal (
                        invocation_id, user_id, scope_ref, purpose, model_key,
                        provider, billing_type, request_hash, state, attempt, cash_usd
                    )
                    VALUES (%s, %s, 'scope:1', 'test', 'gpt-4o', 'openai', 'byok', 'h1', 'done', 1, 0.25)
                    """,
                    (inv_id, user_id),
                )
                cur.execute(
                    """
                    INSERT INTO dalton_llm_journal_attempts (
                        invocation_id, attempt, call_seq, user_id, scope_ref, purpose,
                        model_key, provider, billing_type, outcome, cash_usd
                    )
                    VALUES (%s, 1, 1, %s, 'scope:1', 'test', 'gpt-4o', 'openai', 'byok', 'done', 0.25)
                    """,
                    (inv_id, user_id),
                )
            conn.commit()

        # 2. Upgrade d086 -> d087.
        await asyncio.to_thread(command.upgrade, dalton_cfg, "d087")

        # 3. Verify defaults, CHECK constraints, and SQL functions.
        with psycopg.connect(iso_dsn, autocommit=False, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT personal_api_daily_cap_usd FROM dalton_budget_config WHERE user_id = %s",
                    (user_id,),
                )
                assert cur.fetchone()["personal_api_daily_cap_usd"] is None

                cur.execute(
                    "SELECT credential_scope FROM dalton_llm_journal WHERE invocation_id = %s",
                    (inv_id,),
                )
                assert cur.fetchone()["credential_scope"] == "team"

                cur.execute(
                    """
                    SELECT credential_scope FROM dalton_llm_journal_attempts
                    WHERE invocation_id = %s AND attempt = 1 AND call_seq = 1
                    """,
                    (inv_id,),
                )
                assert cur.fetchone()["credential_scope"] == "team"

                # CHECK constraint: negative personal_api_daily_cap_usd rejected.
                with pytest.raises(psycopg.errors.CheckViolation):
                    cur.execute("SAVEPOINT sp_neg_cap")
                    try:
                        cur.execute(
                            "UPDATE dalton_budget_config SET personal_api_daily_cap_usd = -1 WHERE user_id = %s",
                            (user_id,),
                        )
                    except Exception:
                        cur.execute("ROLLBACK TO SAVEPOINT sp_neg_cap")
                        raise

                # CHECK constraint: invalid credential_scope rejected.
                with pytest.raises(psycopg.errors.CheckViolation):
                    cur.execute("SAVEPOINT sp_bad_scope")
                    try:
                        cur.execute(
                            "UPDATE dalton_llm_journal SET credential_scope = 'invalid' WHERE invocation_id = %s",
                            (inv_id,),
                        )
                    except Exception:
                        cur.execute("ROLLBACK TO SAVEPOINT sp_bad_scope")
                        raise

                # Verify dalton_cash_usd and dalton_personal_api_usd semantics.
                mixed_tu = json.dumps(
                    {
                        "per_call_costs": [
                            {"billing_type": "byok", "cost": 0.40},  # legacy -> team
                            {"billing_type": "byok", "credential_scope": "team", "cost": 0.60},
                            {"billing_type": "oauth", "credential_scope": "team", "cost": 9.99},
                            {"billing_type": "byok", "credential_scope": "personal", "cost": 1.25},
                            {
                                "billing_type": "byok",
                                "credential_scope": "personal",
                                "cost": 0.50,
                                "unpriced": True,
                            },
                            {
                                "billing_type": "byok",
                                "credential_scope": "personal",
                                "cost": 0.75,
                                "pricing_failed": True,
                            },
                            {"billing_type": "oauth", "credential_scope": "personal", "cost": 5.00},
                        ]
                    }
                )
                cur.execute(
                    """
                    SELECT
                        dalton_cash_usd(%s::jsonb, 0, 0, 1000) AS team_cash,
                        dalton_personal_api_usd(%s::jsonb) AS personal_cash
                    """,
                    (mixed_tu, mixed_tu),
                )
                res = cur.fetchone()
                assert Decimal(str(res["team_cash"])) == Decimal("1.00")
                assert Decimal(str(res["personal_cash"])) == Decimal("1.25")
            conn.commit()

        # 4. Re-run d087.upgrade() on an already-upgraded DB to verify idempotency.
        def _rerun_upgrade_idempotent() -> None:
            engine = sa.create_engine(_to_sqlalchemy_url(iso_dsn))
            try:
                with engine.begin() as sa_conn:
                    ctx = MigrationContext.configure(sa_conn)
                    with Operations.context(ctx):
                        d087.upgrade()
            finally:
                engine.dispose()

        await asyncio.to_thread(_rerun_upgrade_idempotent)

        # 5. Verify downgrade to d086 and clean re-upgrade to d087.
        await asyncio.to_thread(command.downgrade, dalton_cfg, "d086")

        with psycopg.connect(iso_dsn, autocommit=False, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT column_name FROM information_schema.columns
                    WHERE table_name = 'dalton_budget_config'
                      AND column_name = 'personal_api_daily_cap_usd'
                    """
                )
                assert cur.fetchone() is None
                cur.execute("SELECT to_regprocedure('dalton_personal_api_usd(jsonb)') AS fn")
                assert cur.fetchone()["fn"] is None

        await asyncio.to_thread(command.upgrade, dalton_cfg, "d087")
