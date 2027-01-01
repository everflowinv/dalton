"""
Dalton-owned OAuth routes for Claude, Google Antigravity, Meta Muse, and xAI Grok (P0N.2, G5.2).

Personal routes (mounted at ``/api/v1/oauth`` via ``dalton_router`` — strictly read/write ``CurrentUserId``):
- POST   /api/v1/oauth/claude/initiate
- POST   /api/v1/oauth/claude/callback
- POST   /api/v1/oauth/antigravity/initiate
- POST   /api/v1/oauth/antigravity/poll
- POST   /api/v1/oauth/antigravity/callback  (R6-5 manual URL paste fallback for Docker)
- GET    /api/v1/oauth/antigravity/status
- DELETE /api/v1/oauth/antigravity
- POST   /api/v1/oauth/muse/device/initiate
- POST   /api/v1/oauth/muse/device/poll
- GET    /api/v1/oauth/muse/status
- DELETE /api/v1/oauth/muse
- POST   /api/v1/oauth/xai/device/initiate
- POST   /api/v1/oauth/xai/device/poll
- GET    /api/v1/oauth/xai/status
- DELETE /api/v1/oauth/xai

Team routes (mounted at ``/api/v1/dalton/team-credentials/oauth`` — writes require
``AdminSessionUserId`` / ``require_deployment_admin_session`` and strictly target
``TEAM_CREDENTIAL_OWNER_ID``):
- Same provider paths under ``/api/v1/dalton/team-credentials/oauth/{muse,antigravity,xai}/...``
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from src.dalton.capabilities import CapabilityId, require_capability_dep
from src.dalton.credentials import (
    CREDENTIAL_SCOPE_PERSONAL,
    CREDENTIAL_SCOPE_TEAM,
    TEAM_CREDENTIAL_OWNER_ID,
)
from src.dalton.deployment_credentials.auth import AdminSessionUserId
from src.dalton.llm.providers.antigravity.oauth import (
    ANTIGRAVITY_PROVIDER,
    _current_flow_key as antigravity_current_flow_key,
    _flow_keys as antigravity_flow_keys,
    check_login_complete as antigravity_check_login_complete,
    start_login as antigravity_start_login,
    submit_callback_url as antigravity_submit_callback_url,
)
from src.dalton.llm.providers.claude_oauth.oauth import (
    CLAUDE_PROVIDER,
    ClaudePendingSignIn,
    exchange_code as claude_exchange_code,
)
from src.dalton.llm.providers.muse.oauth import (
    MUSE_PROVIDER,
    get_muse_cached_meta,
    is_invalidated_muse_token,
    is_minted_muse_token,
    poll_device_authorization as muse_poll_device_authorization,
    request_device_code as muse_request_device_code,
    save_minted_credentials as muse_save_minted_credentials,
)
from src.dalton.llm.providers.xai_grok.oauth import (
    MAX_POLL_WAIT_SECONDS as XAI_MAX_POLL_WAIT_SECONDS,
    XAI_PROVIDER,
    poll_device_authorization as xai_poll_device_authorization,
    request_device_code as xai_request_device_code,
    save_xai_tokens,
)
from src.dalton.personal_credentials import (
    bind_oauth_flow_state,
    oauth_pending_scope_suffix,
    verify_oauth_flow_state,
)
from src.server.database.oauth_tokens import (
    connection_change,
    delete_oauth_tokens,
    get_oauth_connection,
)
from src.server.models.oauth import OAuthStatus
from src.server.services.oauth_health import connection_changed
from src.server.utils.api import CurrentUserId

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/oauth",
    tags=["Dalton OAuth"],
    dependencies=[Depends(require_capability_dep(CapabilityId.NATIVE_OAUTH_SYNC))],
)

team_router = APIRouter(
    prefix="/api/v1/dalton/team-credentials/oauth",
    tags=["Dalton Team OAuth"],
    dependencies=[Depends(require_capability_dep(CapabilityId.NATIVE_OAUTH_SYNC))],
)


async def _dalton_oauth_status(
    user_id: str,
    provider: str,
    *,
    owner_user_id: str | None = None,
    merge_team: bool = False,
) -> dict:
    """The connection's status in the unified projection: ``state`` says
    connected / needs_reauth / disconnected, so availability is judged by
    state, never by the presence of a token row."""
    if merge_team:
        from src.dalton.personal_credentials import read_route_oauth_connection

        row = await read_route_oauth_connection(
            user_id, provider, fetch=get_oauth_connection
        )
    else:
        owner = owner_user_id or user_id
        row = await get_oauth_connection(user_id, provider, owner_user_id=owner)
        if row is not None and row.get("needs_reauth_at") is None:
            from src.dalton.llm.plan_identity import refresh_oauth_plan_identity

            row = await refresh_oauth_plan_identity(user_id, provider, row, owner_user_id=owner)
    return OAuthStatus.from_row(row, provider).model_dump()


class AntigravityCallbackRequest(BaseModel):
    callback_input: str


def _pending_key(
    user_id: str,
    kind: str,
    *,
    owner_user_id: str | None = None,
    scope: str = CREDENTIAL_SCOPE_PERSONAL,
) -> str:
    """A pending sign-in's Redis key, isolated by ``(scope, owner_user_id)``."""
    suffix = oauth_pending_scope_suffix(scope, owner_user_id or user_id)
    return f"oauth:{kind}:device:{suffix}"


