"""Real PostgreSQL integration tests for `/api/v1/dalton/internal/usage/by-model`."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from src.dalton.app.internal_usage_router import fetch_usage_by_model
from src.server.database.conversation import create_thread
from src.server.database.conversation.usage import create_usage_record

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _seed_usage_row(
    conn: Any,
    *,
    user_id: str,
    thread_id: str,
    workspace_id: str,
    created_at: datetime,
    token_usage: dict[str, Any] | None,
) -> str:
    usage_id = str(uuid.uuid4())
    await create_usage_record(
        {
            "conversation_usage_id": usage_id,
            "conversation_response_id": str(uuid.uuid4()),
            "user_id": user_id,
            "conversation_thread_id": thread_id,
            "workspace_id": workspace_id,
            "status": "completed",
            "token_usage": token_usage,
            "infrastructure_usage": {},
            "token_credits": 0.0,
            "infrastructure_credits": 0.0,
            "total_credits": 0.0,
            "is_byok": False,
            "created_at": created_at,
        },
        conn=conn,
    )
    return usage_id


async def test_fetch_usage_by_model_real_postgres_per_call_costs_and_buckets(
    seed_workspace,
    patched_get_db_connection,
) -> None:
    """Verify real-DB `/by-model` projection and Python aggregation across all billing cases."""
    user_id = str(seed_workspace["user_id"])
    ws_id = str(seed_workspace["workspace_id"])
    thread_id = str(uuid.uuid4())
    await create_thread(
        conversation_thread_id=thread_id,
        workspace_id=ws_id,
        current_status="completed",
    )

    from src.server.database.pool import get_db_connection

    async with get_db_connection() as db_conn:

        from_dt = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
        to_dt = datetime(2026, 12, 3, 0, 0, tzinfo=UTC)

        # Row 1 (UTC 2026-12-01 23:55):
        # - model-mixed: cash call + subscription call in the SAME turn (different calls -> sum both)
        #   plus a third call where pricing_failed=True (does NOT wipe priced calls; tokens -> app_unpriced_tokens)
        # - model-dup-cost: single subscription oauth call where tracking/core.py copied cost into notional_cost
        #   (equal cost & notional_cost -> counted ONCE, not doubled)
        await _seed_usage_row(
            db_conn,
            user_id=user_id,
            thread_id=thread_id,
            workspace_id=ws_id,
            created_at=datetime(2026, 12, 1, 23, 55, tzinfo=UTC),
            token_usage={
                "pricing_failed": True,
                "pricing_failed_models": ["model-mixed"],
                "by_model": {
                    "model-mixed": {
                        "input_tokens": 5000,
                        "output_tokens": 900,
                        "cached_tokens": 1000,
                        "total_tokens": 5900,
                        "call_count": 3,
                        "total_cost": 0.01234567,
                        "notional_cost": 0.02345678,
                    },
                    "model-dup-cost": {
                        "input_tokens": 2000,
                        "output_tokens": 400,
                        "cached_tokens": 500,
                        "total_tokens": 2400,
                        "call_count": 1,
                        "total_cost": 0.01512345,
                        "notional_cost": 0.01512345,
                    },
                },
                "per_call_costs": [
                    {
                        "model_name": "model-mixed",
                        "billing_type": "byok",
                        "input_tokens": 1500,
                        "cached_tokens": 300,
                        "output_tokens": 200,
                        "cost": 0.01234567,
                        "notional_cost": 0.0,
                    },
                    {
                        "model_name": "model-mixed",
                        "billing_type": "oauth",
                        "input_tokens": 1500,
                        "cached_tokens": 200,
                        "output_tokens": 300,
                        "cost": 0.0,
                        "notional_cost": 0.02345678,
                    },
                    {
                        "model_name": "model-mixed",
                        "billing_type": "platform",
                        "input_tokens": 2000,
                        "cached_tokens": 500,
                        "output_tokens": 400,
                        "cost": 0.0,
                        "notional_cost": 0.0,
                        "pricing_failed": True,
                    },
                    {
                        "model_name": "model-dup-cost",
                        "billing_type": "oauth",
                        "input_tokens": 2000,
                        "cached_tokens": 500,
                        "output_tokens": 400,
                        "cost": 0.01512345,
                        "notional_cost": 0.01512345,
                    },
                ],
            },
        )

        # Row 2 (UTC 2026-12-02 00:05 — crosses UTC midnight):
        # - model-mixed: another priced call on day 2 with tiny sub-micro fractional cost
        # - model-cache-write: explicit cache_write_tokens + legacy breakdown cache_5m/cache_1h creation
        # - model-all-failed: every call pricing_failed=True -> NO app_cost_usd, all tokens in app_unpriced_tokens
        # - model-dup-cost: non-oauth subscription call with equal cost & notional_cost -> counted ONCE
        await _seed_usage_row(
            db_conn,
            user_id=user_id,
            thread_id=thread_id,
            workspace_id=ws_id,
            created_at=datetime(2026, 12, 2, 0, 5, tzinfo=UTC),
            token_usage={
                "pricing_failed": True,
                "pricing_failed_models": ["model-all-failed"],
                "by_model": {
                    "model-mixed": {
                        "input_tokens": 1000,
                        "output_tokens": 100,
                        "cached_tokens": 0,
                        "total_tokens": 1100,
                        "call_count": 1,
                        "total_cost": 0.00000044,
                        "notional_cost": 0.0,
                    },
                    "model-cache-write": {
                        "input_tokens": 14000,
                        "output_tokens": 700,
                        "cached_tokens": 3500,
                        "total_tokens": 14700,
                        "call_count": 2,
                        "total_cost": 0.055,
                        "notional_cost": 0.0,
                    },
                    "model-all-failed": {
                        "input_tokens": 3000,
                        "output_tokens": 500,
                        "cached_tokens": 1000,
                        "total_tokens": 3500,
                        "call_count": 2,
                        "total_cost": 0.0,
                        "notional_cost": 0.0,
                    },
                    "model-dup-cost": {
                        "input_tokens": 1000,
                        "output_tokens": 200,
                        "cached_tokens": 0,
                        "total_tokens": 1200,
                        "call_count": 1,
                        "total_cost": 0.00876543,
                        "notional_cost": 0.00876543,
                    },
                },
                "per_call_costs": [
                    {
                        "model_name": "model-mixed",
                        "billing_type": "platform",
                        "input_tokens": 1000,
                        "cached_tokens": 0,
                        "output_tokens": 100,
                        "cost": 0.00000044,
                        "notional_cost": 0.0,
                    },
                    {
                        "model_name": "model-cache-write",
                        "billing_type": "platform",
                        "input_tokens": 10000,
                        "cached_tokens": 3000,
                        "cache_write_tokens": 2000,
                        "output_tokens": 500,
                        "cost": 0.04,
                        "notional_cost": 0.0,
                    },
                    {
                        "model_name": "model-cache-write",
                        "billing_type": "platform",
                        "input_tokens": 4000,
                        "cached_tokens": 500,
                        "output_tokens": 200,
                        "cost": 0.015,
                        "notional_cost": 0.0,
                        "breakdown": {
                            "cache_5m_creation": {"tokens": 1200, "cost": 0.004},
                            "cache_1h_creation": {"tokens": 300, "cost": 0.002},
                        },
                    },
                    {
                        "model_name": "model-all-failed",
                        "billing_type": "platform",
                        "input_tokens": 1000,
                        "cached_tokens": 400,
                        "output_tokens": 200,
                        "cost": 0.0,
                        "notional_cost": 0.0,
                        "pricing_failed": True,
                    },
                    {
                        "model_name": "model-all-failed",
                        "billing_type": "byok",
                        "input_tokens": 2000,
                        "cached_tokens": 600,
                        "output_tokens": 300,
                        "cost": 0.0,
                        "notional_cost": 0.0,
                        "pricing_failed": True,
                    },
                    {
                        "model_name": "model-dup-cost",
                        "billing_type": "platform",
                        "input_tokens": 1000,
                        "cached_tokens": 0,
                        "output_tokens": 200,
                        "cost": 0.00876543,
                        "notional_cost": 0.00876543,
                    },
                ],
            },
        )

        # Row 3 (UTC 2026-12-02 12:00): legacy row WITHOUT per_call_costs (falls back to by_model)
        # Includes priced $0.0 legacy entry (not failed) alongside paid and failed entries.
        await _seed_usage_row(
            db_conn,
            user_id=user_id,
            thread_id=thread_id,
            workspace_id=ws_id,
            created_at=datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
            token_usage={
                "pricing_failed": True,
                "pricing_failed_models": ["model-legacy-failed"],
                "by_model": {
                    "model-legacy-ok": {
                        "input_tokens": 800,
                        "cached_tokens": 200,
                        "cache_write_tokens": 100,
                        "output_tokens": 150,
                        "call_count": 2,
                        "total_cost": 0.00321,
                        "notional_cost": 0.0,
                    },
                    "model-legacy-failed": {
                        "input_tokens": 600,
                        "cached_tokens": 0,
                        "output_tokens": 100,
                        "call_count": 1,
                        "total_cost": 0.0,
                        "notional_cost": 0.0,
                    },
                },
            },
        )

        # Row 4 (UTC 2026-12-02 15:00):
        # - model-free-zero: priced $0.0 card (no pricing_failed / unpriced marker) -> app_cost_usd == 0.0, 0 unpriced
        # - model-personal-unpriced: personal BYOK unpriced=True marker -> no app_cost_usd, tokens in app_unpriced_tokens
        await _seed_usage_row(
            db_conn,
            user_id=user_id,
            thread_id=thread_id,
            workspace_id=ws_id,
            created_at=datetime(2026, 12, 2, 15, 0, tzinfo=UTC),
            token_usage={
                "by_model": {},
                "per_call_costs": [
                    {
                        "model_name": "model-free-zero",
                        "billing_type": "platform",
                        "input_tokens": 1000,
                        "cached_tokens": 0,
                        "output_tokens": 250,
                        "cost": 0.0,
                        "notional_cost": 0.0,
                    },
                    {
                        "model_name": "model-personal-unpriced",
                        "billing_type": "byok",
                        "input_tokens": 800,
                        "cached_tokens": 0,
                        "output_tokens": 200,
                        "cost": 0.0,
                        "notional_cost": 0.0,
                        "unpriced": True,
                    },
                ],
            },
        )

        # Row 5 (UTC 2026-12-02 18:00): zero-model-call row (`by_model: {}`) inside window ->
        # MUST still be counted in totals["runs"] (matching legacy SQL).
        await _seed_usage_row(
            db_conn,
            user_id=user_id,
            thread_id=thread_id,
            workspace_id=ws_id,
            created_at=datetime(2026, 12, 2, 18, 0, tzinfo=UTC),
            token_usage={"by_model": {}},
        )

        # Row 5b: tool-only run (no model call) writes `token_usage` as null -> still a run.
        await _seed_usage_row(
            db_conn,
            user_id=user_id,
            thread_id=thread_id,
            workspace_id=ws_id,
            created_at=datetime(2026, 12, 2, 19, 0, tzinfo=UTC),
            token_usage=None,
        )

        # Row 6 outside window (UTC 2026-12-03 00:00 — half-open [from, to) excludes to_dt)
        await _seed_usage_row(
            db_conn,
            user_id=user_id,
            thread_id=thread_id,
            workspace_id=ws_id,
            created_at=datetime(2026, 12, 3, 0, 0, tzinfo=UTC),
            token_usage={
                "by_model": {},
                "per_call_costs": [
                    {
                        "model_name": "model-outside",
                        "billing_type": "platform",
                        "input_tokens": 9999,
                        "output_tokens": 9999,
                        "cost": 9.99,
                    }
                ],
            },
        )

        # --- 1) bucket="total" ---
        total_res = await fetch_usage_by_model(
            db_conn, from_dt=from_dt, to_dt=to_dt, bucket="total"
        )
        assert total_res["bucket"] == "total"
        # Includes Rows 1-4, Row 5 (`by_model: {}`) and Row 5b (null token_usage).
        assert total_res["totals"]["runs"] == 6
        by_model_total = {m["model"]: m for m in total_res["models"]}
        assert "model-outside" not in by_model_total

        # model-mixed: cash (0.01234567) + subscription (0.02345678) + day2 (0.00000044), unrounded
        mm = by_model_total["model-mixed"]
        assert mm["calls"] == 4
        assert mm["runs"] == 2
        assert mm["fresh_input"] == (1500 - 300) + (1500 - 200) + (2000 - 500) + 1000
        assert mm["cache_read"] == 1000
        assert mm["cache_write"] == 0
        assert mm["output"] == 1000
        assert mm["total_tokens"] == 7000
        assert abs(mm["app_cost_usd"] - (0.01234567 + 0.02345678 + 0.00000044)) < 1e-9
        assert mm["app_unpriced_tokens"] == 2400

        # model-dup-cost: single call with equal cost & notional_cost counted ONCE on each day
        md = by_model_total["model-dup-cost"]
        assert md["calls"] == 2
        assert abs(md["app_cost_usd"] - (0.01512345 + 0.00876543)) < 1e-9
        assert "app_unpriced_tokens" not in md

        # model-cache-write: fresh_input = input - cache_read - cache_write (both explicit & legacy breakdown)
        mcw = by_model_total["model-cache-write"]
        assert mcw["fresh_input"] == (10000 - 3000 - 2000) + (4000 - 500 - 1500)
        assert mcw["cache_read"] == 3500
        assert mcw["cache_write"] == 3500
        assert mcw["output"] == 700
        assert mcw["total_tokens"] == mcw["fresh_input"] + mcw["cache_read"] + mcw["cache_write"] + mcw["output"]
        assert mcw["total_tokens"] == 14700
        assert abs(mcw["app_cost_usd"] - 0.055) < 1e-9
        assert "app_unpriced_tokens" not in mcw

        # model-all-failed: no app_cost_usd key; all tokens in app_unpriced_tokens
        maf = by_model_total["model-all-failed"]
        assert "app_cost_usd" not in maf
        assert maf["app_unpriced_tokens"] == 3500
        assert maf["total_tokens"] == 3500

        # Legacy by_model fallback rows
        mlok = by_model_total["model-legacy-ok"]
        assert mlok["fresh_input"] == 800 - 200 - 100
        assert mlok["cache_write"] == 100
        assert mlok["cache_read"] == 200
        assert mlok["output"] == 150
        assert abs(mlok["app_cost_usd"] - 0.00321) < 1e-9
        assert "app_unpriced_tokens" not in mlok

        mlf = by_model_total["model-legacy-failed"]
        assert "app_cost_usd" not in mlf
        assert mlf["app_unpriced_tokens"] == 700

        # Priced $0.0 model preserves app_cost_usd == 0.0 and does NOT enter app_unpriced_tokens
        mfree = by_model_total["model-free-zero"]
        assert "app_cost_usd" in mfree
        assert abs(mfree["app_cost_usd"] - 0.0) < 1e-9
        assert "app_unpriced_tokens" not in mfree

        # Personal BYOK unpriced=True call enters app_unpriced_tokens and has no app_cost_usd
        mpu = by_model_total["model-personal-unpriced"]
        assert "app_cost_usd" not in mpu
        assert mpu["app_unpriced_tokens"] == 1000

        # --- 2) bucket="day" ---
        day_res = await fetch_usage_by_model(
            db_conn, from_dt=from_dt, to_dt=to_dt, bucket="day"
        )
        assert day_res["bucket"] == "day"
        assert day_res["timezone"] == "UTC"
        assert day_res["totals"] == total_res["totals"]

        by_day_model = {(m["date"], m["model"]): m for m in day_res["models"]}
        assert ("2026-12-01", "model-mixed") in by_day_model
        assert ("2026-12-02", "model-mixed") in by_day_model
        assert ("2026-12-01", "model-dup-cost") in by_day_model
        assert ("2026-12-02", "model-dup-cost") in by_day_model
        assert ("2026-12-02", "model-cache-write") in by_day_model
        assert ("2026-12-02", "model-all-failed") in by_day_model

        day1_mm = by_day_model[("2026-12-01", "model-mixed")]
        day2_mm = by_day_model[("2026-12-02", "model-mixed")]
        assert abs(day1_mm["app_cost_usd"] - (0.01234567 + 0.02345678)) < 1e-9
        assert day1_mm["app_unpriced_tokens"] == 2400
        assert abs(day2_mm["app_cost_usd"] - 0.00000044) < 1e-9
        assert "app_unpriced_tokens" not in day2_mm
        assert abs((day1_mm["app_cost_usd"] + day2_mm["app_cost_usd"]) - mm["app_cost_usd"]) < 1e-9

        day1_md = by_day_model[("2026-12-01", "model-dup-cost")]
        day2_md = by_day_model[("2026-12-02", "model-dup-cost")]
        assert abs(day1_md["app_cost_usd"] - 0.01512345) < 1e-9
        assert abs(day2_md["app_cost_usd"] - 0.00876543) < 1e-9
        assert abs((day1_md["app_cost_usd"] + day2_md["app_cost_usd"]) - md["app_cost_usd"]) < 1e-9

        assert "app_cost_usd" not in by_day_model[("2026-12-02", "model-all-failed")]
        assert by_day_model[("2026-12-02", "model-all-failed")]["app_unpriced_tokens"] == 3500
