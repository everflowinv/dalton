"""LocalBudgetPort compatible with `PlatformCreditGatePort` and `FakePort` (P0.8 §5, P0N.6, G1)."""

from __future__ import annotations

import contextlib
import contextvars
import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Iterator, Literal, Optional

from psycopg.rows import dict_row

from src.config.env import USD_TO_CREDITS_RATE
from src.dalton.budget.service import (
    _local_day_bounds,
    reconcile_and_summarize_day,
    resolve_user_budget_config,
)
from src.dalton.database.budget import (
    acquire_budget_advisory_lock,
    fetch_personal_api_spend_today,
    lookup_run_context,
    release_reservation,
    resolve_effective_task_cap,
)
from src.dalton.budget_constants import BUDGET_LEASE_TTL_SECONDS, BUDGET_RESERVE_CHUNK_USD
from src.dalton.user_locale import (
    card_locale_code,
    default_user_locale,
    resolve_user_locale,
)
from harness.agent.middleware.credit_gate import LeaseVerdict
from src.server.database.pool import get_db_connection
from src.server.database.runs import credit_ledger

logger = logging.getLogger(__name__)

_DAILY_LIMIT_COOLDOWN_ZH = (
    "今日剩余额度不足以开启新一轮对话，额度于每日 00:00（部署时区）重算。如需调整请联系管理员。"
)
_DAILY_LIMIT_COOLDOWN_EN = (
    "Insufficient remaining daily quota to start a new turn. "
    "Quota resets daily at 00:00 (deployment timezone). "
    "Contact an administrator to adjust your limit."
)


def format_daily_limit_cooldown_message(locale: str | None = None) -> str:
    """Return the unified single-sentence bilingual cooldown notice for daily limit blocks."""
    chosen = locale if locale is not None else (default_user_locale() or "en-US")
    if card_locale_code(chosen) == "zh":
        return _DAILY_LIMIT_COOLDOWN_ZH
    return _DAILY_LIMIT_COOLDOWN_EN


async def resolve_daily_limit_cooldown_locale(user_id: str) -> str:
    """Resolve the user's saved account locale on the daily-limit denial slow path."""
    try:
        return await resolve_user_locale(user_id)
    except Exception as exc:
        logger.warning(
            "[DaltonBudget] failed to resolve user locale for %s, falling back to default: %s",
            user_id,
            exc,
        )
        return default_user_locale() or "en-US"


_SUB_CENT_USD = Decimal("0.01")


def format_usd_amount(amount: Decimal) -> str:
    """USD in cents; a positive amount under a cent reads "<$0.01" rather than
    a zero, the same rule as the settings page (``formatSpendUsd``)."""
    if Decimal("0") < amount < _SUB_CENT_USD:
        return "<$0.01"
    return f"${amount:.2f}"


def format_task_cap_exhausted_message(task_cap_usd: Decimal, used_usd: Decimal) -> str:
    return (
        f"本任务预算 {format_usd_amount(task_cap_usd)} 已用完（已用 {format_usd_amount(used_usd)}）。"
        "确认继续请点“继续”，将按新任务重新计额。"
    )


def format_personal_api_cap_exhausted_message(
    cap_usd: Decimal,
    used_usd: Decimal,
    locale: str | None = None,
) -> str:
    """Return bilingual exhaustion notice when a member's own personal API daily cap is reached."""
    cap_str = format_usd_amount(cap_usd)
    used_str = format_usd_amount(used_usd)
    chosen = locale if locale is not None else (default_user_locale() or "en-US")
    if card_locale_code(chosen) == "zh":
        return (
            f"今日个人 API 花费已达上限 {cap_str}（已用 {used_str}），"
            "额度于每日 00:00（部署时区）重算。如需调整可在 设置 → 用量与预算 修改或清空个人上限。"
        )
    return (
        f"Personal API daily spend cap of {cap_str} reached ({used_str} used today). "
        "Quota resets daily at 00:00 (deployment timezone). "
        "Adjust or clear your personal API cap in Settings → Usage & Budget."
    )


def format_unattended_cash_cap_exhausted_message(
    cap_usd: Decimal,
    used_usd: Decimal,
) -> str:
    if cap_usd <= 0:
        return (
            "自动任务的每日现金上限当前为 $0.00（只用订阅额度）。"
            "如需在订阅额度用完后继续按量付费，可在 设置 → 用量与预算 调整「订阅额度用完后，自动任务每天最多花多少现金」。"
        )
    return (
        f"自动任务的每日现金上限 {format_usd_amount(cap_usd)} 已用完（今日已用 {format_usd_amount(used_usd)}）。"
        "可在 设置 → 用量与预算 调高「订阅额度用完后，自动任务每天最多花多少现金」，或等次日重置。"
    )


