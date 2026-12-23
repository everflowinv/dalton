"""Dalton budget gate hooks: runtime gate builder, admission check, and startup wiring verification (P0.8 §2, §7, §8, P0N.6, G1)."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterator, Optional

from fastapi import HTTPException
import psycopg
from psycopg.rows import dict_row

from src.config.env import HOST_MODE, USD_TO_CREDITS_RATE
from src.dalton.budget.port import (
    LOCAL_PORT,
    format_daily_limit_cooldown_message,
    format_personal_api_cap_exhausted_message,
    resolve_daily_limit_cooldown_locale,
)
from src.dalton.budget.service import (
    _local_day_bounds,
    is_notional_daily_cap_exhausted,
    reconcile_and_summarize_day,
    resolve_user_budget_config,
)
from src.dalton.database.budget import (
    acquire_budget_advisory_lock,
    fetch_personal_api_spend_today,
)
from src.dalton.llm import role_policy
from src.dalton.llm.role_policy import DaltonStartupConfigError
from src.dalton.budget_constants import BUDGET_ADMISSION_FLOOR_USD
from src.dalton.settings import (
    get_dalton_settings,
    is_dalton_budget_gate_enabled,
)
from harness.agent.middleware.credit_gate import CreditGateState
from src.dalton.budget.lease import DaltonCreditLease
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

_WARNED_GATE_DISABLED = False


@dataclass(frozen=True)
class CredentialAdmissionInfo:
    """Credential ownership & pricing facts known before admission (§4.1)."""

    credential_scope: str = "team"
    billing_type: str = "platform"
    priced: bool = True


_CURRENT_CREDENTIAL_ADMISSION: contextvars.ContextVar[
    CredentialAdmissionInfo | None
] = contextvars.ContextVar("dalton_credential_admission", default=None)


def current_credential_admission_info() -> CredentialAdmissionInfo | None:
    """Return the active turn's pre-resolved credential admission info, if bound."""
    return _CURRENT_CREDENTIAL_ADMISSION.get()


@contextlib.contextmanager
def credential_admission_context(
    info: CredentialAdmissionInfo | None,
) -> Iterator[CredentialAdmissionInfo | None]:
    """Bind pre-resolved credential ownership/pricing onto the current admission call."""
    token = _CURRENT_CREDENTIAL_ADMISSION.set(info)
    try:
        yield info
    finally:
        _CURRENT_CREDENTIAL_ADMISSION.reset(token)


def is_model_priced_for_personal_cap(
    model_name: str | None,
    *,
    billing_type: str = "byok",
    pricing_model_id: str | None = None,
    pricing_provider: str | None = None,
) -> bool:
    """Return True when the model has a listed cash pricing card (same rule as PricingResolver)."""
    name = str(model_name or "").strip()
    if not name and not pricing_model_id:
        return False
    from src.utils.tracking.core import PricingResolver

    record: dict[str, Any] = {
        "model_name": name or str(pricing_model_id or ""),
        "served_model": None,
        "pricing_model_id": pricing_model_id,
        "pricing_provider": pricing_provider,
        "usage": {},
        "billing_type": billing_type,
        "started_at": None,
        "timestamp": "",
        "run_id": "",
        "parent_run_id": None,
    }
    card, listed = PricingResolver().card_for(record)
    return bool(listed and card is not None)


def admission_info_for_client(
    llm: Any,
    model_name: str | None = None,
) -> CredentialAdmissionInfo:
    """Derive ``CredentialAdmissionInfo`` from a built LLM client's stamped metadata."""
    from src.dalton.llm.client_identity import extract_client_billing_identity

    identity = extract_client_billing_identity(llm) if llm is not None else {}
    raw_scope = str(identity.get("credential_scope") or "team").strip().lower()
    scope = "personal" if raw_scope == "personal" else "team"
    b_type = str(identity.get("billing_type") or "platform").strip().lower() or "platform"
    if scope == "personal" and b_type == "byok":
        priced = is_model_priced_for_personal_cap(
            model_name,
            billing_type=b_type,
            pricing_model_id=identity.get("pricing_model_id"),
            pricing_provider=identity.get("pricing_provider"),
        )
    else:
        priced = True
    return CredentialAdmissionInfo(
        credential_scope=scope,
        billing_type=b_type,
        priced=priced,
    )


