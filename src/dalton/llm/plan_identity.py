"""Read real account email and plan display name for Dalton OAuth subscriptions.

Triggered lazily from ``read_route_oauth_connection`` (never inside the token
refresh path, which runs under tight single-use refresh deadlines). Results are
cached per connection with a Redis ``SET NX`` mark (24h after success, 10m
after failure) and persisted with a refresh-token compare-and-update guard
that leaves ``updated_at``, ``account_id``, tokens, and health flags alone.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from .providers.antigravity.client import (
    ANTIGRAVITY_DEFAULT_BASE_URL,
    ANTIGRAVITY_USER_AGENT,
)
from .providers.antigravity.oauth import ANTIGRAVITY_PROVIDER
from .providers.claude_oauth.client import CLAUDE_PROVIDER, _ANTHROPIC_OAUTH_BETA
from .providers.xai_grok.oauth import XAI_PROVIDER, XAI_PROXY_BASE_URL, xai_cli_headers

logger = logging.getLogger(__name__)

CLAUDE_PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
ANTIGRAVITY_LOAD_CODE_ASSIST_URL = f"{ANTIGRAVITY_DEFAULT_BASE_URL}/v1internal:loadCodeAssist"
XAI_SETTINGS_URL = f"{XAI_PROXY_BASE_URL.rstrip('/')}/settings"

IDENTITY_TIMEOUT_S = 4.0
SUCCESS_MARK_TTL_S = 86_400  # 24h
FAILURE_MARK_TTL_S = 600  # 10m


@dataclass(frozen=True)
class PlanIdentity:
    email: str | None = None
    plan_type: str | None = None


def _clean_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def parse_claude_identity(payload: Any) -> PlanIdentity:
    if not isinstance(payload, Mapping) or not isinstance(payload.get("account"), Mapping):
        raise ValueError("unexpected Claude profile payload")
    account = payload["account"]
    org = payload.get("organization") if isinstance(payload.get("organization"), Mapping) else {}
    email = _clean_str(account.get("email"))
    plan_type = _clean_str(org.get("plan_display_name"))
    if not plan_type:
        if account.get("has_claude_max") is True:
            plan_type = "Max"
        elif account.get("has_claude_pro") is True:
            plan_type = "Pro"
    return PlanIdentity(email=email, plan_type=plan_type)


async def read_claude_identity(
    access_token: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> PlanIdentity:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "anthropic-beta": _ANTHROPIC_OAUTH_BETA,
        "Accept": "application/json",
    }
    if client is not None:
        resp = await client.get(CLAUDE_PROFILE_URL, headers=headers)
    else:
        async with httpx.AsyncClient(timeout=IDENTITY_TIMEOUT_S) as new_client:
            resp = await new_client.get(CLAUDE_PROFILE_URL, headers=headers)
    resp.raise_for_status()
    return parse_claude_identity(resp.json())


def parse_antigravity_identity(payload: Any) -> PlanIdentity:
    if not isinstance(payload, Mapping) or ("currentTier" not in payload and "paidTier" not in payload):
        raise ValueError("unexpected Antigravity loadCodeAssist payload")
    paid_tier = payload.get("paidTier") if isinstance(payload.get("paidTier"), Mapping) else {}
    return PlanIdentity(email=None, plan_type=_clean_str(paid_tier.get("name")))


async def read_antigravity_identity(
    access_token: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> PlanIdentity:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "User-Agent": ANTIGRAVITY_USER_AGENT,
        "Accept": "application/json",
    }
    body = {"metadata": {"ideType": "ANTIGRAVITY"}}
    if client is not None:
        resp = await client.post(ANTIGRAVITY_LOAD_CODE_ASSIST_URL, headers=headers, json=body)
    else:
        async with httpx.AsyncClient(timeout=IDENTITY_TIMEOUT_S) as new_client:
            resp = await new_client.post(ANTIGRAVITY_LOAD_CODE_ASSIST_URL, headers=headers, json=body)
    resp.raise_for_status()
    return parse_antigravity_identity(resp.json())


def parse_xai_identity(payload: Any) -> PlanIdentity:
    if not isinstance(payload, Mapping) or "subscription_tier_display" not in payload:
        raise ValueError("unexpected xAI settings payload")
    return PlanIdentity(email=None, plan_type=_clean_str(payload.get("subscription_tier_display")))


async def read_xai_identity(
    access_token: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> PlanIdentity:
    headers = xai_cli_headers(access_token)
    if client is not None:
        resp = await client.get(XAI_SETTINGS_URL, headers=headers)
    else:
        async with httpx.AsyncClient(timeout=IDENTITY_TIMEOUT_S) as new_client:
            resp = await new_client.get(XAI_SETTINGS_URL, headers=headers)
    resp.raise_for_status()
    return parse_xai_identity(resp.json())


PlanIdentityReader = Callable[[str], Awaitable[PlanIdentity]]

#: Provider slug -> reader returning real email and plan display name.
PLAN_IDENTITY_READERS: dict[str, PlanIdentityReader] = {
    CLAUDE_PROVIDER: read_claude_identity,
    ANTIGRAVITY_PROVIDER: read_antigravity_identity,
    XAI_PROVIDER: read_xai_identity,
}


def _identity_stamp(row: Mapping[str, Any]) -> str:
    # Prefer created_at when present; updated_at also distinguishes in-place reconnects
    # while update_oauth_plan_identity never mutates it.
    acct = str(row.get("account_id") or "")
    created = row.get("created_at")
    updated = row.get("updated_at")
    c_str = created.isoformat() if isinstance(created, datetime) else str(created or "")
    u_str = updated.isoformat() if isinstance(updated, datetime) else str(updated or "")
    return f"{acct}:{c_str}:{u_str}"


async def update_oauth_plan_identity(
    owner_user_id: str,
    provider: str,
    *,
    expected_refresh_token: str,
    email: str | None,
    plan_type: str | None,
) -> bool:
    """Update only ``email`` (when non-None) and ``plan_type`` if the refresh token still matches."""
    from src.config.encryption import get_encryption_key
    from src.server.database.pool import get_db_connection

    enc_key = get_encryption_key()
    async with get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE user_oauth_tokens
                SET email = COALESCE(%s, email),
                    plan_type = %s
                WHERE user_id = %s AND provider = %s
                  AND pgp_sym_decrypt(refresh_token, %s) = %s
                """,
                (
                    email,
                    plan_type,
                    owner_user_id,
                    provider,
                    enc_key,
                    expected_refresh_token,
                ),
            )
            return cur.rowcount > 0