@dataclass(frozen=True)
class PortAcquireContext:
    """Dalton-internal context carried into ``LocalBudgetPort.acquire`` without changing the upstream protocol."""

    mode: Literal["team", "personal_api"] = "team"
    personal_api_spent_usd: Decimal = Decimal("0")


_PORT_ACQUIRE_CTX: contextvars.ContextVar[PortAcquireContext | None] = (
    contextvars.ContextVar("dalton_port_acquire_ctx", default=None)
)


@contextlib.contextmanager
def port_acquire_context(
    *,
    mode: Literal["team", "personal_api"] = "team",
    personal_api_spent_usd: Decimal = Decimal("0"),
) -> Iterator[PortAcquireContext]:
    """Bind Dalton per-call acquire mode while keeping ``CreditGatePort.acquire`` signature upstream-pure."""
    ctx = PortAcquireContext(
        mode=mode,
        personal_api_spent_usd=(
            personal_api_spent_usd
            if isinstance(personal_api_spent_usd, Decimal)
            else Decimal(str(personal_api_spent_usd))
        ),
    )
    token = _PORT_ACQUIRE_CTX.set(ctx)
    try:
        yield ctx
    finally:
        _PORT_ACQUIRE_CTX.reset(token)


class LocalBudgetPort:
    """Stateless local daily USD budget port backed by Postgres."""

    async def acquire(
        self,
        user_id: str,
        run_ref: str,
        spent_credits: float,
        rate_multiplier: float = 1.0,
        byok: bool = False,
        *,
        is_unattended_fallback: bool = False,
        conn: Any = None,
    ) -> Optional[LeaseVerdict]:
        """Acquire or renew a cash budget lease for `run_ref` (G1.1 / P0N.6).

        Even when the main turn uses an OAuth subscription (`byok=True`), subagents
        on cash models and pay-as-you-go background models share the same lease
        and spend cash credits. Therefore, `byok` never bypasses the daily USD cap.

        When ``conn`` is supplied, executes inside the caller's open transaction
        (e.g., ``START``) so reservation and run persistence commit or roll back
        atomically. Cash-fallback reservations and conversions to cash fallback
        lock, summarize, and write on the existing reservation's original
        ``budget_day``; ordinary leases keep the main-branch current-day behavior.
        """
        lease_ttl = BUDGET_LEASE_TTL_SECONDS
        rate = Decimal(str(USD_TO_CREDITS_RATE))

        async def _probe_unattended_budget_day(db_conn: Any) -> date | None:
            async with db_conn.cursor(row_factory=dict_row) as cur:
                if is_unattended_fallback:
                    await cur.execute(
                        """
                        SELECT budget_day
                        FROM dalton_budget_reservations
                        WHERE run_ref = %s
                        """,
                        (run_ref,),
                    )
                else:
                    await cur.execute(
                        """
                        SELECT budget_day
                        FROM dalton_budget_reservations
                        WHERE run_ref = %s AND is_unattended_fallback = TRUE
                        """,
                        (run_ref,),
                    )
                row = await cur.fetchone()
            if isinstance(row, dict) and isinstance(row.get("budget_day"), date):
                return row["budget_day"]
            return None

        async def _run_in_tx(
            db_conn: Any,
            forced_budget_day: date | None = None,
            *,
            allow_cross_day_retry: bool = True,
        ) -> tuple[Optional[LeaseVerdict], date | None, str | None]:
            acquire_ctx = _PORT_ACQUIRE_CTX.get()
            if acquire_ctx is not None and acquire_ctx.mode == "personal_api":
                personal_spent_usd_reported = max(
                    Decimal("0"),
                    acquire_ctx.personal_api_spent_usd,
                )
                cfg_p = await resolve_user_budget_config(db_conn, user_id)
                personal_cap: Decimal | None = cfg_p.get("personal_api_daily_cap_usd")
                if personal_cap is not None:
                    p_day, p_start_utc, p_end_utc, _ = _local_day_bounds(cfg_p["timezone"])
                    await acquire_budget_advisory_lock(db_conn, user_id, p_day)
                    p_spend_info = await fetch_personal_api_spend_today(
                        db_conn, user_id, p_start_utc, p_end_utc
                    )
                    p_today_db = Decimal(str(p_spend_info.get("total_usd") or "0"))
                    async with db_conn.cursor(row_factory=dict_row) as cur:
                        await cur.execute(
                            """
                            SELECT COALESCE(
                                SUM(dalton_personal_api_usd(token_usage::jsonb)),
                                0
                            ) AS personal_usage_usd
                            FROM conversation_usages
                            WHERE conversation_response_id = %s
                            """,
                            (run_ref,),
                        )
                        pu_row = await cur.fetchone()
                    p_usage_for_run = Decimal(
                        str((pu_row or {}).get("personal_usage_usd") or "0")
                    )
                    p_others = max(Decimal("0"), p_today_db - p_usage_for_run)
                    p_this_run = max(personal_spent_usd_reported, p_usage_for_run)
                    p_total = p_others + p_this_run
                    if p_total >= personal_cap:
                        return (
                            LeaseVerdict(
                                granted=False,
                                ceiling_credits=float(p_this_run * rate),
                                ttl_seconds=float(lease_ttl),
                                generation=1,
                                quota={
                                    "type": "dalton_personal_api_budget",
                                    "limit_kind": "personal_api",
                                    "message": "",
                                    "spent_usd": float(p_total),
                                    "cap_usd": float(personal_cap),
                                },
                            ),
                            None,
                            "personal_api",
                        )
                return (
                    LeaseVerdict(
                        granted=True,
                        ceiling_credits=0.0,
                        ttl_seconds=float(lease_ttl),
                        generation=1,
                    ),
                    None,
                    None,
                )

            spent_usd_reported = max(
                Decimal("0"),
                (Decimal(str(spent_credits)) / rate).quantize(Decimal("0.000001")),
            )

            target_day = (
                forced_budget_day
                if forced_budget_day is not None
                else await _probe_unattended_budget_day(db_conn)
            )
            if target_day is not None:
                summary = await reconcile_and_summarize_day(
                    db_conn, user_id, budget_day=target_day
                )
            else:
                summary = await reconcile_and_summarize_day(db_conn, user_id)
            cfg = await resolve_user_budget_config(db_conn, user_id)
            b_day, _, _, _ = _local_day_bounds(cfg["timezone"], budget_day=target_day)

            # Immutable snapshot of pre-update summary state (never mutate summary["_raw_rows"]).
            rows = summary["_raw_rows"]
            matching_summary_row = next(
                (r for r in rows if str(r["run_ref"]) == str(run_ref)),
                None,
            )

            existing_off_day_row: dict[str, Any] | None = None
            if matching_summary_row is None and target_day is None:
                async with db_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT budget_day, is_unattended_fallback,
                               reserved_usd, observed_usd, task_cap_usd, generation
                        FROM dalton_budget_reservations
                        WHERE run_ref = %s
                        """,
                        (run_ref,),
                    )
                    probed = await cur.fetchone()
                if isinstance(probed, dict):
                    probed_day = probed.get("budget_day")
                    probed_unattended = bool(probed.get("is_unattended_fallback"))
                    # Midnight insert-race guard for cash fallback reservations and conversions:
                    # retry cleanly on the row's original budget_day so at most one day lock is held per tx.
                    if (
                        isinstance(probed_day, date)
                        and probed_day != b_day
                        and (is_unattended_fallback or probed_unattended)
                    ):
                        if allow_cross_day_retry:
                            return None, probed_day, None
                        summary = await reconcile_and_summarize_day(
                            db_conn, user_id, budget_day=probed_day
                        )
                        b_day = probed_day
                        rows = summary["_raw_rows"]
                        matching_summary_row = next(
                            (r for r in rows if str(r["run_ref"]) == str(run_ref)),
                            None,
                        )
                    elif not is_unattended_fallback and not probed_unattended:
                        # Ordinary cross-midnight renewal: keep today's summary (main-branch behavior),
                        # while preserving the existing row's reserved/observed/task_cap/generation state.
                        existing_off_day_row = dict(probed)

            was_in_summary = matching_summary_row is not None
            prev_charge_in_summary = (
                Decimal(str(matching_summary_row["charge_usd"]))
                if matching_summary_row is not None
                else Decimal("0")
            )
            was_unattended_in_summary = bool(
                matching_summary_row is not None
                and matching_summary_row.get("is_unattended_fallback")
            )
            existing_state_row = matching_summary_row or existing_off_day_row
            prev_reserved_usd = (
                Decimal(str(existing_state_row.get("reserved_usd") or "0"))
                if existing_state_row is not None
                else Decimal("0")
            )
            prev_observed_usd = (
                Decimal(str(existing_state_row.get("observed_usd") or "0"))
                if existing_state_row is not None
                else Decimal("0")
            )

            thread_id: str | None = None
            workspace_id: str | None = None
            if matching_summary_row is None:
                if existing_off_day_row is not None:
                    task_cap_usd = (
                        Decimal(str(existing_off_day_row["task_cap_usd"]))
                        if existing_off_day_row.get("task_cap_usd") is not None
                        else None
                    )
                    generation = int(existing_off_day_row.get("generation") or 1)
                else:
                    thread_id, workspace_id = await lookup_run_context(db_conn, run_ref)
                    task_cap_usd = await resolve_effective_task_cap(
                        db_conn,
                        user_id,
                        thread_id,
                        workspace_id,
                        cfg["default_task_cap_usd"],
                    )
                    generation = 1
                async with db_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT COALESCE(
                            SUM(dalton_cash_usd(token_usage::jsonb, total_credits, infrastructure_credits, %s)),
                            0
                        ) AS usage_usd
                        FROM conversation_usages
                        WHERE conversation_response_id = %s
                        """,
                        (rate, run_ref),
                    )
                    u_row = await cur.fetchone()
                usage_for_run = Decimal(str((u_row or {}).get("usage_usd") or "0"))
            else:
                usage_for_run = Decimal(str(matching_summary_row.get("usage_usd") or "0"))
                task_cap_usd = (
                    Decimal(str(matching_summary_row["task_cap_usd"]))
                    if matching_summary_row.get("task_cap_usd") is not None
                    else None
                )
                generation = int(matching_summary_row.get("generation") or 1)

            observed_usd = max(prev_observed_usd, spent_usd_reported)
            reserved_usd = prev_reserved_usd
            eff_unattended = bool(is_unattended_fallback or was_unattended_in_summary)

            decs = summary["_decimals"]
            daily_cap = decs["cap_usd"]
            spent_today = decs["spent_usd"]

            this_floor = max(observed_usd, usage_for_run)
            others = spent_today - prev_charge_in_summary
            daily_cap_for_this_run = daily_cap - others
            available = daily_cap_for_this_run - this_floor

            unattended_cap: Decimal | None = None
            unattended_others = Decimal("0")
            unattended_max_for_this_run: Decimal | None = None
            unattended_available: Decimal | None = None
            if eff_unattended:
                raw_ucap = decs.get(
                    "unattended_cash_cap_usd",
                    cfg.get("unattended_cash_daily_cap_usd"),
                )
                unattended_cap = (
                    Decimal(str(raw_ucap))
                    if raw_ucap is not None
                    else Decimal("0")
                )
                unattended_spent_today = Decimal(
                    str(decs.get("unattended_fallback_spent_usd") or "0")
                )
                prev_unattended = (
                    prev_charge_in_summary
                    if was_unattended_in_summary
                    else Decimal("0")
                )
                unattended_others = unattended_spent_today - prev_unattended
                unattended_max_for_this_run = unattended_cap - unattended_others
                unattended_available = unattended_max_for_this_run - this_floor
                effective_available = min(available, unattended_available)
            else:
                effective_available = available

            chunk_usd = Decimal(str(BUDGET_RESERVE_CHUNK_USD))
            if task_cap_usd is not None:
                task_left = task_cap_usd - this_floor
                grant = min(chunk_usd, effective_available, task_left)
            else:
                task_left = None
                grant = min(chunk_usd, effective_available)

            candidate_reserved = max(reserved_usd, this_floor + grant)
            # When converting a shared normal reservation into unattended cash fallback
            # (or renewing an unattended fallback row), the ENTIRE resulting reservation
            # must fit inside the unattended cash daily cap and total daily cap.
            unattended_whole_fits = (not eff_unattended) or (
                unattended_max_for_this_run is not None
                and candidate_reserved <= unattended_max_for_this_run
            )
            daily_whole_fits = (not eff_unattended) or (
                candidate_reserved <= daily_cap_for_this_run
            )

            if grant > Decimal("0") and unattended_whole_fits and daily_whole_fits:
                new_reserved = candidate_reserved
                async with db_conn.cursor(row_factory=dict_row) as cur:
                    if not was_in_summary:
                        await cur.execute(
                            """
                            INSERT INTO dalton_budget_reservations (
                                user_id, budget_day, run_ref, thread_id, workspace_id,
                                reserved_usd, observed_usd, task_cap_usd, state,
                                generation, expires_at, is_unattended_fallback
                            )
                            VALUES (
                                %s, %s, %s, %s, %s,
                                %s, %s, %s, 'open',
                                1, NOW() + (%s || ' seconds')::interval, %s
                            )
                            ON CONFLICT (run_ref) DO UPDATE
                            SET reserved_usd = GREATEST(dalton_budget_reservations.reserved_usd, EXCLUDED.reserved_usd),
                                observed_usd = GREATEST(dalton_budget_reservations.observed_usd, EXCLUDED.observed_usd),
                                state = CASE
                                    WHEN dalton_budget_reservations.state = 'released' THEN 'open'
                                    ELSE dalton_budget_reservations.state
                                END,
                                is_unattended_fallback = dalton_budget_reservations.is_unattended_fallback OR EXCLUDED.is_unattended_fallback,
                                renewed_at = NOW(),
                                expires_at = EXCLUDED.expires_at,
                                generation = dalton_budget_reservations.generation + 1
                            RETURNING generation
                            """,
                            (
                                user_id,
                                b_day,
                                run_ref,
                                thread_id,
                                workspace_id,
                                new_reserved,
                                observed_usd,
                                task_cap_usd,
                                str(lease_ttl),
                                eff_unattended,
                            ),
                        )
                    else:
                        await cur.execute(
                            """
                            UPDATE dalton_budget_reservations
                            SET reserved_usd = %s,
                                observed_usd = GREATEST(observed_usd, %s),
                                state = CASE WHEN state = 'released' THEN 'open' ELSE state END,
                                is_unattended_fallback = is_unattended_fallback OR %s,
                                renewed_at = NOW(),
                                expires_at = NOW() + (%s || ' seconds')::interval,
                                generation = generation + 1
                            WHERE run_ref = %s
                            RETURNING generation
                            """,
                            (
                                new_reserved,
                                observed_usd,
                                eff_unattended,
                                str(lease_ttl),
                                run_ref,
                            ),
                        )
                    g_row = await cur.fetchone()
                    if g_row and g_row.get("generation") is not None:
                        generation = int(g_row["generation"])

                return (
                    LeaseVerdict(
                        granted=True,
                        ceiling_credits=float(new_reserved * rate),
                        ttl_seconds=float(lease_ttl),
                        generation=generation,
                    ),
                    None,
                    None,
                )

            # Denied: never stamp is_unattended_fallback=TRUE and never leave a phantom $0 row.
            if (was_in_summary or existing_off_day_row is not None) and spent_usd_reported > prev_observed_usd:
                async with db_conn.cursor() as cur:
                    await cur.execute(
                        """
                        UPDATE dalton_budget_reservations
                        SET observed_usd = GREATEST(observed_usd, %s),
                            renewed_at = NOW()
                        WHERE run_ref = %s
                        """,
                        (spent_usd_reported, run_ref),
                    )

            needs_daily_cooldown_msg = False
            spent_reported_out = float(others + this_floor)
            if (
                task_left is not None
                and task_left <= Decimal("0")
                and effective_available > Decimal("0")
                and unattended_whole_fits
            ):
                q_type = "dalton_task_cap"
                msg = format_task_cap_exhausted_message(
                    task_cap_usd or Decimal("0"), this_floor
                )
                cap_val = float(task_cap_usd or Decimal("0"))
            elif (
                eff_unattended
                and (
                    not unattended_whole_fits
                    or (
                        unattended_available is not None
                        and unattended_available <= Decimal("0")
                    )
                )
                and available > Decimal("0")
                and daily_whole_fits
            ):
                q_type = "dalton_daily_budget"
                msg = format_unattended_cash_cap_exhausted_message(
                    unattended_cap or Decimal("0"),
                    unattended_others + this_floor,
                )
                cap_val = float(unattended_cap or Decimal("0"))
                spent_reported_out = float(unattended_others + this_floor)
            else:
                q_type = "dalton_daily_budget"
                needs_daily_cooldown_msg = True
                msg = ""
                cap_val = float(daily_cap)

            quota_payload: dict[str, Any] = {
                "type": q_type,
                "message": msg,
                "spent_usd": spent_reported_out,
                "cap_usd": cap_val,
                "open_reservations_usd": float(decs["open_reserved_usd"]),
            }
            if eff_unattended:
                quota_payload["is_unattended_fallback"] = True
            elif not was_in_summary:
                # Same bookkeeping as before cash fallback existed: a first ordinary
                # lease that is refused still leaves a zero-reserved row, so the run
                # shows in the day's budget detail.
                async with db_conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO dalton_budget_reservations (
                            user_id, budget_day, run_ref, thread_id, workspace_id,
                            reserved_usd, observed_usd, task_cap_usd, state,
                            generation, expires_at
                        )
                        VALUES (%s, %s, %s, %s, %s, 0, %s, %s, 'open', 1,
                                NOW() + (%s || ' seconds')::interval)
                        ON CONFLICT (run_ref) DO NOTHING
                        """,
                        (
                            user_id,
                            b_day,
                            run_ref,
                            thread_id,
                            workspace_id,
                            observed_usd,
                            task_cap_usd,
                            str(lease_ttl),
                        ),
                    )

            return (
                LeaseVerdict(
                    granted=False,
                    ceiling_credits=float(this_floor * rate),
                    ttl_seconds=float(lease_ttl),
                    generation=generation,
                    quota=quota_payload,
                ),
                None,
                "daily_cooldown" if needs_daily_cooldown_msg else None,
            )

        try:
            verdict: Optional[LeaseVerdict] = None
            locale_msg_kind: str | None = None
            if conn is not None:
                verdict, _, locale_msg_kind = await _run_in_tx(
                    conn, allow_cross_day_retry=False
                )
            else:
                forced_day: date | None = None
                for attempt in range(2):
                    async with get_db_connection() as db_conn:
                        async with db_conn.transaction():
                            verdict, retry_day, locale_msg_kind = await _run_in_tx(
                                db_conn,
                                forced_budget_day=forced_day,
                                allow_cross_day_retry=(attempt == 0),
                            )
                            if retry_day is None:
                                break
                            forced_day = retry_day

            if (
                verdict is not None
                and locale_msg_kind is not None
                and verdict.quota is not None
            ):
                locale = await resolve_daily_limit_cooldown_locale(user_id)
                if locale_msg_kind == "personal_api":
                    verdict.quota["message"] = format_personal_api_cap_exhausted_message(
                        Decimal(str(verdict.quota.get("cap_usd") or "0")),
                        Decimal(str(verdict.quota.get("spent_usd") or "0")),
                        locale,
                    )
                else:
                    verdict.quota["message"] = format_daily_limit_cooldown_message(locale)
            return verdict
        except Exception as exc:
            logger.error("[DaltonBudget] acquire failed for run_ref=%s: %s", run_ref, exc, exc_info=True)
            return None

    async def release(
        self,
        user_id: str,
        run_ref: str,
        generation: Optional[int] = None,
        *,
        clear_unattended_fallback: bool = False,
    ) -> None:
        try:
            async with get_db_connection() as conn:
                async with conn.transaction():
                    if clear_unattended_fallback:
                        await release_reservation(
                            conn,
                            run_ref,
                            generation=generation,
                            clear_unattended_fallback=True,
                        )
                    else:
                        await release_reservation(conn, run_ref, generation=generation)
                    # Trigger a lazy reconcile right away if usage was already settled
                    await reconcile_and_summarize_day(conn, user_id)
        except Exception as exc:
            logger.warning("[DaltonBudget] release failed for run_ref=%s: %s", run_ref, exc)

    async def account_refusal(self, user_id: str) -> Optional[BaseException]:
        """Dalton has no account suspension: an account always may work.

        The upstream gate asks this at every model boundary (sync17); without it
        each boundary logged a caught AttributeError."""
        return None

    def tool_credits(self, usage: dict[str, int]) -> float:
        """Tool usage is not charged against the Dalton budget (unchanged from
        before sync17); the budget counts model spend only."""
        return 0.0

    async def capability(self) -> Optional[dict]:
        return {
            "enabled": True,
            "lease_ttl_seconds": BUDGET_LEASE_TTL_SECONDS,
            "mode": "dalton-local",
        }

    async def heartbeat(
        self,
        kind: credit_ledger.RunKind,
        run_ref: str,
        credits: float,
    ) -> Optional[bool]:
        return await credit_ledger.heartbeat(kind, run_ref, credits)


LOCAL_PORT = LocalBudgetPort()