@contextlib.contextmanager
def admission_context_for_config(config: Any) -> Iterator[CredentialAdmissionInfo]:
    """Bind admission context derived from an already-resolved ``AgentConfig``."""
    llm = getattr(config, "llm_client", None)
    model_name = getattr(getattr(config, "llm", None), "name", None)
    info = admission_info_for_client(llm, model_name=model_name)
    with credential_admission_context(info):
        yield info


async def admit_resolved_config(user_id: str, config: Any) -> None:
    """The check a message meets before its turn, for a call nobody typed. Raises as that does."""
    from src.server.dependencies.usage_limits import enforce_credit_limit
    from src.server.services.llm.clients import is_own_key_turn

    with admission_context_for_config(config):
        await enforce_credit_limit(user_id, byok=is_own_key_turn(config))


def bind_run_gate_builder(builder: Any, config: Any) -> Any:
    """Wrap ``build_run_credit_gate`` so it runs inside ``admission_context_for_config(config)``."""

    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        with admission_context_for_config(config):
            return builder(*args, **kwargs)

    return _wrapped


async def resolve_credential_admission_info(
    user_id: str | None,
    model_name: str | None,
    *,
    ignore_custom_models: bool = False,
) -> CredentialAdmissionInfo:
    """Resolve ``CredentialAdmissionInfo`` for ``(user_id, model_name)`` via ``resolve_credential_owner``."""
    from src.dalton.company_identity import is_company_system_user
    from src.dalton.credentials import get_team_credential_owner_id
    from src.dalton.personal_credentials import resolve_credential_owner

    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid) or get_team_credential_owner_id() is None:
        return CredentialAdmissionInfo(credential_scope="team", billing_type="platform", priced=True)

    target = str(model_name or "").strip()
    if not target:
        return CredentialAdmissionInfo(credential_scope="team", billing_type="platform", priced=True)

    try:
        from src.llms.llm import LLM as LLMFactory
        from src.server.services.llm.user_models import ModelSource, classify_model

        mc = LLMFactory.get_model_config()
        source, model_entry = await classify_model(
            uid,
            target,
            ignore_custom_models=ignore_custom_models,
        )
        if source == ModelSource.UNKNOWN or not isinstance(model_entry, dict) or not model_entry:
            return CredentialAdmissionInfo(credential_scope="team", billing_type="platform", priced=True)
        provider = str(model_entry.get("provider") or "").strip()
        owner = await resolve_credential_owner(
            uid,
            provider,
            model_entry=model_entry,
            model_config=mc,
            ignore_custom_models=ignore_custom_models,
        )
        scope = "personal" if owner.owner_kind == "personal" else "team"
        b_type = str(owner.billing_type or "platform").strip().lower() or "platform"
        priced = True
        if scope == "personal" and b_type == "byok":
            priced = is_model_priced_for_personal_cap(
                target,
                billing_type=b_type,
                pricing_model_id=(
                    str(model_entry.get("model_id") or "").strip() or None
                ),
                pricing_provider=(
                    str(model_entry.get("provider") or "").strip() or None
                ),
            )
        return CredentialAdmissionInfo(
            credential_scope=scope,
            billing_type=b_type,
            priced=priced,
        )
    except Exception as exc:
        logger.debug(
            "[DaltonBudget] pre-admission credential resolution fallback to team for user=%s model=%s: %s",
            uid,
            target,
            exc,
        )
        return CredentialAdmissionInfo(credential_scope="team", billing_type="platform", priced=True)


