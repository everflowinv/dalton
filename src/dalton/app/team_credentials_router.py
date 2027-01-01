"""Dalton team-scoped model credentials router (`/api/v1/dalton/team-credentials/*`).

Every team route — including status/detail GETs and all writes — requires an
interactive administrator web session via ``AdminSessionUserId``
(``require_deployment_admin_session``), blocking ``X-Service-Token`` +
``X-User-Id``, PATs, CLI tokens, and non-admin callers with HTTP 403.

All handlers bind ``credential_route_context(owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
scope="team")`` and delegate exclusively to the public upstream route handlers
(zero calls to upstream private helpers, zero duplicated request models).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from src.dalton.capabilities import CapabilityId, require_capability_dep
from src.dalton.credentials import CREDENTIAL_SCOPE_TEAM, TEAM_CREDENTIAL_OWNER_ID
from src.dalton.deployment_credentials.auth import AdminSessionUserId
from src.dalton.personal_credentials import credential_route_context
from src.dalton.app import oauth_native as oauth_native_app
from src.dalton.app.oauth_native import ClaudeCallbackRequest
from src.server.app import api_keys as api_keys_app
from src.server.app import oauth as oauth_app
from src.server.app.api_keys import TestApiKeyRequest, UpdateApiKeysRequest
from src.server.models.oauth import OAuthStatus
from src.server.models.plan_use import SubscriptionUsage

api_keys_router = APIRouter(
    prefix="/api/v1/dalton/team-credentials",
    tags=["Dalton Team Credentials"],
)

oauth_router = APIRouter(
    prefix="/api/v1/dalton/team-credentials/oauth",
    tags=["Dalton Team OAuth"],
    dependencies=[Depends(require_capability_dep(CapabilityId.NATIVE_OAUTH_SYNC))],
)


# ── Team API Keys (CORE_CAPABILITY) ──────────────────────────────────────


@api_keys_router.get("/api-keys")
async def get_team_api_keys_endpoint(admin_user_id: AdminSessionUserId):
    """Read masked team-shared API key configuration (admin web session required)."""
    with credential_route_context(
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    ):
        return await api_keys_app.get_api_keys(admin_user_id)


@api_keys_router.put("/api-keys")
async def update_team_api_keys_endpoint(
    body: UpdateApiKeysRequest,
    admin_user_id: AdminSessionUserId,
):
    """Update team-shared API keys (admin web session required)."""
    with credential_route_context(
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    ):
        return await api_keys_app.update_api_keys(body, admin_user_id)


@api_keys_router.delete("/api-keys/{provider}")
async def remove_team_api_key_endpoint(
    provider: str,
    admin_user_id: AdminSessionUserId,
):
    """Remove a team-shared provider API key (admin web session required)."""
    with credential_route_context(
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    ):
        return await api_keys_app.remove_api_key(provider, admin_user_id)


@api_keys_router.post("/keys/test")
async def test_team_api_key_endpoint(
    body: TestApiKeyRequest,
    admin_user_id: AdminSessionUserId,
):
    """Test a team API key under team egress policy (admin web session required)."""
    with credential_route_context(
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    ):
        return await api_keys_app.test_api_key(body, admin_user_id)


# ── Team Upstream OAuth (NATIVE_OAUTH_SYNC) ──────────────────────────────


@oauth_router.post("/{key}/device/initiate")
async def team_oauth_device_initiate_endpoint(
    key: str,
    admin_user_id: AdminSessionUserId,
):
    """Start a team device-code OAuth sign-in (admin web session required)."""
    with credential_route_context(
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    ):
        return await oauth_app.device_initiate(key, admin_user_id)


@oauth_router.post("/{key}/device/poll")
async def team_oauth_device_poll_endpoint(
    key: str,
    admin_user_id: AdminSessionUserId,
):
    """Poll a team device-code OAuth sign-in (admin web session required)."""
    with credential_route_context(
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    ):
        return await oauth_app.device_poll(key, admin_user_id)


@oauth_router.post("/claude/initiate")
async def team_oauth_claude_initiate_endpoint(
    admin_user_id: AdminSessionUserId,
):
    """Start a team Claude PKCE OAuth sign-in (admin web session required)."""
    with credential_route_context(
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    ):
        return await oauth_native_app.claude_initiate(admin_user_id)


@oauth_router.post("/claude/callback")
async def team_oauth_claude_callback_endpoint(
    admin_user_id: AdminSessionUserId,
    body: ClaudeCallbackRequest,
):
    """Complete a team Claude PKCE OAuth sign-in (admin web session required)."""
    with credential_route_context(
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    ):
        return await oauth_native_app.claude_callback(admin_user_id, body)


@oauth_router.get("/{key}/status", response_model=OAuthStatus)
async def team_oauth_status_endpoint(
    key: str,
    admin_user_id: AdminSessionUserId,
) -> OAuthStatus:
    """Read team OAuth connection status without decrypting tokens (admin web session required)."""
    with credential_route_context(
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    ):
        return await oauth_app.oauth_status(key, admin_user_id)


@oauth_router.get("/{key}/usage", response_model=SubscriptionUsage | None)
async def team_oauth_usage_endpoint(
    key: str,
    admin_user_id: AdminSessionUserId,
) -> SubscriptionUsage | None:
    """Read team OAuth plan usage with account_id stripped (admin web session required)."""
    with credential_route_context(
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    ):
        return await oauth_app.oauth_usage(key, admin_user_id)


@oauth_router.delete("/{key}")
async def team_oauth_disconnect_endpoint(
    key: str,
    admin_user_id: AdminSessionUserId,
):
    """Disconnect a team OAuth provider (admin web session required)."""
    with credential_route_context(
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope=CREDENTIAL_SCOPE_TEAM
    ):
        return await oauth_app.oauth_disconnect(key, admin_user_id)
