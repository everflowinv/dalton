"""Dalton local daily USD budget calculation, reconciliation, and read/write APIs (P0.8 §4, §9, §10, P0N.6, G1).

Hard rule: Only shared daily USD cap and optional task cap are supported.
Zero call count, retry count, or sub-pool limits.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

from psycopg.rows import dict_row

from src.config.env import USD_TO_CREDITS_RATE
from src.dalton.budget_constants import (
    BUDGET_ADMISSION_FLOOR_USD,
    BudgetCapValidationError as BudgetCapValidationError,
    normalize_daily_cap_usd,
)
from src.dalton.budget.team_defaults import (
    NOTIONAL_CAP_UNSET,
    read_team_new_member_daily_cap,
    read_team_notional_daily_cap,
    write_team_new_member_daily_cap,
    write_team_notional_daily_cap,
)
from src.dalton.database.budget import (
    _UNSET,
    _conservative_pricing_floor_usd,
    acquire_budget_advisory_lock,
    delete_task_cap,
    fetch_budget_config,
    fetch_day_reservations,
    fetch_journal_cash_today,
    fetch_today_token_usages,
    fetch_unreserved_usage_today,
    list_task_caps,
    reconcile_reservations_sql,
    upsert_budget_config,
    upsert_task_cap,
    verify_task_cap_scope_owner,
)
from src.dalton.database.llm_journal import (
    count_unknown_usage_in_row,
    fetch_journal_rows_in_window,
    is_pricing_failed_journal_row,
)
from src.dalton.llm.notional_pricing import (
    build_notional_price_index,
    calculate_notional_cost,
    extract_flat_rates_from_card,
    resolve_notional_card,
)
from src.dalton.llm.overlay import load_overlay_data
from src.dalton.settings import (
    get_dalton_settings,
    is_dalton_budget_gate_enabled,
    is_unattended_cash_fallback_enabled,
)
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)


def _local_day_bounds(
    tz_name: str,
    now_utc: datetime | None = None,
    budget_day: date | None = None,
) -> tuple[date, datetime, datetime, int]:
    """Return `(budget_day, day_start_utc, day_end_utc, seconds_until_midnight)` in `tz_name`."""
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("UTC")

    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_utc_val = now.astimezone(timezone.utc)
    local_now = now_utc_val.astimezone(tz)
    b_day = budget_day if budget_day is not None else local_now.date()
    local_start = datetime.combine(b_day, time.min, tzinfo=tz)
    local_end = datetime.combine(b_day + timedelta(days=1), time.min, tzinfo=tz)
    day_start_utc = local_start.astimezone(timezone.utc)
    day_end_utc = local_end.astimezone(timezone.utc)
    retry_after = max(1, int((day_end_utc - now_utc_val).total_seconds()))
    return (
        b_day,
        day_start_utc,
        day_end_utc,
        retry_after,
    )


def _extract_rates_from_card(np: dict[str, Any]) -> dict[str, float]:
    return extract_flat_rates_from_card(np)


def _notional_price_index() -> dict[str, dict[str, Any]]:
    """Build `{model_key_or_ref: normalized_notional_card}` for subscription/OAuth models."""
    return build_notional_price_index(overlay_loader=load_overlay_data)


def _is_subscription_model(
    model_name: str,
    billing_type: str = "",
    *,
    pricing_model_id: str | None = None,
    pricing_provider: str | None = None,
    cost: Any = None,
    notional_cost: Any = None,
) -> bool:
    """Return True when `model_name`, `billing_type`, or stamped identity denotes a subscription/OAuth model."""
    from src.dalton.services.team_model_catalog.billing import resolve_model_billing

    is_sub = (
        resolve_model_billing(
            model_key=model_name,
            provider=pricing_provider,
            model_id=pricing_model_id,
            billing_type=billing_type,
        )
        == "subscription"
    )
    if is_sub and billing_type != "oauth":
        if (
            cost is not None
            and notional_cost is not None
            and Decimal(str(cost or "0")) > Decimal("0")
            and Decimal(str(notional_cost)) == Decimal("0")
        ):
            return False
    return is_sub


def call_pricing_failed(call: Mapping[str, Any], token_usage: Mapping[str, Any]) -> bool:
    """Return True when a ``per_call_costs`` entry represents a cash pricing lookup failure."""
    if call.get("pricing_failed") is True:
        return True
    if token_usage.get("pricing_failed") is True:
        # When per-call `pricing_failed` flags are present on this row, trust them
        # instead of retroactively flagging succeeded calls that share the same model name.
        per_call = token_usage.get("per_call_costs")
        if isinstance(per_call, list) and any(
            isinstance(c, Mapping) and c.get("pricing_failed") is True for c in per_call
        ):
            return False
        if (
            str(call.get("billing_type") or "platform") == "oauth"
            or Decimal(str(call.get("cost") or "0")) > Decimal("0")
        ):
            return False
        failed_models = token_usage.get("pricing_failed_models")
        if isinstance(failed_models, list) and failed_models:
            return str(call.get("model_name") or "") in failed_models
        return True
    return False


def is_by_model_pricing_failed(
    token_usage: Mapping[str, Any],
    model_name: str,
    stats: Mapping[str, Any],
) -> bool:
    """Return True when a legacy ``by_model`` entry (without ``per_call_costs``) failed pricing."""
    if token_usage.get("pricing_failed") is not True:
        return False
    raw_failed = token_usage.get("pricing_failed_models")
    if isinstance(raw_failed, list) and raw_failed:
        return str(model_name) in raw_failed
    raw_total_cost = stats.get("total_cost")
    total_cost = (
        Decimal(str(raw_total_cost))
        if raw_total_cost not in (None, "")
        else Decimal("0")
    )
    return total_cost == Decimal("0")


def compute_subscription_notional_usd(token_usage_rows: list[dict[str, Any]]) -> Decimal:
    """Estimate nominal USD consumed today by team subscription (`pricing_type=='subscription'`) and OAuth models."""
    idx = _notional_price_index()
    total = Decimal("0")
    for row in token_usage_rows:
        tu = row.get("token_usage")
        if not isinstance(tu, dict):
            continue
        per_call = tu.get("per_call_costs")
        if isinstance(per_call, list) and per_call:
            for c in per_call:
                if not isinstance(c, dict):
                    continue
                if str(c.get("credential_scope") or "team").strip().lower() != "team":
                    continue
                if call_pricing_failed(c, tu):
                    continue
                m_name = str(c.get("model_name") or "unknown")
                b_type = str(c.get("billing_type") or "platform")
                stamped_id = c.get("pricing_model_id")
                stamped_provider = c.get("pricing_provider")
                if not _is_subscription_model(
                    m_name,
                    b_type,
                    pricing_model_id=stamped_id,
                    pricing_provider=stamped_provider,
                    cost=c.get("cost"),
                    notional_cost=c.get("notional_cost"),
                ):
                    continue
                if "notional_cost" in c and c["notional_cost"] is not None:
                    total += Decimal(str(c["notional_cost"]))
                    continue
                cost_dec = Decimal(str(c.get("cost") or "0"))
                if cost_dec > Decimal("0"):
                    total += cost_dec
                    continue
                card = resolve_notional_card(
                    m_name,
                    pricing_model_id=stamped_id,
                    pricing_provider=stamped_provider,
                    index=idx,
                )
                if card is not None:
                    usd, _ = calculate_notional_cost(
                        card,
                        input_tokens=int(c.get("input_tokens") or 0),
                        output_tokens=int(c.get("output_tokens") or 0),
                        cached_tokens=int(c.get("cached_tokens") or 0),
                    )
                    total += Decimal(str(usd))
            continue

        by_model = tu.get("by_model")
        if not isinstance(by_model, dict):
            continue
        for model_name, stats in by_model.items():
            if not isinstance(stats, dict):
                continue
            m_name = str(model_name)
            if is_by_model_pricing_failed(tu, m_name, stats):
                continue
            rates_list = stats.get("rates") or []
            has_oauth_rate = any(
                isinstance(r, dict) and r.get("billing_type") == "oauth"
                for r in rates_list
            )
            is_sub = _is_subscription_model(m_name, "oauth" if has_oauth_rate else "")
            if (
                "notional_cost" in stats
                and stats["notional_cost"] is not None
                and (is_sub or Decimal(str(stats["notional_cost"])) > Decimal("0"))
            ):
                total += Decimal(str(stats["notional_cost"]))
                continue
            if has_oauth_rate and stats.get("total_cost"):
                total += Decimal(str(stats["total_cost"]))
                continue

            card = resolve_notional_card(m_name, index=idx)
            if card is not None and (is_sub or float(stats.get("total_cost") or 0.0) == 0.0):
                in_tok = int(stats.get("input_tokens") or 0)
                out_tok = int(stats.get("output_tokens") or 0)
                cached_tok = int(stats.get("cached_tokens") or 0)
                call_count = int(stats.get("call_count") or 1)
                usd, _ = calculate_notional_cost(
                    card,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cached_tokens=cached_tok,
                    legacy_aggregate_call_count=call_count,
                )
                total += Decimal(str(usd))
            elif is_sub and stats.get("total_cost"):
                total += Decimal(str(stats["total_cost"]))
    return total.quantize(Decimal("0.000001"))


def _resolve_provider_for_model(
    model_name: str,
    billing_type: str = "platform",
    *,
    pricing_model_id: str | None = None,
    pricing_provider: str | None = None,
) -> str:
    if pricing_provider:
        return str(pricing_provider)
    if pricing_model_id:
        resolved = _resolve_provider_for_model(str(pricing_model_id), billing_type)
        if resolved != "unknown" and (
            billing_type != "oauth"
            or resolved == "z-ai-cn-coding"
            or resolved.endswith("-oauth")
        ):
            return resolved
    if model_name.startswith("grok-") and model_name.endswith("-oauth"):
        return "xai-oauth"
    try:
        from src.llms.pricing_utils import detect_provider_for_model

        prov = detect_provider_for_model(model_name, billing_type=billing_type)
        if prov:
            return str(prov)
    except Exception:
        pass
    if model_name.endswith("-oauth"):
        if model_name.startswith("claude-"):
            return "claude-oauth"
        if model_name.startswith("gpt-"):
            return "codex-oauth"
        if model_name.startswith("gemini-"):
            return "antigravity-oauth"
        if model_name.startswith("muse-"):
            return "muse-oauth"
        if model_name.startswith("grok-"):
            return "xai-oauth"
    if model_name.startswith("glm-") and model_name.endswith("-plan"):
        return "z-ai-cn-coding"
    if model_name.startswith("grok-"):
        return "xai"
    if model_name.startswith("deepseek-"):
        return "deepseek"
    return "unknown"


def compute_provider_breakdown(
    token_usage_rows: list[dict[str, Any]],
    journal_rows: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Aggregate today's `cash_usd`, `notional_usd`, and `calls` by provider (P0N.6)."""
    idx = _notional_price_index()
    buckets: dict[str, dict[str, Any]] = {}

    def _ensure(prov: str) -> dict[str, Any]:
        if prov not in buckets:
            buckets[prov] = {
                "cash_usd": Decimal("0"),
                "notional_usd": Decimal("0"),
                "calls": 0,
                "unknown_usage_calls": 0,
                "pricing_failed_calls": 0,
                "pricing_failed_models": [],
            }
        return buckets[prov]

    def _note_pricing_failed_model(bucket: dict[str, Any], name: str) -> None:
        if name and name not in bucket["pricing_failed_models"]:
            bucket["pricing_failed_models"].append(name)

    for row in token_usage_rows:
        tu = row.get("token_usage")
        if not isinstance(tu, dict):
            continue
        per_call = tu.get("per_call_costs")
        if isinstance(per_call, list) and per_call:
            for c in per_call:
                if not isinstance(c, dict):
                    continue
                if str(c.get("credential_scope") or "team").strip().lower() != "team":
                    continue
                m_name = str(c.get("model_name") or "unknown")
                b_type = str(c.get("billing_type") or "platform")
                stamped_id = c.get("pricing_model_id")
                stamped_provider = c.get("pricing_provider")
                is_pricing_failed = call_pricing_failed(c, tu)
                is_sub = (
                    False
                    if is_pricing_failed
                    else _is_subscription_model(
                        m_name,
                        b_type,
                        pricing_model_id=stamped_id,
                        pricing_provider=stamped_provider,
                        cost=c.get("cost"),
                        notional_cost=c.get("notional_cost"),
                    )
                )
                prov = _resolve_provider_for_model(
                    m_name,
                    "oauth" if is_sub else b_type,
                    pricing_model_id=stamped_id,
                    pricing_provider=stamped_provider,
                )
                b = _ensure(prov)
                b["calls"] += 1
                cost_dec = Decimal(str(c.get("cost") or "0"))
                if is_pricing_failed:
                    b["pricing_failed_calls"] += 1
                    b["unknown_usage_calls"] += 1
                    _note_pricing_failed_model(b, m_name)
                    # Do not count a pricing-failed call below the conservative floor.
                    b["cash_usd"] += max(cost_dec, _conservative_pricing_floor_usd())
                elif is_sub:
                    if "notional_cost" in c and c["notional_cost"] is not None:
                        b["notional_usd"] += Decimal(str(c["notional_cost"]))
                    elif cost_dec > Decimal("0"):
                        b["notional_usd"] += cost_dec
                    else:
                        card = resolve_notional_card(
                            m_name,
                            pricing_model_id=stamped_id,
                            pricing_provider=stamped_provider,
                            index=idx,
                        )
                        if card is not None:
                            in_tok = int(c.get("input_tokens") or 0)
                            out_tok = int(c.get("output_tokens") or 0)
                            cached_tok = int(c.get("cached_tokens") or 0)
                            est, _ = calculate_notional_cost(
                                card,
                                input_tokens=in_tok,
                                output_tokens=out_tok,
                                cached_tokens=cached_tok,
                            )
                            b["notional_usd"] += Decimal(str(est))
                else:
                    b["cash_usd"] += cost_dec

    for j in journal_rows or []:
        if not isinstance(j, dict):
            continue
        if str(j.get("credential_scope") or "team").strip().lower() != "team":
            continue
        cash_val = Decimal(str(j.get("cash_usd") or "0"))
        notional_val = Decimal(str(j.get("notional_usd") or "0"))
        unknown_cnt = count_unknown_usage_in_row(j)
        j_usage = j.get("usage") if isinstance(j.get("usage"), dict) else {}
        j_pricing_failed = is_pricing_failed_journal_row(j)
        if (
            j.get("state") not in ("done", "indeterminate")
            and cash_val <= Decimal("0")
            and notional_val <= Decimal("0")
            and unknown_cnt <= 0
            and not j_pricing_failed
        ):
            continue
        m_name = str(j.get("model_key") or "unknown")
        b_type = str(j.get("billing_type") or "platform")
        j_prov = str(j.get("provider") or j_usage.get("pricing_provider") or "") or None
        j_pid = str(j_usage.get("pricing_model_id") or "") or None
        is_sub = (
            False
            if j_pricing_failed
            else _is_subscription_model(
                m_name,
                b_type,
                pricing_model_id=j_pid,
                pricing_provider=j_prov,
                cost=cash_val,
                notional_cost=notional_val if "notional_usd" in j else None,
            )
        )
        prov = _resolve_provider_for_model(
            m_name,
            "oauth" if is_sub else b_type,
            pricing_model_id=j_pid,
            pricing_provider=j_prov,
        )
        b = _ensure(prov)
        b["calls"] += 1
        if unknown_cnt > 0:
            b["unknown_usage_calls"] += unknown_cnt
        if j_pricing_failed:
            b["pricing_failed_calls"] += 1
            if unknown_cnt <= 0:
                b["unknown_usage_calls"] += 1
            failed_list = j_usage.get("pricing_failed_models")
            if isinstance(failed_list, list) and failed_list:
                for fm in failed_list:
                    _note_pricing_failed_model(b, str(fm))
            else:
                _note_pricing_failed_model(b, m_name)
            b["cash_usd"] += max(cash_val, _conservative_pricing_floor_usd())
        elif is_sub:
            b["notional_usd"] += notional_val if notional_val > Decimal("0") else cash_val
        else:
            b["cash_usd"] += cash_val
            b["notional_usd"] += notional_val

    out: dict[str, dict[str, Any]] = {}
    for prov, vals in sorted(buckets.items()):
        entry: dict[str, Any] = {
            "cash_usd": float(vals["cash_usd"].quantize(Decimal("0.000001"))),
            "notional_usd": float(vals["notional_usd"].quantize(Decimal("0.000001"))),
            "calls": int(vals["calls"]),
        }
        if vals["unknown_usage_calls"] > 0:
            entry["unknown_usage_calls"] = int(vals["unknown_usage_calls"])
        if vals["pricing_failed_calls"] > 0:
            entry["pricing_failed"] = True
            entry["pricing_failed_calls"] = int(vals["pricing_failed_calls"])
            entry["pricing_failed_models"] = list(vals["pricing_failed_models"])
        out[prov] = entry
    return out


