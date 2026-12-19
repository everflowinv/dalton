"""Billing identity stamped on an LLM client by ``LLM.get_llm()`` (one reader for sender and admission)."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

_FIELDS = ("pricing_model_id", "pricing_provider", "billing_type", "credential_scope")


def extract_client_billing_identity(llm: Any) -> dict[str, str]:
    """Non-empty billing identity & ``credential_scope`` fields from client metadata."""
    meta = getattr(llm, "metadata", None)
    if not isinstance(meta, dict):
        meta = getattr(getattr(llm, "bound", None), "metadata", None)
    if not isinstance(meta, dict):
        return {}
    return {k: v for k in _FIELDS if isinstance((v := meta.get(k)), str) and v}


def is_unpriced_call_marker(entry: Mapping[str, Any]) -> bool:
    """Single rule for whether a per-call cost or journal usage dict is unpriced."""
    raw_unpriced = entry.get("unpriced")
    return (
        raw_unpriced is True
        or (isinstance(raw_unpriced, str) and raw_unpriced.strip().lower() == "true")
        or entry.get("pricing_failed") is True
    )


def apply_personal_credential_cost_fields(
    call_cost_record: dict[str, Any],
    record: Mapping[str, Any],
    *,
    billing_type: str,
    call_pricing_failed: bool,
) -> bool:
    """Stamp ``credential_scope`` and personal-BYOK ``unpriced`` onto a priced per-call entry.

    Returns the effective ``call_pricing_failed`` flag (False for unpriced personal BYOK,
    which records ``unpriced=True`` and ``$0`` instead of triggering team pricing-failed floors).
    """
    scope = record.get("credential_scope")
    if isinstance(scope, str) and scope:
        call_cost_record["credential_scope"] = scope
    if call_pricing_failed and scope == "personal" and billing_type == "byok":
        call_cost_record["unpriced"] = True
        return False
    return call_pricing_failed


def split_per_call_cash_and_personal_usd_exact(
    per_call: Any,
) -> tuple[Decimal, Decimal, bool]:
    """Exact Decimal split of ``per_call_costs`` into ``(team_cash_usd, personal_api_usd, has_unpriced_personal)``.

    Matches SQL ``dalton_cash_usd`` (non-OAuth, ``credential_scope='team'``) and
    ``dalton_personal_api_usd`` (``billing_type='byok'``, ``credential_scope='personal'``,
    priced only) with full unrounded precision.
    """
    team_cash = Decimal("0")
    personal_api = Decimal("0")
    has_unpriced_personal = False
    for c in per_call or ():
        if not isinstance(c, Mapping):
            continue
        b_type = str(c.get("billing_type") or "platform").strip().lower()
        scope = str(c.get("credential_scope") or "team").strip().lower()
        raw_cost = c.get("cost")
        cost_dec = Decimal(str(raw_cost)) if raw_cost not in (None, "") else Decimal("0")
        if b_type != "oauth" and scope == "team":
            team_cash += cost_dec
        elif b_type == "byok" and scope == "personal":
            if is_unpriced_call_marker(c):
                has_unpriced_personal = True
            else:
                personal_api += cost_dec
    return team_cash, personal_api, has_unpriced_personal


def split_per_call_cash_and_personal_usd(per_call: Any) -> tuple[float, Decimal]:
    """Split ``per_call_costs`` into ``(team_cash_usd_float, personal_api_usd_decimal)`` for live trackers."""
    team_cash, personal_api, _ = split_per_call_cash_and_personal_usd_exact(per_call)
    return float(team_cash), personal_api


def stamp_client_credential_metadata(
    client: Any,
    *,
    owner_kind: str | None = None,
    owner_user_id: str | None = None,
) -> Any:
    """Stamp ``credential_scope`` and ``credential_owner_id`` onto ``client.metadata``.

    Single stamping entry point for both explicit client builders (``clients.py`` /
    ``personal_credentials.py``) and direct/lazy name-based builds
    (``AgentConfig.get_llm_client``, compaction, web fetch) via ``LLM.get_llm()``.
    Defaults to team/deployment ownership when unset.
    """
    if client is None:
        return None
    from src.dalton.credentials import (
        CREDENTIAL_SCOPE_TEAM,
        get_team_credential_owner_id,
        validate_credential_scope,
    )
    from src.llms.llm import stamp_call_metadata

    scope = validate_credential_scope(owner_kind) if owner_kind is not None else CREDENTIAL_SCOPE_TEAM
    # In multi-user mode default lazy clients to the team owner; in single-user mode
    # leave credential_owner_id unset so callers resolve via credential_user_id(user).
    resolved_owner = (
        owner_user_id if owner_user_id is not None else get_team_credential_owner_id()
    )
    try:
        stamp_call_metadata(
            client,
            credential_scope=scope,
            credential_owner_id=resolved_owner,
        )
    except (AttributeError, TypeError):
        pass
    return client
