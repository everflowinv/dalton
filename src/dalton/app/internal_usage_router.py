"""Internal read-only token usage aggregation endpoint for Dalton data tasks."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from psycopg.rows import dict_row
from pydantic import BaseModel

from src.dalton.app.channels_router import require_channel_service_token
from src.dalton.budget.service import call_pricing_failed, is_by_model_pricing_failed
from src.dalton.llm.antigravity_series import build_antigravity_usage_series_catalog
from src.dalton.llm.client_identity import is_unpriced_call_marker
from src.dalton.services.team_model_catalog.compiled import confirmed_catalog
from src.dalton.services.team_model_catalog.pricing_export import export_model_pricing_snapshot
from src.dalton.timeparse import parse_iso_utc
from src.llms.llm import LLM
from src.server.database import pool

MAX_USAGE_WINDOW = timedelta(days=31)
USAGE_BUCKET_TIMEZONE = "UTC"

internal_usage_router = APIRouter(
    prefix="/internal/usage",
    tags=["Dalton Internal Usage"],
)

internal_model_pricing_router = APIRouter(
    prefix="/internal",
    tags=["Dalton Internal Usage"],
)

# Project only the JSON fields needed for per-call / legacy aggregation rather than
# transferring the full `token_usage` column. Bucket dates are evaluated in UTC so
# daily aggregates align with prices.json `effective_from` and weekly report buckets.
BY_MODEL_RAW_ROWS_SQL = """
SELECT
    u.conversation_usage_id::text AS conversation_usage_id,
    ((u.created_at AT TIME ZONE 'UTC')::date)::text AS bucket_date,
    CASE
        WHEN jsonb_typeof(u.token_usage->'per_call_costs') = 'array'
             AND jsonb_array_length(u.token_usage->'per_call_costs') > 0
        THEN NULL
        ELSE u.token_usage->'by_model'
    END AS by_model,
    u.token_usage->'pricing_failed' AS pricing_failed,
    u.token_usage->'pricing_failed_models' AS pricing_failed_models,
    CASE
        WHEN jsonb_typeof(u.token_usage->'per_call_costs') = 'array'
             AND jsonb_array_length(u.token_usage->'per_call_costs') > 0
        THEN (
            SELECT COALESCE(
                jsonb_agg(
                    jsonb_build_object(
                        'model_name', p->'model_name',
                        'input_tokens', p->'input_tokens',
                        'output_tokens', p->'output_tokens',
                        'cached_tokens', p->'cached_tokens',
                        'cache_write_tokens',
                        COALESCE(
                            (p->>'cache_write_tokens')::numeric,
                            COALESCE((p->'breakdown'->'cache_5m_creation'->>'tokens')::numeric, 0)
                                + COALESCE((p->'breakdown'->'cache_1h_creation'->>'tokens')::numeric, 0)
                        ),
                        'cost', p->'cost',
                        'notional_cost', p->'notional_cost',
                        'pricing_failed', p->'pricing_failed',
                        'unpriced', p->'unpriced',
                        'billing_type', p->'billing_type'
                    )
                ),
                '[]'::jsonb
            )
            FROM jsonb_array_elements(u.token_usage->'per_call_costs') AS p
            WHERE jsonb_typeof(p) = 'object'
        )
        ELSE NULL
    END AS per_call_costs
FROM conversation_usages u
WHERE u.created_at >= %(from_dt)s
  AND u.created_at < %(to_dt)s