def compute_personal_api_spend_from_rows(
    token_usage_rows: list[dict[str, Any]],
    journal_rows: list[dict[str, Any]] | None = None,
    *,
    user_id: str | None = None,
) -> tuple[Decimal, bool]:
    """Summarize priced personal BYOK USD spend and whether any unpriced personal BYOK call occurred.

    Reuses ``client_identity.split_per_call_cash_and_personal_usd_exact`` and
    ``is_unpriced_call_marker`` so Python aggregation matches SQL ``dalton_personal_api_usd``
    at full Decimal precision (rounding happens only at display time).
    """
    from src.dalton.llm.client_identity import (
        is_unpriced_call_marker,
        split_per_call_cash_and_personal_usd_exact,
    )

    total = Decimal("0")
    has_unpriced = False

    for row in token_usage_rows:
        tu = row.get("token_usage")
        if not isinstance(tu, dict):
            continue
        per_call = tu.get("per_call_costs")
        if not isinstance(per_call, list):
            continue
        _, row_personal, row_unpriced = split_per_call_cash_and_personal_usd_exact(per_call)
        total += row_personal
        if row_unpriced:
            has_unpriced = True

    for j in journal_rows or []:
        if not isinstance(j, dict):
            continue
        if user_id is not None and j.get("user_id") != user_id:
            continue
        if str(j.get("billing_type") or "").strip().lower() != "byok":
            continue
        if str(j.get("credential_scope") or "team").strip().lower() != "personal":
            continue
        j_usage = j.get("usage") if isinstance(j.get("usage"), dict) else {}
        if is_unpriced_call_marker(j_usage) or is_pricing_failed_journal_row(j):
            has_unpriced = True
            continue
        cash_val = Decimal(str(j.get("cash_usd") or "0"))
        if j.get("state") in ("done", "indeterminate") or cash_val > Decimal("0"):
            total += cash_val

    return total, has_unpriced