@contextlib.asynccontextmanager
async def automation_admission_context(user_id: str | None, firing: Any):
    """Pre-resolve target model ownership for an automation firing before admission (§4.1 #2).

    Reuses the execution path's exact model selection (``resolve_automation_probe_model``)
    and ``llm_model_system_only`` flag so admission and execution pick the same route.
    """
    from src.dalton.company_identity import is_company_system_user
    from src.dalton.credentials import get_team_credential_owner_id
    from src.dalton.services.automation_subscription_fallback import (
        resolve_automation_probe_model,
    )

    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid) or get_team_credential_owner_id() is None:
        info = CredentialAdmissionInfo(credential_scope="team", billing_type="platform", priced=True)
        with credential_admission_context(info):
            yield info
        return

    automation = getattr(firing, "automation", None) or {}
    use_snapshot = bool(getattr(firing, "has_model_snapshot", False))
    exec_model = (
        getattr(firing, "llm_model", None)
        if use_snapshot
        else (automation.get("llm_model") if isinstance(automation, dict) else None)
    )
    system_only = (
        bool(getattr(firing, "llm_model_system_only", False))
        if use_snapshot
        else bool(
            (automation.get("metadata") or {}).get("llm_model_system_only")
            if isinstance(automation, dict)
            else False
        )
    )
    target_model, _, _ = await resolve_automation_probe_model(
        uid,
        exec_model,
        ignore_custom_models=system_only,
    )
    info = await resolve_credential_admission_info(
        uid,
        target_model,
        ignore_custom_models=system_only,
    )
    with credential_admission_context(info):
        yield info


def build_personal_api_budget_429(
    cap_usd: Decimal,
    spent_usd: Decimal,
    *,
    retry_after: int = 3600,
    locale: str | None = None,
) -> HTTPException:
    """Single HTTP 429 payload constructor for personal API daily cap exhaustion."""
    rate = Decimal(str(USD_TO_CREDITS_RATE))
    msg = format_personal_api_cap_exhausted_message(cap_usd, spent_usd, locale)
    used_credits = int(spent_usd * rate)
    limit_credits = int(cap_usd * rate)
    return HTTPException(
        status_code=429,
        detail={
            "message": msg,
            "type": "dalton_personal_api_budget",
            "limit_kind": "personal_api",
            "spent_usd": float(spent_usd),
            "cap_usd": float(cap_usd),
            "used_credits": used_credits,
            "credit_limit": limit_credits,
            "remaining_credits": 0,
            "outstanding_debt": 0,
            "retry_after": retry_after,
        },
        headers={
            "Retry-After": str(retry_after),
            "X-RateLimit-Limit": str(limit_credits),
            "X-RateLimit-Remaining": "0",
        },
    )


async def check_personal_api_budget_admission(
    user_id: str,
) -> tuple[bool, Decimal | None, Decimal, int]:
    """DB-authoritative personal API daily cap check shared by chat, automations, and complete.

    Returns ``(admitted, cap_usd, spent_usd, retry_after_seconds)`` at full Decimal precision.
    ``cap_usd is None`` means unlimited (always admitted).
    """
    async with get_db_connection() as conn:
        async with conn.transaction():
            cfg = await resolve_user_budget_config(conn, user_id)
            b_day, day_start_utc, day_end_utc, retry_after = _local_day_bounds(cfg["timezone"])
            cap_usd: Decimal | None = cfg.get("personal_api_daily_cap_usd")
            if cap_usd is None:
                return True, None, Decimal("0"), retry_after
            await acquire_budget_advisory_lock(conn, user_id, b_day)
            spend_info = await fetch_personal_api_spend_today(
                conn, user_id, day_start_utc, day_end_utc
            )
            spent_usd = Decimal(str(spend_info.get("total_usd") or "0"))
            return spent_usd < cap_usd, cap_usd, spent_usd, retry_after


