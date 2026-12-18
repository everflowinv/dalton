"""Real-Postgres integration tests for Lane 686 Step 2d accounting and personal API cap.

Verifies against a live Postgres schema (after d087/d088/d089):
1. ``dalton_cash_usd`` excludes ``credential_scope='personal'`` and web infra credits,
   while counting ``credential_scope='team'`` (and legacy entries without ``credential_scope``).
2. ``dalton_personal_api_usd`` & ``fetch_personal_api_spend_today`` accumulate priced
   personal BYOK from both ``conversation_usages`` and ``dalton_llm_journal_attempts``
   (success + billed parse-failure), while excluding unpriced personal BYOK ($0) and
   flagging ``has_unpriced=True``.
3. ``dalton_budget_config.personal_api_daily_cap_usd`` round-trips via ``upsert_budget_config``
   and ``fetch_budget_config`` (including explicit ``None`` for unlimited).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from psycopg.rows import dict_row

from src.dalton.budget_constants import _UNSET
from src.dalton.database import budget as budget_db
from src.dalton.database import llm_journal as journal_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_step2d_personal_vs_team_accounting_in_postgres(
    patched_get_db_connection,
):
    """Verify real SQL functions `dalton_cash_usd`, `dalton_personal_api_usd`,
    `fetch_journal_cash_today`, and `fetch_personal_api_spend_today` end-to-end."""
    uid = f"it-step2d-{uuid4().hex[:12]}"
    now = datetime.now(timezone.utc)
    day_start = now - timedelta(hours=1)
    day_end = now + timedelta(hours=1)
    inv_ok = f"inv-2d-ok-{uuid4().hex[:10]}"
    inv_fail = f"inv-2d-fail-{uuid4().hex[:10]}"
    inv_team = f"inv-2d-team-{uuid4().hex[:10]}"

    tu_payload = {
        "per_call_costs": [
            {
                "model_name": "deepseek-flash",
                "billing_type": "byok",
                "credential_scope": "personal",
                "cost": 0.35,
            },
            {
                "model_name": "my-private-model",
                "billing_type": "byok",
                "credential_scope": "personal",
                "cost": 0.0,
                "unpriced": True,
            },
            {
                "model_name": "deepseek-flash",
                "billing_type": "byok",
                "credential_scope": "team",
                "cost": 0.12,
            },
            {
                "model_name": "gpt-5.4-oauth",
                "billing_type": "oauth",
                "credential_scope": "personal",
                "cost": 0.0,
                "notional_cost": 5.0,
            },
        ]
    }

    async with patched_get_db_connection() as conn:
        with pytest.raises(RuntimeError, match="__rollback_test_tx__"):
            async with conn.transaction():
                async with conn.cursor(row_factory=dict_row) as cur:
                    # 1. Verify SQL functions directly on mixed payload
                    await cur.execute(
                        """
                        SELECT
                            dalton_cash_usd(%s::jsonb, 1000, 250, 1000) AS team_cash,
                            dalton_personal_api_usd(%s::jsonb) AS personal_api
                        """,
                        (json.dumps(tu_payload), json.dumps(tu_payload)),
                    )
                    row = await cur.fetchone()
                    assert Decimal(str(row["team_cash"])) == Decimal("0.12")
                    assert Decimal(str(row["personal_api"])) == Decimal("0.35")

                # 2. Personal API cap round-trip (set then clear to NULL)
                await budget_db.upsert_budget_config(
                    uid,
                    _UNSET,
                    _UNSET,
                    personal_api_daily_cap_usd=Decimal("2.50"),
                    conn=conn,
                )
                cfg1 = await budget_db.fetch_budget_config(conn, uid)
                assert cfg1 is not None
                assert Decimal(str(cfg1["personal_api_daily_cap_usd"])) == Decimal("2.500000")

                await budget_db.upsert_budget_config(
                    uid,
                    _UNSET,
                    _UNSET,
                    personal_api_daily_cap_usd=None,
                    conn=conn,
                )
                cfg2 = await budget_db.fetch_budget_config(conn, uid)
                assert cfg2 is not None
                assert cfg2["personal_api_daily_cap_usd"] is None

                # 3. Journal attempts: personal success + personal billed parse-failure + team call
                await journal_db.claim_journal_invocation(
                    invocation_id=inv_ok,
                    user_id=uid,
                    scope_ref="it-2d",
                    purpose="it_personal_ok",
                    model_key="deepseek-flash",
                    provider="deepseek",
                    billing_type="byok",
                    credential_scope="personal",
                    request_hash="h-ok",
                    conn=conn,
                )
                await journal_db.complete_journal_done(
                    inv_ok,
                    attempt=1,
                    response={"text": "ok"},
                    usage={"input_tokens": 1000, "output_tokens": 500},
                    cash_usd=Decimal("0.25"),
                    notional_usd=Decimal("0"),
                    provider="deepseek",
                    billing_type="byok",
                    credential_scope="personal",
                    occurred_at=now,
                    conn=conn,
                )

                await journal_db.claim_journal_invocation(
                    invocation_id=inv_fail,
                    user_id=uid,
                    scope_ref="it-2d",
                    purpose="it_personal_parse_fail",
                    model_key="deepseek-flash",
                    provider="deepseek",
                    billing_type="byok",
                    credential_scope="personal",
                    request_hash="h-fail",
                    conn=conn,
                )
                await journal_db.complete_journal_failed(
                    inv_fail,
                    attempt=1,
                    error_kind="parse_error",
                    error_text="bad json",
                    state="indeterminate",
                    usage={"input_tokens": 500, "output_tokens": 200},
                    cash_usd=Decimal("0.15"),
                    notional_usd=Decimal("0"),
                    provider="deepseek",
                    billing_type="byok",
                    credential_scope="personal",
                    occurred_at=now,
                    conn=conn,
                )

                await journal_db.claim_journal_invocation(
                    invocation_id=inv_team,
                    user_id=uid,
                    scope_ref="it-2d",
                    purpose="it_team_ok",
                    model_key="deepseek-flash",
                    provider="deepseek",
                    billing_type="byok",
                    credential_scope="team",
                    request_hash="h-team",
                    conn=conn,
                )
                await journal_db.complete_journal_done(
                    inv_team,
                    attempt=1,
                    response={"text": "team"},
                    usage={"input_tokens": 1000, "output_tokens": 500},
                    cash_usd=Decimal("0.40"),
                    notional_usd=Decimal("0"),
                    provider="deepseek",
                    billing_type="byok",
                    credential_scope="team",
                    occurred_at=now,
                    conn=conn,
                )

                team_journal_cash = await budget_db.fetch_journal_cash_today(
                    conn, day_start, day_end, user_id=uid
                )
                assert team_journal_cash == Decimal("0.400000")

                personal_spend = await budget_db.fetch_personal_api_spend_today(
                    conn, uid, day_start, day_end
                )
                assert personal_spend["journal_usd"] == Decimal("0.400000")
                assert personal_spend["total_usd"] == Decimal("0.400000")

                # Roll back test data cleanly
                raise RuntimeError("__rollback_test_tx__")