def default_unattended_cash_daily_cap_usd(user_id: str) -> Decimal:
    """Return deployment default unattended cash fallback daily cap USD for ``user_id``."""
    from src.dalton.company_identity import is_company_system_user

    settings = get_dalton_settings().budget
    if is_company_system_user(user_id):
        return Decimal(str(settings.company_unattended_cash_daily_cap_usd))
    return Decimal(str(settings.unattended_cash_daily_cap_usd))


async def _resolve_team_notional_daily_cap(
    conn: Any,
    tier: Literal["internal", "external"],
    budget_defaults: Any,
) -> Decimal | None:
    """Resolve team default subscription notional daily cap for ``tier``.

    Saved DB value wins (including explicit empty -> unlimited). When unsaved:
    internal defaults to unlimited in code; external falls back to
    ``dalton.yaml`` ``budget.default_external_notional_daily_cap_usd``.
    """
    saved = await read_team_notional_daily_cap(conn, tier)
    if saved is not NOTIONAL_CAP_UNSET:
        return saved
    if tier == "external":
        return normalize_daily_cap_usd(
            budget_defaults.default_external_notional_daily_cap_usd,
            field_name="default_external_notional_daily_cap_usd",
        )
    return None


def _resolve_effective_notional_cap(
    personal_notional: Decimal | None,
    team_default_notional: Decimal | None,
) -> tuple[Decimal | None, Literal["personal", "team_default"] | None]:
    """Single source of truth for effective subscription notional cap & source."""
    if personal_notional is not None:
        return personal_notional, "personal"
    if team_default_notional is not None:
        return team_default_notional, "team_default"
    return None, None