async def _claim_pending(cache, key: str, raw) -> bool:
    """Take the pending flow (compare-and-delete) so only its poller saves."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "ignore")
    return await cache.claim(key, raw)


# ═══════════════════════════════════════════════════════════════════════════════
# Muse Code OAuth — Device Code Flow
# ═══════════════════════════════════════════════════════════════════════════════


async def _muse_device_initiate_impl(
    actor_user_id: str,
    *,
    owner_user_id: str,
    scope: str,
) -> dict:
    from src.utils.cache.redis_cache import get_cache_client

    cache = get_cache_client()
    if not cache.enabled or not cache.client:
        raise HTTPException(status_code=503, detail="Cache unavailable for OAuth")

    try:
        device = await muse_request_device_code()
    except Exception as e:
        logger.error(f"[oauth] Muse device code request failed: {type(e).__name__}")
        raise HTTPException(status_code=502, detail="Failed to request device code from Meta")

    payload = bind_oauth_flow_state(
        {"device_code": device["device_code"]},
        actor_user_id=actor_user_id,
        owner_user_id=owner_user_id,
        scope=scope,
    )
    await cache.client.set(
        _pending_key(actor_user_id, "muse", owner_user_id=owner_user_id, scope=scope),
        json.dumps(payload),
        ex=max(60, device.get("expires_in", 600)),
    )

    logger.info(
        f"[oauth] Muse device code initiated for actor={actor_user_id} owner={owner_user_id} scope={scope}"
    )
    return {
        "user_code": device["user_code"],
        "verification_url": device["verification_url"],
        "interval": device["interval"],
    }


async def _muse_device_poll_impl(
    actor_user_id: str,
    *,
    owner_user_id: str,
    scope: str,
) -> dict:
    from src.utils.cache.redis_cache import get_cache_client

    cache = get_cache_client()
    if not cache.enabled or not cache.client:
        raise HTTPException(status_code=503, detail="Cache unavailable")

    key = _pending_key(actor_user_id, "muse", owner_user_id=owner_user_id, scope=scope)
    raw = await cache.client.get(key)
    if not raw:
        raise HTTPException(
            status_code=400, detail="No pending Muse authorization. Please initiate again."
        )

    device = json.loads(raw)
    verify_oauth_flow_state(
        device,
        actor_user_id=actor_user_id,
        owner_user_id=owner_user_id,
        scope=scope,
    )

    try:
        result = await muse_poll_device_authorization(device["device_code"])
    except ValueError as e:
        await _claim_pending(cache, key, raw)
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"[oauth] Muse device poll error for user_id={actor_user_id}: {type(e).__name__}")
        raise HTTPException(status_code=502, detail="Failed to poll Meta or mint Muse API key")

    if result is None:
        return {"pending": True}

    try:
        async with connection_change(
            actor_user_id, MUSE_PROVIDER, owner_user_id=owner_user_id
        ) as conn:
            if scope == CREDENTIAL_SCOPE_TEAM:
                from src.dalton.credentials import resolve_credential_write_holder

                await resolve_credential_write_holder(
                    actor_user_id, conn=conn, owner_user_id=owner_user_id
                )
            if not await _claim_pending(cache, key, raw):
                raise HTTPException(
                    status_code=400,
                    detail="The Muse sign-in was cancelled or replaced. Start again.",
                )
            result = await muse_save_minted_credentials(
                actor_user_id, result, conn=conn, owner_user_id=owner_user_id
            )

        logger.info(
            f"[oauth] Muse connected for actor={actor_user_id} owner={owner_user_id} scope={scope}"
        )
        return {
            "success": True,
            "email": result.get("email"),
            "plan_type": result.get("plan_type"),
        }

    except ValueError as e:
        logger.error(f"[oauth] Muse API key mint/save failed for user_id={actor_user_id}: {type(e).__name__}")
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[oauth] Muse token storage failed for user_id={actor_user_id}: {type(e).__name__}")
        raise HTTPException(status_code=400, detail=f"Token storage failed: {type(e).__name__}")


async def _muse_status_impl(
    actor_user_id: str,
    *,
    owner_user_id: str,
    merge_team: bool = False,
) -> dict:
    from src.dalton.personal_credentials import (
        is_caller_admin_for_credential_details,
        redact_team_oauth_connection,
    )
    from src.dalton.settings import is_dalton_auth_enabled

    effective_owner = owner_user_id
    from_team = False
    personal_needs_reauth = False
    row = await get_oauth_connection(
        actor_user_id, MUSE_PROVIDER, owner_user_id=owner_user_id
    )
    if merge_team and is_dalton_auth_enabled():
        personal_healthy = (
            row is not None
            and row.get("needs_reauth_at") is None
            and not is_invalidated_muse_token(row)
            and is_minted_muse_token(row)
        )
        if not personal_healthy:
            team_row = await get_oauth_connection(
                actor_user_id, MUSE_PROVIDER, owner_user_id=TEAM_CREDENTIAL_OWNER_ID
            )
            if team_row is not None and (
                row is None or team_row.get("needs_reauth_at") is None
            ):
                personal_needs_reauth = row is not None
                row = team_row
                effective_owner = TEAM_CREDENTIAL_OWNER_ID
                from_team = True

    is_admin = (
        await is_caller_admin_for_credential_details(actor_user_id)
        if from_team
        else True
    )
    redacted_row = redact_team_oauth_connection(row, is_admin=is_admin) if from_team else row
    if from_team and redacted_row is not None:
        redacted_row = {
            **redacted_row,
            "source": CREDENTIAL_SCOPE_TEAM,
            **({"personal_needs_reauth": True} if personal_needs_reauth else {}),
        }
    st = OAuthStatus.from_row(redacted_row, MUSE_PROVIDER).model_dump()
    if st.get("state") == "connected":
        if row and (is_invalidated_muse_token(row) or not is_minted_muse_token(row)):
            return {
                **st,
                "connected": False,
                "state": "needs_reauth",
                "reconnect_required": True,
                "message": "请重新连接 Muse",
            }
        if is_admin:
            meta = await get_muse_cached_meta(
                actor_user_id, owner_user_id=effective_owner
            )
            if isinstance(meta, dict):
                st = {
                    **st,
                    "is_subs_active": meta.get("is_subs_active"),
                    "subs_tier_name": meta.get("subs_tier_name") or st.get("plan_type"),
                    "subs_usage": meta.get("subs_usage") or {},
                }
    return st


async def _muse_disconnect_impl(
    actor_user_id: str,
    *,
    owner_user_id: str,
    scope: str,
) -> dict:
    from src.utils.cache.redis_cache import get_cache_client

    cache = get_cache_client()
    async with connection_change(
        actor_user_id, MUSE_PROVIDER, owner_user_id=owner_user_id
    ) as conn:
        if scope == CREDENTIAL_SCOPE_TEAM:
            from src.dalton.credentials import resolve_credential_write_holder

            await resolve_credential_write_holder(
                actor_user_id, conn=conn, owner_user_id=owner_user_id, for_disconnect=True
            )
        if getattr(cache, "enabled", False) and getattr(cache, "client", None):
            await cache.client.delete(
                _pending_key(actor_user_id, "muse", owner_user_id=owner_user_id, scope=scope)
            )
        await delete_oauth_tokens(
            actor_user_id, MUSE_PROVIDER, conn=conn, owner_user_id=owner_user_id
        )
    await connection_changed(owner_user_id)
    try:
        if getattr(cache, "enabled", False) and getattr(cache, "client", None):
            await cache.client.delete(f"oauth:muse:meta:{owner_user_id}")
    except Exception:
        pass
    logger.info(
        f"[oauth] Muse disconnected for actor={actor_user_id} owner={owner_user_id} scope={scope}"
    )
    return {"success": True}


@router.post("/muse/device/initiate")
async def muse_device_initiate(user_id: CurrentUserId):
    """Start personal Muse device code flow."""
    return await _muse_device_initiate_impl(
        user_id, owner_user_id=user_id, scope=CREDENTIAL_SCOPE_PERSONAL
    )


@router.post("/muse/device/poll")
async def muse_device_poll(user_id: CurrentUserId):
    """Poll personal Muse device authorization."""
    return await _muse_device_poll_impl(
        user_id, owner_user_id=user_id, scope=CREDENTIAL_SCOPE_PERSONAL
    )


@router.get("/muse/status")
async def muse_status(user_id: CurrentUserId):
    """Return personal Muse connection status (merged with team availability in multi-user mode)."""
    return await _muse_status_impl(user_id, owner_user_id=user_id, merge_team=True)


@router.delete("/muse")
async def muse_disconnect(user_id: CurrentUserId):
    """Delete personal Muse connection and any pending personal sign-in."""
    return await _muse_disconnect_impl(
        user_id, owner_user_id=user_id, scope=CREDENTIAL_SCOPE_PERSONAL
    )


@team_router.post("/muse/device/initiate")
async def team_muse_device_initiate(admin_user_id: AdminSessionUserId):
    """Start team Muse device code flow (admin web session required)."""
    return await _muse_device_initiate_impl(
        admin_user_id, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    )


@team_router.post("/muse/device/poll")
async def team_muse_device_poll(admin_user_id: AdminSessionUserId):
    """Poll team Muse device authorization (admin web session required)."""
    return await _muse_device_poll_impl(
        admin_user_id, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    )


@team_router.get("/muse/status")
async def team_muse_status(admin_user_id: AdminSessionUserId):
    """Return team Muse connection status (admin web session required)."""
    return await _muse_status_impl(admin_user_id, owner_user_id=TEAM_CREDENTIAL_OWNER_ID)


@team_router.delete("/muse")
async def team_muse_disconnect(admin_user_id: AdminSessionUserId):
    """Delete team Muse connection (admin web session required)."""
    return await _muse_disconnect_impl(
        admin_user_id, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Google Antigravity OAuth — browser + loopback redirect + manual paste fallback
# ═══════════════════════════════════════════════════════════════════════════════


async def _antigravity_initiate_impl(
    actor_user_id: str,
    *,
    owner_user_id: str,
    scope: str,
) -> dict:
    try:
        login = await antigravity_start_login(
            actor_user_id, owner_user_id=owner_user_id, scope=scope
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[oauth] Antigravity login start failed for user_id={actor_user_id}: {type(e).__name__}")
        raise HTTPException(status_code=502, detail="Failed to start Google login")

    logger.info(
        f"[oauth] Antigravity login initiated for actor={actor_user_id} owner={owner_user_id} scope={scope} (port {login['port']})"
    )
    return {
        "authorize_url": login["authorize_url"],
        "port": login["port"],
    }


async def _antigravity_poll_impl(
    actor_user_id: str,
    *,
    owner_user_id: str,
    scope: str,
) -> dict:
    try:
        if await antigravity_check_login_complete(
            actor_user_id, owner_user_id=owner_user_id, scope=scope
        ):
            status = await get_oauth_connection(
                actor_user_id, ANTIGRAVITY_PROVIDER, owner_user_id=owner_user_id
            )
            logger.info(
                f"[oauth] Antigravity connected for actor={actor_user_id} owner={owner_user_id} scope={scope}"
            )
            return {
                "success": True,
                "email": (status or {}).get("email"),
                "plan_type": (status or {}).get("plan_type"),
            }
        return {"pending": True}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[oauth] Antigravity poll error for user_id={actor_user_id}: {type(e).__name__}")
        raise HTTPException(status_code=502, detail="Failed to poll login status")


async def _antigravity_callback_impl(
    actor_user_id: str,
    body: AntigravityCallbackRequest,
    *,
    owner_user_id: str,
    scope: str,
) -> dict:
    try:
        return await antigravity_submit_callback_url(
            actor_user_id,
            body.callback_input,
            owner_user_id=owner_user_id,
            scope=scope,
        )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"[oauth] Antigravity callback exchange failed for user_id={actor_user_id}: {type(e).__name__}")
        raise HTTPException(status_code=400, detail=f"Token exchange failed: {type(e).__name__}")


async def _antigravity_disconnect_impl(
    actor_user_id: str,
    *,
    owner_user_id: str,
    scope: str,
) -> dict:
    from src.utils.cache.redis_cache import get_cache_client

    cache = get_cache_client()
    async with connection_change(
        actor_user_id, ANTIGRAVITY_PROVIDER, owner_user_id=owner_user_id
    ) as conn:
        if scope == CREDENTIAL_SCOPE_TEAM:
            from src.dalton.credentials import resolve_credential_write_holder

            await resolve_credential_write_holder(
                actor_user_id, conn=conn, owner_user_id=owner_user_id, for_disconnect=True
            )
        if getattr(cache, "enabled", False) and getattr(cache, "client", None):
            flow_key, done_key = antigravity_flow_keys(
                actor_user_id, owner_user_id=owner_user_id, scope=scope
            )
            await cache.client.delete(
                flow_key,
                done_key,
                antigravity_current_flow_key(
                    actor_user_id, owner_user_id=owner_user_id, scope=scope
                ),
            )
        await delete_oauth_tokens(
            actor_user_id, ANTIGRAVITY_PROVIDER, conn=conn, owner_user_id=owner_user_id
        )
    await connection_changed(owner_user_id)
    logger.info(
        f"[oauth] Antigravity disconnected for actor={actor_user_id} owner={owner_user_id} scope={scope}"
    )
    return {"success": True}


@router.post("/antigravity/initiate")
async def antigravity_initiate(user_id: CurrentUserId):
    """Start personal Antigravity loopback login."""
    return await _antigravity_initiate_impl(
        user_id, owner_user_id=user_id, scope=CREDENTIAL_SCOPE_PERSONAL
    )


@router.post("/antigravity/poll")
async def antigravity_poll(user_id: CurrentUserId):
    """Poll personal Antigravity login completion."""
    return await _antigravity_poll_impl(
        user_id, owner_user_id=user_id, scope=CREDENTIAL_SCOPE_PERSONAL
    )


@router.post("/antigravity/callback")
async def antigravity_callback(user_id: CurrentUserId, body: AntigravityCallbackRequest):
    """Exchange pasted callback URL for personal Antigravity tokens."""
    return await _antigravity_callback_impl(
        user_id, body, owner_user_id=user_id, scope=CREDENTIAL_SCOPE_PERSONAL
    )


@router.get("/antigravity/status")
async def antigravity_status(user_id: CurrentUserId):
    """Return personal Antigravity connection status (merged with team availability in multi-user mode)."""
    return await _dalton_oauth_status(
        user_id, ANTIGRAVITY_PROVIDER, owner_user_id=user_id, merge_team=True
    )


@router.delete("/antigravity")
async def antigravity_disconnect(user_id: CurrentUserId):
    """Delete personal Antigravity connection."""
    return await _antigravity_disconnect_impl(
        user_id, owner_user_id=user_id, scope=CREDENTIAL_SCOPE_PERSONAL
    )


@team_router.post("/antigravity/initiate")
async def team_antigravity_initiate(admin_user_id: AdminSessionUserId):
    """Start team Antigravity loopback login (admin web session required)."""
    return await _antigravity_initiate_impl(
        admin_user_id, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    )


@team_router.post("/antigravity/poll")
async def team_antigravity_poll(admin_user_id: AdminSessionUserId):
    """Poll team Antigravity login completion (admin web session required)."""
    return await _antigravity_poll_impl(
        admin_user_id, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    )


@team_router.post("/antigravity/callback")
async def team_antigravity_callback(
    admin_user_id: AdminSessionUserId, body: AntigravityCallbackRequest
):
    """Exchange pasted callback URL for team Antigravity tokens (admin web session required)."""
    return await _antigravity_callback_impl(
        admin_user_id,
        body,
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
        scope=CREDENTIAL_SCOPE_TEAM,
    )


@team_router.get("/antigravity/status")
async def team_antigravity_status(admin_user_id: AdminSessionUserId):
    """Return team Antigravity connection status (admin web session required)."""
    return await _dalton_oauth_status(
        admin_user_id, ANTIGRAVITY_PROVIDER, owner_user_id=TEAM_CREDENTIAL_OWNER_ID
    )


@team_router.delete("/antigravity")
async def team_antigravity_disconnect(admin_user_id: AdminSessionUserId):
    """Delete team Antigravity connection (admin web session required)."""
    return await _antigravity_disconnect_impl(
        admin_user_id, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    )


# ═══════════════════════════════════════════════════════════════════════════════
# xAI Grok OAuth — RFC 8628 Device Code Flow (SuperGrok subscription)
# ═══════════════════════════════════════════════════════════════════════════════


async def _xai_device_initiate_impl(
    actor_user_id: str,
    *,
    owner_user_id: str,
    scope: str,
) -> dict:
    from src.utils.cache.redis_cache import get_cache_client

    cache = get_cache_client()
    if not cache.enabled or not cache.client:
        raise HTTPException(status_code=503, detail="Cache unavailable for OAuth")

    try:
        device = await xai_request_device_code(
            user_id=actor_user_id,
            owner_user_id=owner_user_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"[oauth] xAI device code request failed: {type(e).__name__}")
        raise HTTPException(status_code=502, detail="Failed to request device code from xAI")

    ttl = min(
        XAI_MAX_POLL_WAIT_SECONDS,
        max(60, int(device.get("expires_in") or XAI_MAX_POLL_WAIT_SECONDS)),
    )
    expires_at_ts = int(datetime.now(timezone.utc).timestamp()) + ttl
    payload = bind_oauth_flow_state(
        {
            "device_code": device["device_code"],
            "token_endpoint": device.get("token_endpoint"),
            "interval": int(device.get("interval") or 5),
            "ttl": ttl,
            "expires_at": expires_at_ts,
        },
        actor_user_id=actor_user_id,
        owner_user_id=owner_user_id,
        scope=scope,
    )
    await cache.client.set(
        _pending_key(actor_user_id, "xai", owner_user_id=owner_user_id, scope=scope),
        json.dumps(payload),
        ex=ttl,
    )

    logger.info(
        f"[oauth] xAI device code initiated for actor={actor_user_id} owner={owner_user_id} scope={scope}"
    )
    return {
        "user_code": device["user_code"],
        "verification_url": device["verification_url"],
        "interval": device["interval"],
    }


async def _xai_device_poll_impl(
    actor_user_id: str,
    *,
    owner_user_id: str,
    scope: str,
) -> dict:
    from src.utils.cache.redis_cache import get_cache_client

    cache = get_cache_client()
    if not cache.enabled or not cache.client:
        raise HTTPException(status_code=503, detail="Cache unavailable")

    device_key = _pending_key(actor_user_id, "xai", owner_user_id=owner_user_id, scope=scope)
    raw = await cache.client.get(device_key)
    if not raw:
        raise HTTPException(
            status_code=400, detail="No pending xAI authorization. Please initiate again."
        )

    device = json.loads(raw)
    verify_oauth_flow_state(
        device,
        actor_user_id=actor_user_id,
        owner_user_id=owner_user_id,
        scope=scope,
    )
    cur_interval = int(device.get("interval") or 5)
    now_ts = int(datetime.now(timezone.utc).timestamp())
    raw_expires_at = device.get("expires_at")

    def _cancelled() -> HTTPException:
        return HTTPException(
            status_code=400,
            detail="The xAI sign-in was cancelled or replaced. Start again.",
        )

    if isinstance(raw_expires_at, (int, float)) and int(raw_expires_at) <= now_ts:
        await _claim_pending(cache, device_key, raw)
        raise HTTPException(
            status_code=400,
            detail="The xAI sign-in request expired before it was approved (expired_token).",
        )

    try:
        result = await xai_poll_device_authorization(
            device["device_code"],
            token_endpoint=device.get("token_endpoint"),
            interval=cur_interval,
            user_id=actor_user_id,
            owner_user_id=owner_user_id,
        )
    except ValueError as e:
        await _claim_pending(cache, device_key, raw)
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"[oauth] xAI device poll error for user_id={actor_user_id}: {type(e).__name__}")
        raise HTTPException(status_code=502, detail="Failed to poll xAI")

    if result.get("pending"):
        new_interval = int(result.get("interval") or cur_interval)
        if new_interval != cur_interval:
            device["interval"] = new_interval
            initial_ttl = int(device.get("ttl") or XAI_MAX_POLL_WAIT_SECONDS)
            remaining_ttl: int | None = None
            if isinstance(raw_expires_at, (int, float)):
                remaining_ttl = int(raw_expires_at) - int(datetime.now(timezone.utc).timestamp())
            elif hasattr(cache.client, "ttl"):
                try:
                    redis_ttl = await cache.client.ttl(device_key)
                    if isinstance(redis_ttl, int) and redis_ttl > 0:
                        remaining_ttl = redis_ttl
                except Exception:
                    pass
            if remaining_ttl is None:
                remaining_ttl = initial_ttl
            if remaining_ttl <= 0:
                await _claim_pending(cache, device_key, raw)
                raise HTTPException(
                    status_code=400,
                    detail="The xAI sign-in request expired before it was approved (expired_token).",
                )
            if not await cache.swap(device_key, raw, json.dumps(device)):
                raise _cancelled()
        return {"pending": True, "interval": new_interval}

    try:
        async with connection_change(
            actor_user_id, XAI_PROVIDER, owner_user_id=owner_user_id
        ) as conn:
            if scope == CREDENTIAL_SCOPE_TEAM:
                from src.dalton.credentials import resolve_credential_write_holder

                await resolve_credential_write_holder(
                    actor_user_id, conn=conn, owner_user_id=owner_user_id
                )
            if not await _claim_pending(cache, device_key, raw):
                raise HTTPException(
                    status_code=400,
                    detail="The xAI sign-in was cancelled or replaced. Start again.",
                )
            await save_xai_tokens(
                actor_user_id, result, conn=conn, owner_user_id=owner_user_id
            )
        logger.info(
            f"[oauth] xAI connected for actor={actor_user_id} owner={owner_user_id} scope={scope}"
        )
        return {
            "success": True,
            "account_id": result.get("account_id") or result.get("accountId") or "",
            "email": result.get("email"),
            "display_name": result.get("displayName") or result.get("display_name"),
            "plan_type": None,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[oauth] xAI token storage failed for user_id={actor_user_id}: {type(e).__name__}")
        raise HTTPException(status_code=400, detail=f"Token storage failed: {type(e).__name__}")


async def _xai_disconnect_impl(
    actor_user_id: str,
    *,
    owner_user_id: str,
    scope: str,
) -> dict:
    from src.utils.cache.redis_cache import get_cache_client

    cache = get_cache_client()
    async with connection_change(
        actor_user_id, XAI_PROVIDER, owner_user_id=owner_user_id
    ) as conn:
        if scope == CREDENTIAL_SCOPE_TEAM:
            from src.dalton.credentials import resolve_credential_write_holder

            await resolve_credential_write_holder(
                actor_user_id, conn=conn, owner_user_id=owner_user_id, for_disconnect=True
            )
        if getattr(cache, "enabled", False) and getattr(cache, "client", None):
            await cache.client.delete(
                _pending_key(actor_user_id, "xai", owner_user_id=owner_user_id, scope=scope)
            )
        await delete_oauth_tokens(
            actor_user_id, XAI_PROVIDER, conn=conn, owner_user_id=owner_user_id
        )
    await connection_changed(owner_user_id)
    logger.info(
        f"[oauth] xAI disconnected for actor={actor_user_id} owner={owner_user_id} scope={scope}"
    )
    return {"success": True}


@router.post("/xai/device/initiate")
async def xai_device_initiate(user_id: CurrentUserId):
    """Start personal xAI device code flow."""
    return await _xai_device_initiate_impl(
        user_id, owner_user_id=user_id, scope=CREDENTIAL_SCOPE_PERSONAL
    )


@router.post("/xai/device/poll")
async def xai_device_poll(user_id: CurrentUserId):
    """Poll personal xAI device authorization."""
    return await _xai_device_poll_impl(
        user_id, owner_user_id=user_id, scope=CREDENTIAL_SCOPE_PERSONAL
    )


@router.get("/xai/status")
async def xai_status(user_id: CurrentUserId):
    """Return personal xAI connection status (merged with team availability in multi-user mode)."""
    return await _dalton_oauth_status(
        user_id, XAI_PROVIDER, owner_user_id=user_id, merge_team=True
    )


@router.delete("/xai")
async def xai_disconnect(user_id: CurrentUserId):
    """Delete personal xAI connection."""
    return await _xai_disconnect_impl(
        user_id, owner_user_id=user_id, scope=CREDENTIAL_SCOPE_PERSONAL
    )


@team_router.post("/xai/device/initiate")
async def team_xai_device_initiate(admin_user_id: AdminSessionUserId):
    """Start team xAI device code flow (admin web session required)."""
    return await _xai_device_initiate_impl(
        admin_user_id, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    )


@team_router.post("/xai/device/poll")
async def team_xai_device_poll(admin_user_id: AdminSessionUserId):
    """Poll team xAI device authorization (admin web session required)."""
    return await _xai_device_poll_impl(
        admin_user_id, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    )


@team_router.get("/xai/status")
async def team_xai_status(admin_user_id: AdminSessionUserId):
    """Return team xAI connection status (admin web session required)."""
    return await _dalton_oauth_status(
        admin_user_id, XAI_PROVIDER, owner_user_id=TEAM_CREDENTIAL_OWNER_ID
    )


@team_router.delete("/xai")
async def team_xai_disconnect(admin_user_id: AdminSessionUserId):
    """Delete team xAI connection (admin web session required)."""
    return await _xai_disconnect_impl(
        admin_user_id, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Claude subscription OAuth — PKCE authorization code flow (moved from upstream)
# ═══════════════════════════════════════════════════════════════════════════════


class ClaudeCallbackRequest(BaseModel):
    callback_input: str


def _claude_key(user_id: str) -> str:
    from src.server.app.oauth import _holder

    return f"oauth:claude:{_holder(user_id)}"


def pending_flow_key(key: str, user_id: str) -> str | None:
    """Pending sign-in Redis key for Dalton-owned Claude OAuth (used by upstream disconnect)."""
    return _claude_key(user_id) if key == "claude" else None


async def _require_claude_sign_in(user_id: str) -> None:
    from src.server.services.account import require_policy
    from src.server.services.policy import OWN_SUBSCRIPTIONS

    (await require_policy(user_id)).require(OWN_SUBSCRIPTIONS, "Connecting a model sign-in")


@router.post("/claude/initiate")
async def claude_initiate(user_id: CurrentUserId):
    """Generate a PKCE pair and return the authorize URL.

    The frontend opens it in a new tab; once the user authorizes, Anthropic's
    page shows a code they paste back via POST /claude/callback.
    """
    from src.dalton.capabilities import require_subscription_oauth_enabled
    from src.dalton.personal_credentials import start_route_claude_flow

    require_subscription_oauth_enabled()
    await _require_claude_sign_in(user_id)
    flow = ClaudePendingSignIn(_claude_key(user_id))
    started = await start_route_claude_flow(flow, user_id)
    logger.info(f"[oauth] Claude OAuth initiated for user_id={user_id}")
    return started


@router.post("/claude/callback")
async def claude_callback(user_id: CurrentUserId, body: ClaudeCallbackRequest):
    """Exchange the pasted callback for tokens.

    Accepts the full callback URL, ``code#state``, or ``code=X&state=Y``.

    One at a time per user: the code is single-use, so a second paste of it (a
    second tab, a resubmit after the first timed out at the client) would have
    the provider refuse it and report a failure for a sign-in that worked. The
    second waits instead, and answers as the first did when that one connected
    this same sign-in.
    """
    from src.dalton.capabilities import require_subscription_oauth_enabled
    from src.dalton.personal_credentials import verify_route_claude_callback
    from src.server.services.oauth_signin import OAuthRefusal

    require_subscription_oauth_enabled()
    await _require_claude_sign_in(user_id)
    flow = ClaudePendingSignIn(_claude_key(user_id))
    cache = flow.cache
    if await flow.saved(body.callback_input):  # sent again after it connected, which cleared its binding
        return {"success": True}
    await verify_route_claude_callback(cache, user_id, body.callback_input)
    lock_key = f"{flow.key}:callback"
    lock_token = secrets.token_hex(16)
    deadline = asyncio.get_running_loop().time() + _CALLBACK_WAIT_S
    waited = False
    while (acquired := await cache.acquire_lock(lock_key, lock_token, _CALLBACK_LOCK_TTL_MS)) is False:
        if asyncio.get_running_loop().time() > deadline:
            acquired = None
            break
        waited = True
        await asyncio.sleep(0.2)
    if acquired is None:
        raise OAuthRefusal(
            503,
            "redis_unavailable",
            "Connecting an account is unavailable right now. Try again shortly.",
            retryable=True,
        )
    try:
        if waited and await flow.saved(body.callback_input):
            return {"success": True}
        return await _claude_exchange(flow, user_id, body)
    finally:
        await cache.release_lock(lock_key, lock_token)


# The exchange gets one deadline for the whole of it (httpx's timeout bounds
# each phase only, so a slow trickle could outlast any lease); the lease
# outlasts the deadline, and a second paste waits about as long.
_CALLBACK_DEADLINE_S = 30
_CALLBACK_LOCK_TTL_MS = 45_000
_CALLBACK_WAIT_S = 40.0


async def _claude_exchange(
    flow: ClaudePendingSignIn, user_id: str, body: ClaudeCallbackRequest
) -> dict:
    from src.dalton.personal_credentials import clear_route_claude_state
    from src.server.app.oauth import _save
    from src.server.services.oauth_signin import exchange_failure

    stored, verifier, state = await flow.read()
    code = flow.code(body.callback_input, state)

    try:
        async with asyncio.timeout(_CALLBACK_DEADLINE_S):
            tokens = await claude_exchange_code(code, state, verifier)
    except Exception as e:
        logger.error(f"[oauth] Claude token exchange failed for user_id={user_id}: {type(e).__name__}")
        raise exchange_failure("Claude", e)

    if not await _save(flow.cache, flow.key, stored, user_id, CLAUDE_PROVIDER, tokens):
        raise ClaudePendingSignIn.expired()
    await clear_route_claude_state(flow.cache, state)
    # For a second paste of this code waiting on this one (``PendingSignIn.saved``).
    await flow.mark_saved(state, int(_CALLBACK_WAIT_S * 2))
    logger.info(f"[oauth] Claude connected for user_id={user_id}")
    return {"success": True}