def local_gate_enabled(*, include_personal: bool = False) -> bool:
    """Return True when running in OSS mode with `DALTON_BUDGET_GATE=1` (R2-6).

    When ``include_personal=True``, also returns True in OSS mode for personal-scoped
    turns so personal API caps still apply when the team budget gate is disabled.
    """
    global _WARNED_GATE_DISABLED
    if HOST_MODE != "oss":
        return False
    if is_dalton_budget_gate_enabled():
        return True
    if include_personal:
        info = current_credential_admission_info()
        if info is not None and info.credential_scope == "personal":
            return True
    if not _WARNED_GATE_DISABLED:
        _WARNED_GATE_DISABLED = True
        logger.warning(
            "[DaltonBudget] 本地预算闸门未启用 (DALTON_BUDGET_GATE != 1); "
            "daily USD cap enforcement is currently inactive."
        )
    return False


def build_local_run_gate(
    user_id: Optional[str],
    run_id: str,
    token_callback: Any,
    tool_tracker: Any = None,
    model_name: Optional[str] = None,
    is_byok: bool = False,
    *,
    sender: Optional[str] = None,
    is_unattended_fallback: bool = False,
    initial_verdict: Any = None,
    dormant_until_cash_fallback: bool = False,
    unattended_fallback_model: Optional[str] = None,
    credential_scope: Optional[str] = None,
    enforce_team_cash: Optional[bool] = None,
    kind: str = "run",
) -> Optional[CreditGateState]:
    """Construct a `CreditGateState` bound to `LOCAL_PORT` with a `DaltonCreditLease` (P0.8 §2)."""
    if not user_id:
        return None
    ctx_info = current_credential_admission_info()
    eff_scope = (
        credential_scope
        if credential_scope is not None
        else (ctx_info.credential_scope if ctx_info is not None else None)
    )
    eff_enforce_team = (
        bool(enforce_team_cash)
        if enforce_team_cash is not None
        else bool(
            local_gate_enabled() or is_unattended_fallback or initial_verdict is not None
        )
    )
    lease = DaltonCreditLease(
        recorded_as=user_id,
        sender=sender or user_id,
        run_ref=run_id,
        port=LOCAL_PORT,
        is_byok=is_byok,
        is_unattended_fallback=bool(is_unattended_fallback),
        dormant_until_cash_fallback=bool(dormant_until_cash_fallback and not is_unattended_fallback),
        unattended_fallback_model=(
            str(unattended_fallback_model).strip() or None
            if unattended_fallback_model
            else None
        ),
        credential_scope=eff_scope,
        enforce_team_cash=eff_enforce_team,
    )
    if initial_verdict is not None:
        lease._record(initial_verdict)
    return CreditGateState(
        run_ref=run_id,
        kind=kind,
        port=LOCAL_PORT,
        lease=lease,
        tracker=token_callback,
        tool_tracker=tool_tracker,
        rate_multiplier=1.0,
    )


def maybe_build_local_run_gate(
    recorded_as: Optional[str],
    run_id: str,
    token_callback: Any,
    tool_tracker: Any = None,
    model_name: Optional[str] = None,
    is_byok: bool = False,
    *,
    sender: Optional[str] = None,
    is_unattended_fallback: bool = False,
    initial_verdict: Any = None,
    dormant_until_cash_fallback: bool = False,
    unattended_fallback_model: Optional[str] = None,
    kind: str = "run",
) -> Optional[CreditGateState]:
    """Select and construct a Dalton local/personal/dormant run gate when active, else None."""
    if dormant_until_cash_fallback:
        return build_local_run_gate(
            recorded_as,
            run_id,
            token_callback,
            tool_tracker,
            model_name,
            is_byok,
            sender=sender,
            is_unattended_fallback=False,
            initial_verdict=None,
            dormant_until_cash_fallback=True,
            kind=kind,
        )
    if (
        local_gate_enabled(include_personal=True)
        or is_unattended_fallback
        or initial_verdict is not None
    ):
        return build_local_run_gate(
            recorded_as,
            run_id,
            token_callback,
            tool_tracker,
            model_name,
            is_byok,
            sender=sender,
            is_unattended_fallback=is_unattended_fallback,
            initial_verdict=initial_verdict,
            dormant_until_cash_fallback=False,
            unattended_fallback_model=unattended_fallback_model,
            kind=kind,
        )
    return None