async def enrich_member_notional_caps(
    members: list[dict[str, Any]],
    *,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Attach backend-resolved effective notional daily cap & source to member payloads.

    Uses the exact same precedence rule as ``resolve_user_budget_config`` while
    reading only the needed internal/external team defaults once for the whole list.
    """
    if not members:
        return []
    budget_defaults = get_dalton_settings().budget
    present_tiers = {
        str(m.get("tier") or "").strip().lower() for m in members
    } & {"internal", "external"}

    tier_defaults: dict[str, Decimal | None] = {}
    if present_tiers:
        async def _resolve_on(db_conn: Any) -> None:
            for tier in ("internal", "external"):
                if tier in present_tiers:
                    tier_defaults[tier] = await _resolve_team_notional_daily_cap(
                        db_conn, tier, budget_defaults
                    )

        if conn is not None:
            await _resolve_on(conn)
        else:
            async with get_db_connection() as db_conn:
                await _resolve_on(db_conn)

    enriched: list[dict[str, Any]] = []
    for member in members:
        tier = str(member.get("tier") or "").strip().lower()
        raw_personal = member.get("notional_daily_cap_usd")
        personal_notional = (
            Decimal(str(raw_personal)) if raw_personal is not None else None
        )
        tier_default = tier_defaults.get(tier)
        effective_notional, source = _resolve_effective_notional_cap(
            personal_notional, tier_default
        )
        enriched.append(
            {
                **member,
                "effective_notional_daily_cap_usd": (
                    float(effective_notional) if effective_notional is not None else None
                ),
                "team_default_notional_daily_cap_usd": (
                    float(tier_default) if tier_default is not None else None
                ),
                "notional_daily_cap_source": source,
            }
        )
    return enriched


async def resolve_user_budget_config(
    conn: Any,
    user_id: str,
    *,
    include_team_default: bool = False,
) -> dict[str, Any]:
    """Read user budget config from DB, falling back to `dalton.yaml`.

    A member without a DB row, or whose row leaves ``daily_cap_usd`` empty, gets the
    new-member default: the team value saved on the budget page, else
    `default_daily_cap_usd`. If neither is set, `daily_cap_usd` is 0 (fail-closed)
    and `configured` is False.

    When ``notional_daily_cap_usd`` is empty, internal and external members follow
    their tier's team default (saved on the budget page, else ``dalton.yaml``);
    personal values take precedence, and admins/company accounts are not affected
    by tier defaults.
    """
    row = await fetch_budget_config(conn, user_id)
    dalton_settings = get_dalton_settings()
    settings = dalton_settings.budget
    # The budget day follows the deployment timezone; the per-user DB column is not read.
    deployment_tz = str(dalton_settings.timezone)
    default_ucash_cap = default_unattended_cash_daily_cap_usd(user_id)
    yaml_task_cap = (
        Decimal(str(settings.default_task_cap_usd))
        if settings.default_task_cap_usd is not None
        else None
    )

    personal_daily_cap: Decimal | None = (
        Decimal(str(row["daily_cap_usd"]))
        if row is not None and row.get("daily_cap_usd") is not None
        else None
    )
    personal_notional_daily_cap: Decimal | None = (
        Decimal(str(row["notional_daily_cap_usd"]))
        if row is not None and row.get("notional_daily_cap_usd") is not None
        else None
    )
    personal_api_daily_cap: Decimal | None = (
        Decimal(str(row["personal_api_daily_cap_usd"]))
        if row is not None and row.get("personal_api_daily_cap_usd") is not None
        else None
    )
    team_default_daily_cap: Decimal | None = None
    if personal_daily_cap is None or include_team_default:
        team_default_daily_cap = await read_team_new_member_daily_cap(conn)
        if team_default_daily_cap is None and settings.default_daily_cap_usd is not None:
            team_default_daily_cap = normalize_daily_cap_usd(
                settings.default_daily_cap_usd,
                field_name="default_daily_cap_usd",
            )

    team_default_notional_daily_cap: Decimal | None = None
    if personal_notional_daily_cap is None or include_team_default:
        from src.dalton.access_tiers import get_user_tier

        user_tier = await get_user_tier(user_id, conn=conn)
        if user_tier in ("internal", "external"):
            team_default_notional_daily_cap = await _resolve_team_notional_daily_cap(
                conn, user_tier, settings
            )

    notional_daily_cap, notional_daily_cap_source = _resolve_effective_notional_cap(
        personal_notional_daily_cap, team_default_notional_daily_cap
    )

    daily_cap: Decimal | None = (
        personal_daily_cap if personal_daily_cap is not None else team_default_daily_cap
    )

    task_cap = yaml_task_cap
    ucash_cap = default_ucash_cap
    if row is not None:
        if row.get("default_task_cap_usd") is not None:
            task_cap = Decimal(str(row["default_task_cap_usd"]))
        if row.get("unattended_cash_daily_cap_usd") is not None:
            ucash_cap = Decimal(str(row["unattended_cash_daily_cap_usd"]))

    return {
        "user_id": user_id,
        "daily_cap_usd": daily_cap if daily_cap is not None else Decimal("0"),
        "personal_daily_cap_usd": personal_daily_cap,
        "personal_api_daily_cap_usd": personal_api_daily_cap,
        "notional_daily_cap_usd": notional_daily_cap,
        "personal_notional_daily_cap_usd": personal_notional_daily_cap,
        "team_default_notional_daily_cap_usd": team_default_notional_daily_cap,
        "notional_daily_cap_source": notional_daily_cap_source,
        "team_default_daily_cap_usd": team_default_daily_cap,
        "default_task_cap_usd": task_cap,
        "unattended_cash_daily_cap_usd": ucash_cap,
        "timezone": deployment_tz,
        "configured": daily_cap is not None,
    }


def is_notional_daily_cap_exhausted(summary: Mapping[str, Any]) -> bool:
    """Return True when the user has an explicit notional daily cap and today's
    subscription notional spend has reached or exceeded it (including cap == 0)."""
    decs = summary.get("_decimals") if isinstance(summary.get("_decimals"), Mapping) else None
    raw_cap = (
        decs["notional_cap_usd"]
        if decs is not None and "notional_cap_usd" in decs
        else summary.get("notional_cap_usd")
    )
    if raw_cap is None:
        return False
    raw_used = (
        decs["subscription_notional_usd"]
        if decs is not None and "subscription_notional_usd" in decs
        else summary.get("subscription_notional_usd")
    )
    cap = raw_cap if isinstance(raw_cap, Decimal) else Decimal(str(raw_cap))
    used = (
        raw_used
        if isinstance(raw_used, Decimal)
        else Decimal(str(raw_used if raw_used is not None else "0"))
    )
    return used >= cap


async def reconcile_and_summarize_day(
    conn: Any,
    user_id: str,
    now_utc: datetime | None = None,
    budget_day: date | None = None,
) -> dict[str, Any]:
    """Run lazy reconciliation inside caller's transaction and return full day summary."""
    cfg = await resolve_user_budget_config(conn, user_id)
    b_day, day_start_utc, day_end_utc, retry_after = _local_day_bounds(
        cfg["timezone"], now_utc=now_utc, budget_day=budget_day
    )
    await acquire_budget_advisory_lock(conn, user_id, b_day)

    rate = Decimal(str(USD_TO_CREDITS_RATE))
    await reconcile_reservations_sql(conn, user_id, rate)

    rows = await fetch_day_reservations(conn, user_id, b_day, rate)
    unreserved_usage_usd = await fetch_unreserved_usage_today(
        conn, user_id, day_start_utc, day_end_utc, rate
    )
    journal_cash_usd = await fetch_journal_cash_today(
        conn, day_start_utc, day_end_utc, user_id=user_id
    )
    unreserved_usd = unreserved_usage_usd + journal_cash_usd

    tu_rows = await fetch_today_token_usages(conn, user_id, day_start_utc, day_end_utc)
    journal_rows = await fetch_journal_rows_in_window(
        day_start_utc, day_end_utc, user_id=user_id, conn=conn
    )
    journal_notional_usd = sum(
        (
            Decimal(str(j.get("notional_usd") or "0"))
            for j in journal_rows
            if isinstance(j, dict)
            and str(j.get("credential_scope") or "team").strip().lower() == "team"
            and not is_pricing_failed_journal_row(j)
            and j.get("user_id") == user_id
            and (
                j.get("state") in ("done", "indeterminate")
                or Decimal(str(j.get("notional_usd") or "0")) > Decimal("0")
            )
        ),
        Decimal("0"),
    )
    sub_notional_usd = compute_subscription_notional_usd(tu_rows) + journal_notional_usd
    by_provider = compute_provider_breakdown(tu_rows, journal_rows)
    personal_api_spent_usd, personal_api_has_unpriced = compute_personal_api_spend_from_rows(
        tu_rows, journal_rows, user_id=user_id
    )

    journal_unknown_usage_rows = [
        j
        for j in journal_rows
        if isinstance(j, dict)
        and str(j.get("credential_scope") or "team").strip().lower() == "team"
        and count_unknown_usage_in_row(j) > 0
    ]
    journal_unknown_usage_count = sum(
        count_unknown_usage_in_row(j) for j in journal_unknown_usage_rows
    )
    journal_unknown_usage_cash_count = sum(
        count_unknown_usage_in_row(j)
        for j in journal_unknown_usage_rows
        if not _is_subscription_model(
            str(j.get("model_key") or "unknown"),
            str(j.get("billing_type") or "platform"),
            pricing_provider=str(j.get("provider") or "") or None,
        )
    )
    journal_unknown_usage_calls = [
        {
            "invocation_id": str(j.get("invocation_id") or ""),
            "model_key": str(j.get("model_key") or ""),
            "provider": j.get("provider"),
            "billing_type": str(j.get("billing_type") or "platform"),
            "error_kind": j.get("error_kind"),
            "attempt": int(j.get("attempt") or 1),
            "cash_usd": float(Decimal(str(j.get("cash_usd") or "0"))),
        }
        for j in journal_unknown_usage_rows[:20]
    ]

    settled_usd = Decimal("0")
    open_reserved_usd = Decimal("0")
    expired_conservative_usd = Decimal("0")
    unattended_fallback_spent_usd = Decimal("0")
    runs_out: list[dict[str, Any]] = []

    for r in rows:
        state = str(r["state"])
        charge = Decimal(str(r["charge_usd"] or "0"))
        is_ufb = bool(r.get("is_unattended_fallback"))
        if is_ufb:
            unattended_fallback_spent_usd += charge
        if state == "settled":
            settled_usd += charge
        elif state == "expired":
            expired_conservative_usd += charge
        else:
            open_reserved_usd += charge

        if len(runs_out) < 20:
            created = r.get("created_at")
            runs_out.append(
                {
                    "run_ref": str(r["run_ref"]),
                    "thread_id": str(r["thread_id"]) if r.get("thread_id") else None,
                    "workspace_id": str(r["workspace_id"]) if r.get("workspace_id") else None,
                    "state": state,
                    "is_unattended_fallback": is_ufb,
                    "reserved_usd": float(Decimal(str(r["reserved_usd"]))),
                    "observed_usd": float(Decimal(str(r["observed_usd"]))),
                    "charge_usd": float(charge),
                    "created_at": created.isoformat() if hasattr(created, "isoformat") else str(created),
                }
            )

    spent_usd = settled_usd + open_reserved_usd + expired_conservative_usd + unreserved_usd
    cap_usd = cfg["daily_cap_usd"]
    notional_cap_usd: Decimal | None = cfg.get("notional_daily_cap_usd")
    remaining_usd = max(Decimal("0"), cap_usd - spent_usd)
    raw_ucash_cap = cfg.get("unattended_cash_daily_cap_usd")
    unattended_cash_cap_usd = (
        Decimal(str(raw_ucash_cap))
        if raw_ucash_cap is not None
        else default_unattended_cash_daily_cap_usd(user_id)
    )
    unattended_cash_remaining_usd = max(
        Decimal("0"), unattended_cash_cap_usd - unattended_fallback_spent_usd
    )
    personal_api_daily_cap_usd: Decimal | None = cfg.get("personal_api_daily_cap_usd")
    personal_api_remaining_usd: Decimal | None = (
        max(Decimal("0"), personal_api_daily_cap_usd - personal_api_spent_usd)
        if personal_api_daily_cap_usd is not None
        else None
    )

    return {
        "day": b_day.isoformat(),
        "timezone": cfg["timezone"],
        "configured": cfg["configured"],
        "budget_gate_enabled": bool(is_dalton_budget_gate_enabled()),
        "cap_usd": float(cap_usd),
        "personal_api_daily_cap_usd": (
            float(personal_api_daily_cap_usd)
            if personal_api_daily_cap_usd is not None
            else None
        ),
        "personal_api_spent_usd": float(personal_api_spent_usd),
        "personal_api_remaining_usd": (
            float(personal_api_remaining_usd)
            if personal_api_remaining_usd is not None
            else None
        ),
        "personal_api_has_unpriced": personal_api_has_unpriced,
        "notional_cap_usd": (
            float(notional_cap_usd) if notional_cap_usd is not None else None
        ),
        "notional_cap_source": cfg.get("notional_daily_cap_source"),
        "default_task_cap_usd": (
            float(cfg["default_task_cap_usd"])
            if cfg["default_task_cap_usd"] is not None
            else None
        ),
        "unattended_cash_daily_cap_usd": float(unattended_cash_cap_usd),
        "unattended_fallback_spent_usd": float(unattended_fallback_spent_usd),
        "unattended_cash_remaining_usd": float(unattended_cash_remaining_usd),
        "settled_usd": float(settled_usd),
        "open_reserved_usd": float(open_reserved_usd),
        "expired_conservative_usd": float(expired_conservative_usd),
        "unreserved_usage_usd": float(unreserved_usd),
        "journal_cash_usd": float(journal_cash_usd),
        "journal_unknown_usage_count": journal_unknown_usage_count,
        "journal_unknown_usage_cash_count": journal_unknown_usage_cash_count,
        "journal_unknown_usage_calls": journal_unknown_usage_calls,
        "spent_usd": float(spent_usd),
        "remaining_usd": float(remaining_usd),
        "subscription_notional_usd": float(sub_notional_usd),
        "by_provider": by_provider,
        "retry_after_seconds": retry_after,
        "runs": runs_out,
        "_raw_rows": rows,
        "_decimals": {
            "cap_usd": cap_usd,
            "notional_cap_usd": notional_cap_usd,
            "subscription_notional_usd": sub_notional_usd,
            "unattended_cash_cap_usd": unattended_cash_cap_usd,
            "unattended_fallback_spent_usd": unattended_fallback_spent_usd,
            "unattended_cash_remaining_usd": unattended_cash_remaining_usd,
            "settled_usd": settled_usd,
            "open_reserved_usd": open_reserved_usd,
            "expired_conservative_usd": expired_conservative_usd,
            "unreserved_usage_usd": unreserved_usd,
            "journal_cash_usd": journal_cash_usd,
            "spent_usd": spent_usd,
            "remaining_usd": remaining_usd,
            "personal_api_daily_cap_usd": personal_api_daily_cap_usd,
            "personal_api_spent_usd": personal_api_spent_usd,
            "personal_api_remaining_usd": personal_api_remaining_usd,
        },
    }


async def get_budget_today(*, user_id: str) -> dict[str, Any]:
    """Public read function (P0.8 §10): reconcile and return today's budget state.

    Used by `/api/v1/dalton/budget/today`, PK preflight, Research Director, and PS automations.
    """
    if not user_id or not str(user_id).strip():
        raise ValueError("user_id is required")
    user_id = str(user_id).strip()
    async with get_db_connection() as conn:
        async with conn.transaction():
            summary = await reconcile_and_summarize_day(conn, user_id)
            summary.pop("_raw_rows", None)
            summary.pop("_decimals", None)
            return summary


async def get_run_charge_usd(run_ref: str) -> Decimal | None:
    """Public read function (P0.8 §10): return current `charge(r)` in USD for `run_ref`, or None."""
    rate = Decimal(str(USD_TO_CREDITS_RATE))
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT
                    r.state,
                    r.reserved_usd,
                    r.observed_usd,
                    r.settled_usd,
                    COALESCE(
                        SUM(dalton_cash_usd(cu.token_usage::jsonb, cu.total_credits, cu.infrastructure_credits, %s)),
                        0
                    ) AS usage_usd
                FROM dalton_budget_reservations r
                LEFT JOIN conversation_usages cu
                    ON cu.conversation_response_id = r.run_ref
                WHERE r.run_ref = %s
                GROUP BY r.reservation_id
                """,
                (rate, run_ref),
            )
            row = await cur.fetchone()
            if not row:
                return None
            state = str(row["state"])
            usage_usd = Decimal(str(row["usage_usd"] or "0"))
            reserved_usd = Decimal(str(row["reserved_usd"] or "0"))
            observed_usd = Decimal(str(row["observed_usd"] or "0"))
            settled_usd = (
                Decimal(str(row["settled_usd"]))
                if row.get("settled_usd") is not None
                else None
            )
            if state == "settled":
                return settled_usd if settled_usd is not None else usage_usd
            if state == "expired":
                return (
                    settled_usd
                    if settled_usd is not None
                    else max(reserved_usd, observed_usd, usage_usd)
                )
            return max(reserved_usd, observed_usd, usage_usd)


async def get_run_actual_cash_usd(run_ref: str) -> Decimal | None:
    """Return actual billed cash USD for ``run_ref`` (settling its reservation first if ready).

    Unlike ``get_run_charge_usd`` (which returns the conservative reservation ceiling
    for open/released rows), this helper never reports unconsumed ``reserved_usd`` as
    actual spend in user-facing summaries.
    """
    rate = Decimal(str(USD_TO_CREDITS_RATE))
    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT user_id, budget_day, state
                    FROM dalton_budget_reservations
                    WHERE run_ref = %s
                    """,
                    (run_ref,),
                )
                res_meta = await cur.fetchone()
            if res_meta and str(res_meta.get("state") or "") in ("open", "released"):
                res_uid = str(res_meta.get("user_id") or "").strip()
                res_day = res_meta.get("budget_day")
                if res_uid:
                    if isinstance(res_day, date):
                        await acquire_budget_advisory_lock(conn, res_uid, res_day)
                    await reconcile_reservations_sql(conn, res_uid, rate)

            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT
                        r.state,
                        r.settled_usd,
                        r.settle_source,
                        COUNT(cu.conversation_usage_id) AS usage_rows,
                        COALESCE(
                            SUM(dalton_cash_usd(cu.token_usage::jsonb, cu.total_credits, cu.infrastructure_credits, %s)),
                            0
                        ) AS usage_usd
                    FROM dalton_budget_reservations r
                    LEFT JOIN conversation_usages cu
                        ON cu.conversation_response_id = r.run_ref
                    WHERE r.run_ref = %s
                    GROUP BY r.reservation_id
                    """,
                    (rate, run_ref),
                )
                row = await cur.fetchone()
                if row is not None:
                    state = str(row.get("state") or "")
                    settle_source = str(row.get("settle_source") or "")
                    settled_usd = (
                        Decimal(str(row["settled_usd"]))
                        if row.get("settled_usd") is not None
                        else None
                    )
                    usage_rows = int(row.get("usage_rows") or 0)
                    usage_usd = Decimal(str(row.get("usage_usd") or "0"))
                    if state == "settled" and settle_source == "usage" and settled_usd is not None:
                        return settled_usd
                    if usage_rows > 0:
                        return usage_usd
                    return None

                await cur.execute(
                    """
                    SELECT
                        COUNT(conversation_usage_id) AS usage_rows,
                        COALESCE(
                            SUM(dalton_cash_usd(token_usage::jsonb, total_credits, infrastructure_credits, %s)),
                            0
                        ) AS usage_usd
                    FROM conversation_usages
                    WHERE conversation_response_id = %s
                    """,
                    (rate, run_ref),
                )
                u_row = await cur.fetchone()
                if u_row and int(u_row.get("usage_rows") or 0) > 0:
                    return Decimal(str(u_row.get("usage_usd") or "0"))
                return None


async def get_budget_settings(
    user_id: str,
    *,
    include_company: bool = False,
) -> dict[str, Any]:
    """Return personal budget settings plus read-only team default daily cap."""
    from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID

    async with get_db_connection() as conn:
        cfg = await resolve_user_budget_config(
            conn, user_id, include_team_default=True
        )
        tcaps = await list_task_caps(conn, user_id)
        company_ucash: float | None = None
        if include_company:
            company_cfg = await resolve_user_budget_config(conn, COMPANY_SYSTEM_USER_ID)
            company_ucash = float(company_cfg["unattended_cash_daily_cap_usd"])
        personal_daily_cap = (
            float(cfg["personal_daily_cap_usd"])
            if cfg["personal_daily_cap_usd"] is not None
            else None
        )
        notional_daily_cap = (
            float(cfg["personal_notional_daily_cap_usd"])
            if cfg["personal_notional_daily_cap_usd"] is not None
            else None
        )
        team_default_notional_float = (
            float(cfg["team_default_notional_daily_cap_usd"])
            if cfg["team_default_notional_daily_cap_usd"] is not None
            else None
        )
        team_default_float = (
            float(cfg["team_default_daily_cap_usd"])
            if cfg["team_default_daily_cap_usd"] is not None
            else None
        )
        out: dict[str, Any] = {
            "daily_cap_usd": personal_daily_cap,
            "personal_api_daily_cap_usd": (
                float(cfg["personal_api_daily_cap_usd"])
                if cfg.get("personal_api_daily_cap_usd") is not None
                else None
            ),
            "notional_daily_cap_usd": notional_daily_cap,
            "team_default_notional_daily_cap_usd": team_default_notional_float,
            "notional_daily_cap_source": cfg.get("notional_daily_cap_source"),
            "admission_floor_usd": float(BUDGET_ADMISSION_FLOOR_USD),
            "team_default_daily_cap_usd": team_default_float,
            "default_task_cap_usd": (
                float(cfg["default_task_cap_usd"])
                if cfg["default_task_cap_usd"] is not None
                else None
            ),
            "unattended_cash_daily_cap_usd": float(cfg["unattended_cash_daily_cap_usd"]),
            "unattended_cash_fallback_enabled": bool(is_unattended_cash_fallback_enabled()),
            "timezone": cfg["timezone"],
            "configured": cfg["configured"],
            "budget_gate_enabled": bool(is_dalton_budget_gate_enabled()),
            "task_caps": [
                {
                    "scope_kind": r["scope_kind"],
                    "scope_id": str(r["scope_id"]),
                    "scope_name": r.get("scope_name") or str(r["scope_id"]),
                    "cap_usd": float(Decimal(str(r["cap_usd"]))),
                    "updated_at": (
                        r["updated_at"].isoformat()
                        if hasattr(r.get("updated_at"), "isoformat")
                        else str(r.get("updated_at"))
                    ),
                }
                for r in tcaps
            ],
        }
        if include_company:
            budget_defaults = get_dalton_settings().budget
            internal_notional = await _resolve_team_notional_daily_cap(
                conn, "internal", budget_defaults
            )
            external_notional = await _resolve_team_notional_daily_cap(
                conn, "external", budget_defaults
            )
            out["company_unattended_cash_daily_cap_usd"] = company_ucash
            out["new_member_daily_cap_usd"] = team_default_float
            out["internal_notional_daily_cap_usd"] = (
                float(internal_notional) if internal_notional is not None else None
            )
            out["external_notional_daily_cap_usd"] = (
                float(external_notional) if external_notional is not None else None
            )
        return out


async def save_budget_settings(
    user_id: str,
    *,
    daily_cap_usd: Any = _UNSET,
    personal_api_daily_cap_usd: Any = _UNSET,
    notional_daily_cap_usd: Any = _UNSET,
    default_task_cap_usd: Any = _UNSET,
    unattended_cash_daily_cap_usd: Any = _UNSET,
    company_unattended_cash_daily_cap_usd: Any = _UNSET,
    new_member_daily_cap_usd: Any = _UNSET,
    internal_notional_daily_cap_usd: Any = _UNSET,
    external_notional_daily_cap_usd: Any = _UNSET,
    include_company: bool = False,
) -> dict[str, Any]:
    """Validate all fields up front, then save all changes atomically in one transaction.

    An omitted field keeps its saved value. The caller's own budget row is written
    only when one of its fields is sent, so an admin who changes only team values
    does not get a personal row.
    """
    from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID

    cap_arg = normalize_daily_cap_usd(daily_cap_usd, field_name="daily_cap_usd")
    personal_api_cap_arg = normalize_daily_cap_usd(
        personal_api_daily_cap_usd, field_name="personal_api_daily_cap_usd"
    )
    notional_arg = normalize_daily_cap_usd(
        notional_daily_cap_usd, field_name="notional_daily_cap_usd"
    )
    new_member_arg = normalize_daily_cap_usd(
        new_member_daily_cap_usd, field_name="new_member_daily_cap_usd"
    )
    internal_notional_arg = normalize_daily_cap_usd(
        internal_notional_daily_cap_usd,
        field_name="internal_notional_daily_cap_usd",
    )
    external_notional_arg = normalize_daily_cap_usd(
        external_notional_daily_cap_usd,
        field_name="external_notional_daily_cap_usd",
    )
    ucash_arg = normalize_daily_cap_usd(
        unattended_cash_daily_cap_usd,
        field_name="unattended_cash_daily_cap_usd",
    )
    company_ucash_arg = normalize_daily_cap_usd(
        company_unattended_cash_daily_cap_usd,
        field_name="company_unattended_cash_daily_cap_usd",
    )
    task_dec: Any = _UNSET
    if default_task_cap_usd is not _UNSET:
        task_dec = (
            Decimal(str(default_task_cap_usd))
            if default_task_cap_usd is not None
            else None
        )
        if task_dec is not None and (
            task_dec.is_nan() or task_dec.is_infinite() or task_dec <= 0
        ):
            raise ValueError("default_task_cap_usd must be > 0 when set")

    has_writes = (
        new_member_arg is not _UNSET
        or internal_notional_arg is not _UNSET
        or external_notional_arg is not _UNSET
        or cap_arg is not _UNSET
        or personal_api_cap_arg is not _UNSET
        or notional_arg is not _UNSET
        or task_dec is not _UNSET
        or ucash_arg is not _UNSET
        or company_ucash_arg is not _UNSET
    )
    if has_writes:
        async with get_db_connection() as conn:
            async with conn.transaction():
                if new_member_arg is not _UNSET:
                    await write_team_new_member_daily_cap(
                        new_member_arg, actor_user_id=user_id, conn=conn
                    )
                if internal_notional_arg is not _UNSET:
                    await write_team_notional_daily_cap(
                        "internal", internal_notional_arg, actor_user_id=user_id, conn=conn
                    )
                if external_notional_arg is not _UNSET:
                    await write_team_notional_daily_cap(
                        "external", external_notional_arg, actor_user_id=user_id, conn=conn
                    )
                if (
                    cap_arg is not _UNSET
                    or personal_api_cap_arg is not _UNSET
                    or notional_arg is not _UNSET
                    or task_dec is not _UNSET
                    or ucash_arg is not _UNSET
                ):
                    # Only the sent fields are written. Passing daily_cap_usd=None clears
                    # the personal cap so the member follows the team default again;
                    # omitting it leaves the saved value untouched.
                    await upsert_budget_config(
                        user_id,
                        cap_arg,
                        task_dec,
                        unattended_cash_daily_cap_usd=ucash_arg,
                        notional_daily_cap_usd=notional_arg,
                        personal_api_daily_cap_usd=personal_api_cap_arg,
                        conn=conn,
                    )
                if company_ucash_arg is not _UNSET:
                    await upsert_budget_config(
                        COMPANY_SYSTEM_USER_ID,
                        _UNSET,
                        _UNSET,
                        unattended_cash_daily_cap_usd=company_ucash_arg,
                        conn=conn,
                    )
    return await get_budget_settings(
        user_id,
        include_company=include_company
        or company_ucash_arg is not _UNSET
        or new_member_arg is not _UNSET
        or internal_notional_arg is not _UNSET
        or external_notional_arg is not _UNSET,
    )


async def put_scoped_task_cap(
    user_id: str,
    scope_kind: str,
    scope_id: str,
    cap_usd: float | Decimal,
) -> dict[str, Any]:
    if scope_kind not in ("workspace", "thread"):
        raise ValueError("scope_kind must be 'workspace' or 'thread'")
    cap_dec = Decimal(str(cap_usd))
    if cap_dec <= 0:
        raise ValueError("cap_usd must be > 0")
    if not await verify_task_cap_scope_owner(user_id, scope_kind, scope_id):
        raise ValueError(f"{scope_kind} {scope_id} does not belong to user {user_id}")
    row = await upsert_task_cap(user_id, scope_kind, scope_id, cap_dec)
    return {
        "scope_kind": row["scope_kind"],
        "scope_id": str(row["scope_id"]),
        "cap_usd": float(Decimal(str(row["cap_usd"]))),
    }


async def remove_scoped_task_cap(user_id: str, scope_kind: str, scope_id: str) -> bool:
    return await delete_task_cap(user_id, scope_kind, scope_id)