"""


class ModelUsageAggregate(BaseModel):
    model: str
    calls: int
    fresh_input: int
    cache_read: int
    cache_write: int
    output: int
    total_tokens: int
    runs: int
    date: str | None = None
    app_cost_usd: float | None = None
    app_unpriced_tokens: int | None = None


class UsageAggregateTotals(BaseModel):
    calls: int
    fresh_input: int
    cache_read: int
    cache_write: int
    output: int
    total_tokens: int
    runs: int


class UsageByModelResponse(BaseModel):
    window_from: str
    window_to: str
    input_includes_cached: bool = True
    models: list[ModelUsageAggregate]
    totals: UsageAggregateTotals

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        # Expose `from`/`to` in serialized payloads without reserved keyword clashes.
        data = super().model_dump(**kwargs)
        data["from"] = data.pop("window_from")
        data["to"] = data.pop("window_to")
        return data


def _parse_iso_utc(raw: str, *, field_name: str) -> datetime:
    dt = parse_iso_utc(raw)
    if dt is None:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid ISO datetime for '{field_name}'",
        )
    return dt


def _to_int(raw: Any) -> int:
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return max(raw, 0)
    try:
        dec = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return 0
    if not dec.is_finite() or dec <= 0:
        return 0
    return int(dec)


def _to_decimal(raw: Any) -> Decimal:
    if raw is None or raw == "" or isinstance(raw, bool):
        return Decimal("0")
    try:
        dec = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0")
    if not dec.is_finite() or dec <= 0:
        return Decimal("0")
    return dec


def _recorded_cost_usd(entry: Mapping[str, Any], fallback_key: str) -> Decimal:
    """Select the single recorded USD amount for one usage entry.

    Subscription calls record ``notional_cost``; pay-as-you-go calls record the
    fallback field (``cost`` per call, ``total_cost`` on legacy ``by_model``
    entries). Never sum both.
    """
    notional = _to_decimal(entry.get("notional_cost"))
    return notional if notional > Decimal("0") else _to_decimal(entry.get(fallback_key))


def _aggregate_usage_rows(
    rows: list[Mapping[str, Any]],
    *,
    bucket: str,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    buckets: dict[tuple[str | None, str], dict[str, Any]] = {}
    all_run_ids: set[str] = set()

    def _get_bucket(bucket_date: str | None, model: str) -> dict[str, Any]:
        key = (bucket_date if bucket == "day" else None, model)
        entry = buckets.get(key)
        if entry is None:
            entry = {
                "date": bucket_date if bucket == "day" else None,
                "model": model,
                "calls": 0,
                "fresh_input": 0,
                "cache_read": 0,
                "cache_write": 0,
                "output": 0,
                "total_tokens": 0,
                "run_ids": set(),
                "has_priced_calls": False,
                "priced_cost_usd": Decimal("0"),
                "app_unpriced_tokens": 0,
            }
            buckets[key] = entry
        return entry

    for row_idx, row in enumerate(rows):
        run_id = str(row.get("conversation_usage_id") or f"row:{row_idx}")
        all_run_ids.add(run_id)
        raw_date = row.get("bucket_date")
        bucket_date = str(raw_date)[:10] if raw_date is not None else ""
        token_usage = {
            "by_model": row.get("by_model"),
            "per_call_costs": row.get("per_call_costs"),
            "pricing_failed": row.get("pricing_failed"),
            "pricing_failed_models": row.get("pricing_failed_models"),
        }

        per_call = token_usage["per_call_costs"]
        if isinstance(per_call, list) and per_call:
            for call in per_call:
                if not isinstance(call, Mapping):
                    continue
                model = str(call.get("model_name") or "").strip() or "unknown"
                input_tokens = _to_int(call.get("input_tokens"))
                cache_read = _to_int(call.get("cached_tokens"))
                cache_write = _to_int(call.get("cache_write_tokens"))
                output = _to_int(call.get("output_tokens"))
                fresh_input = max(input_tokens - cache_read - cache_write, 0)
                call_tokens = fresh_input + cache_read + cache_write + output

                b = _get_bucket(bucket_date, model)
                b["calls"] += 1
                b["fresh_input"] += fresh_input
                b["cache_read"] += cache_read
                b["cache_write"] += cache_write
                b["output"] += output
                b["total_tokens"] += call_tokens
                b["run_ids"].add(run_id)

                if call_pricing_failed(call, token_usage) or is_unpriced_call_marker(call):
                    b["app_unpriced_tokens"] += call_tokens
                else:
                    b["has_priced_calls"] = True
                    b["priced_cost_usd"] += _recorded_cost_usd(call, "cost")
            continue

        by_model = token_usage["by_model"]
        if not isinstance(by_model, Mapping):
            continue
        for raw_model, stats in by_model.items():
            if not isinstance(stats, Mapping):
                continue
            model = str(raw_model or "").strip() or "unknown"
            input_tokens = _to_int(stats.get("input_tokens"))
            cache_read = _to_int(stats.get("cached_tokens"))
            cache_write = _to_int(stats.get("cache_write_tokens"))
            output = _to_int(stats.get("output_tokens"))
            fresh_input = max(input_tokens - cache_read - cache_write, 0)
            entry_tokens = fresh_input + cache_read + cache_write + output
            calls = _to_int(stats.get("call_count"))

            b = _get_bucket(bucket_date, model)
            b["calls"] += calls
            b["fresh_input"] += fresh_input
            b["cache_read"] += cache_read
            b["cache_write"] += cache_write
            b["output"] += output
            b["total_tokens"] += entry_tokens
            b["run_ids"].add(run_id)

            if is_by_model_pricing_failed(token_usage, model, stats):
                b["app_unpriced_tokens"] += entry_tokens
            else:
                b["has_priced_calls"] = True
                b["priced_cost_usd"] += _recorded_cost_usd(stats, "total_cost")

    ordered = sorted(
        buckets.values(),
        key=(
            (lambda b: (b["date"] or "", -b["total_tokens"], b["model"]))
            if bucket == "day"
            else (lambda b: (-b["total_tokens"], b["model"]))
        ),
    )

    models: list[dict[str, Any]] = []
    tot_calls = 0
    tot_fresh = 0
    tot_cache_read = 0
    tot_cache_write = 0
    tot_output = 0
    tot_total = 0

    for b in ordered:
        item: dict[str, Any] = {
            "model": b["model"],
            "calls": int(b["calls"]),
            "fresh_input": int(b["fresh_input"]),
            "cache_read": int(b["cache_read"]),
            "cache_write": int(b["cache_write"]),
            "output": int(b["output"]),
            "total_tokens": int(b["total_tokens"]),
            "runs": len(b["run_ids"]),
        }
        if bucket == "day" and b["date"]:
            item["date"] = b["date"]
        if b["has_priced_calls"]:
            item["app_cost_usd"] = float(b["priced_cost_usd"])
        if b["app_unpriced_tokens"] > 0:
            item["app_unpriced_tokens"] = int(b["app_unpriced_tokens"])
        models.append(item)

        tot_calls += item["calls"]
        tot_fresh += item["fresh_input"]
        tot_cache_read += item["cache_read"]
        tot_cache_write += item["cache_write"]
        tot_output += item["output"]
        tot_total += item["total_tokens"]

    totals = {
        "calls": tot_calls,
        "fresh_input": tot_fresh,
        "cache_read": tot_cache_read,
        "cache_write": tot_cache_write,
        "output": tot_output,
        "total_tokens": tot_total,
        "runs": len(all_run_ids),
    }
    return models, totals


async def fetch_usage_by_model(
    conn: Any,
    *,
    from_dt: datetime,
    to_dt: datetime,
    bucket: str = "total",
) -> dict[str, Any]:
    """Fetch projected usage rows for [from_dt, to_dt) and aggregate per model in Python."""
    if bucket not in ("total", "day"):
        raise ValueError(f"Unsupported usage bucket: {bucket}")

    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            BY_MODEL_RAW_ROWS_SQL,
            {"from_dt": from_dt, "to_dt": to_dt},
        )
        rows = await cur.fetchall()

    models, totals = _aggregate_usage_rows(rows, bucket=bucket)

    payload: dict[str, Any] = {
        "from": from_dt.isoformat().replace("+00:00", "Z"),
        "to": to_dt.isoformat().replace("+00:00", "Z"),
        "bucket": bucket,
        "input_includes_cached": True,
        "models": models,
        "antigravity_series": build_antigravity_usage_series_catalog(LLM.get_model_config()),
        "totals": totals,
    }
    if bucket == "day":
        payload["timezone"] = USAGE_BUCKET_TIMEZONE
    return payload


@internal_usage_router.get("/by-model")
async def get_usage_by_model_endpoint(
    from_raw: str = Query(..., alias="from", min_length=1),
    to_raw: str = Query(..., alias="to", min_length=1),
    bucket: str = Query("total"),
    _: None = Depends(require_channel_service_token),
) -> dict[str, Any]:
    """Return read-only per-model token totals from ``conversation_usages`` for [from, to)."""
    if bucket not in ("total", "day"):
        raise HTTPException(
            status_code=400,
            detail="Invalid 'bucket', expected 'total' or 'day'",
        )
    from_dt = _parse_iso_utc(from_raw, field_name="from")
    to_dt = _parse_iso_utc(to_raw, field_name="to")
    if from_dt >= to_dt:
        raise HTTPException(
            status_code=400,
            detail="'from' must be earlier than 'to'",
        )
    if (to_dt - from_dt) > MAX_USAGE_WINDOW:
        raise HTTPException(
            status_code=400,
            detail="Time window exceeds maximum allowed 31 days",
        )

    async with pool.get_db_connection() as conn:
        return await fetch_usage_by_model(conn, from_dt=from_dt, to_dt=to_dt, bucket=bucket)


@internal_model_pricing_router.get("/model-pricing")
async def get_model_pricing_endpoint(
    _: None = Depends(require_channel_service_token),
) -> dict[str, Any]:
    """Return read-only active model pricing exported from the compiled team catalog."""
    compiled = await confirmed_catalog()
    return export_model_pricing_snapshot(compiled)