async def enforce_local_admission(user_id: str, byok: bool = False) -> None:
    """Fail-closed admission check before starting or resuming a run (P0.8 §7, P0N.6 §3, G1.1).

    Even when the main model uses OAuth/BYOK (`byok=True`), subagents and background tasks
    in the same turn consume cash budget (L24). Therefore, `byok` never skips admission.
    Raises 429 (`dalton_daily_budget`) when `available < admission_floor_usd`,
    or 503 (`service_unavailable`) on DB error.
    """
    if not user_id:
        return

    rate = Decimal(str(USD_TO_CREDITS_RATE))
    admission_info = current_credential_admission_info()
    if admission_info is not None and admission_info.credential_scope == "personal":
        if admission_info.billing_type == "oauth":
            return
        if admission_info.billing_type == "byok":
            if not admission_info.priced:
                return
            try:
                admitted, cap_usd, spent_usd, retry_after = (
                    await check_personal_api_budget_admission(user_id)
                )
            except Exception as exc:
                logger.error(
                    "[DaltonBudget] personal API admission check DB failure: %s",
                    exc,
                    exc_info=True,
                )
                raise HTTPException(
                    status_code=503,
                    detail={
                        "message": "Service temporarily unavailable. Please try again shortly.",
                        "type": "service_unavailable",
                        "retry_after": 30,
                    },
                    headers={"Retry-After": "30"},
                ) from exc
            if not admitted and cap_usd is not None:
                locale = await resolve_daily_limit_cooldown_locale(user_id)
                raise build_personal_api_budget_429(
                    cap_usd,
                    spent_usd,
                    retry_after=retry_after,
                    locale=locale,
                )
            return

    floor_usd = Decimal(str(BUDGET_ADMISSION_FLOOR_USD))

    try:
        async with get_db_connection() as conn:
            async with conn.transaction():
                summary = await reconcile_and_summarize_day(conn, user_id)
    except Exception as exc:
        logger.error("[DaltonBudget] admission check DB failure: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=503,
            detail={
                "message": "Service temporarily unavailable. Please try again shortly.",
                "type": "service_unavailable",
                "retry_after": 30,
            },
            headers={"Retry-After": "30"},
        ) from exc

    decs = summary["_decimals"]
    cap_usd = decs["cap_usd"]
    spent_usd = decs["spent_usd"]
    available = cap_usd - spent_usd
    configured = bool(summary.get("configured", True))

    cash_exhausted = not configured or available <= Decimal("0") or available < floor_usd
    notional_exhausted = (not cash_exhausted) and is_notional_daily_cap_exhausted(summary)

    if cash_exhausted or notional_exhausted:
        locale = await resolve_daily_limit_cooldown_locale(user_id)
        msg = format_daily_limit_cooldown_message(locale)
        if cash_exhausted:
            limit_kind = "cash"
            used_credits = int(spent_usd * rate)
            limit_credits = int(cap_usd * rate)
        else:
            limit_kind = "notional"
            raw_notional_used = (
                decs["subscription_notional_usd"]
                if "subscription_notional_usd" in decs
                else Decimal(str(summary.get("subscription_notional_usd") or "0"))
            )
            raw_notional_cap = (
                decs["notional_cap_usd"]
                if "notional_cap_usd" in decs and decs["notional_cap_usd"] is not None
                else Decimal(str(summary.get("notional_cap_usd") or "0"))
            )
            used_credits = int(raw_notional_used * rate)
            limit_credits = int(raw_notional_cap * rate)
        rem_credits = max(0, limit_credits - used_credits)
        retry_after = int(summary.get("retry_after_seconds") or 3600)

        raise HTTPException(
            status_code=429,
            detail={
                "message": msg,
                "type": "dalton_daily_budget",
                "limit_kind": limit_kind,
                "used_credits": used_credits,
                "credit_limit": limit_credits,
                "remaining_credits": rem_credits,
                "outstanding_debt": 0,
                "retry_after": retry_after,
            },
            headers={
                "Retry-After": str(retry_after),
                "X-RateLimit-Limit": str(limit_credits),
                "X-RateLimit-Remaining": str(rem_credits),
            },
        )