async def refresh_oauth_plan_identity(
    user_id: str,
    provider: str,
    row: Mapping[str, Any] | None,
    *,
    owner_user_id: str,
) -> dict[str, Any] | None:
    """Best-effort refresh of ``email`` and ``plan_type`` for a healthy registered connection.

    Never raises and never alters credential/health fields. Skips entirely when
    Redis is unavailable or already holds a recent mark for this connection.
    """
    if row is None:
        return None
    base = dict(row)
    reader = PLAN_IDENTITY_READERS.get(provider)
    if reader is None or base.get("needs_reauth_at") is not None:
        return base

    try:
        from src.utils.cache.redis_cache import get_cache_client

        cache = get_cache_client()
        if not cache.enabled or not cache.client:
            return base
        mark_key = f"plan_identity:{owner_user_id}:{provider}:{_identity_stamp(base)}"
        acquired = await cache.client.set(mark_key, "1", nx=True, ex=FAILURE_MARK_TTL_S)
        if not acquired:
            return base
    except Exception as exc:
        logger.debug("[plan_identity] %s mark skipped: %s", provider, type(exc).__name__)
        return base

    try:
        from src.server.database.oauth_tokens import get_oauth_tokens

        async with asyncio.timeout(IDENTITY_TIMEOUT_S):
            tokens = await get_oauth_tokens(user_id, provider, owner_user_id=owner_user_id)
            access_token = (tokens or {}).get("access_token") if isinstance(tokens, Mapping) else None
            refresh_token = (tokens or {}).get("refresh_token") if isinstance(tokens, Mapping) else None
            if not access_token or not refresh_token:
                return base
            identity = await reader(str(access_token))
            updated = await update_oauth_plan_identity(
                owner_user_id,
                provider,
                expected_refresh_token=str(refresh_token),
                email=identity.email,
                plan_type=identity.plan_type,
            )
            await cache.client.set(mark_key, "1", ex=SUCCESS_MARK_TTL_S)
            if updated:
                if identity.email is not None:
                    base["email"] = identity.email
                base["plan_type"] = identity.plan_type
    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        logger.warning(
            "[plan_identity] %s identity unread for owner=%s: %s",
            provider,
            owner_user_id,
            status or type(exc).__name__,
        )
    return base