async def verify_local_wiring() -> None:
    """Startup assertion for Dalton local budget gate and role policy (P0.8 §8, P0H §4 P3, P0J.J3).

    Raises `DaltonStartupConfigError` (`RolePolicyError` or missing Dalton migration)
    when startup must fail fast; other transient errors (e.g. DB temporarily unreachable)
    propagate as non-`DaltonStartupConfigError` so `setup.py` logs a warning.
    """
    from src.dalton.services.openclaw_admin import init_startup_git_info

    await asyncio.to_thread(init_startup_git_info)
    role_policy.enforce_role_policy_on_startup()

    try:
        if not is_dalton_budget_gate_enabled():
            logger.warning(
                "[DaltonBudget] 本地预算闸门未启用 (DALTON_BUDGET_GATE != 1); "
                "daily USD cap enforcement is currently inactive."
            )
            return

        if USD_TO_CREDITS_RATE != 1000:
            logger.warning(
                "[DaltonBudget] USD_TO_CREDITS_RATE is %s (expected 1000)",
                USD_TO_CREDITS_RATE,
            )
        async with get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT version_num FROM alembic_version_dalton LIMIT 1")
                v_row = await cur.fetchone()
                version_num = (v_row or {}).get("version_num")
                if not version_num:
                    raise DaltonStartupConfigError(
                        "[DaltonBudget] alembic_version_dalton has no version_num; "
                        "run Dalton database migrations before starting with DALTON_BUDGET_GATE=1."
                    )

                await cur.execute("SELECT COUNT(*) AS cnt FROM dalton_budget_config")
                c_row = await cur.fetchone()
                cfg_count = int((c_row or {}).get("cnt") or 0)

                await cur.execute("SELECT COUNT(*) AS cnt FROM dalton_budget_task_caps")
                await cur.fetchone()
                await cur.execute("SELECT COUNT(*) AS cnt FROM dalton_budget_reservations")
                await cur.fetchone()

        default_cap = get_dalton_settings().budget.default_daily_cap_usd
        if cfg_count == 0 and default_cap is None:
            logger.warning(
                "[DaltonBudget] Wiring OK (alembic_version_dalton=%s), but no daily_cap_usd is configured yet (fail-closed until set in Settings).",
                version_num,
            )
        else:
            logger.info(
                "[DaltonBudget] Wiring OK (alembic_version_dalton=%s, configs=%d, default_cap=%s)",
                version_num,
                cfg_count,
                default_cap,
            )
    except DaltonStartupConfigError as exc:
        logger.error("[DaltonBudget] Startup wiring verification failed: %s", exc)
        raise
    except Exception as exc:
        if isinstance(exc, psycopg.errors.UndefinedTable) or getattr(exc, "sqlstate", None) == "42P01":
            logger.error("[DaltonBudget] Startup wiring verification failed: %s", exc)
            raise DaltonStartupConfigError(
                f"[DaltonBudget] Missing Dalton database migration: {exc}"
            ) from exc
        logger.warning("[DaltonBudget] Startup wiring verification failed: %s", exc)
        raise

