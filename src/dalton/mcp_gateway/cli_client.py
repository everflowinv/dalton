"""Built-in OAuth 2.1 public client for the first-party CLI (`dalton-cli`).

Reuses the existing MCP gateway authorization server, RS256 signing key,
grant table, refresh rotation, and revocation machinery, while binding CLI
access tokens strictly to the REST API audience (`https://<host>/api`) and
limiting scopes to the first-phase subset of upstream ``cli_tokens.SCOPES``.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import jwt

from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.mcp_gateway import oauth
from src.dalton.settings import get_brand_name
from src.server.auth.oauth_resource import OAuthPrincipal

if TYPE_CHECKING:
    from src.server.app.users import CliAuthResponse

CLI_CLIENT_ID = "dalton-cli"
CLI_REDIRECT_URI = "http://127.0.0.1/callback"
_CLI_REDIRECT_RE = re.compile(r"^http://127\.0\.0\.1:([1-9][0-9]{0,4})/callback\Z")
_CLI_SCOPE_ALLOWLIST = frozenset(
    {"agent:read", "agent:run", "workspace:write", "data:read"}
)
_OIDC_IGNORED_SCOPES = frozenset({"openid", "profile", "email"})


def is_cli_client(client_id: str | None) -> bool:
    """Return True when ``client_id`` identifies the built-in CLI client."""
    return (client_id or "").strip() == CLI_CLIENT_ID


def is_valid_cli_redirect_uri(uri: str) -> bool:
    """Exact form ``http://127.0.0.1:<port>/callback`` with an explicit port."""
    if not isinstance(uri, str):
        return False
    return _CLI_REDIRECT_RE.match(uri) is not None  # port range checked by validate_redirect_uri_syntax


def get_mcp_api_audience() -> str:
    """Return canonical REST API audience (`https://<host>/api`), or empty string."""
    base = oauth.get_mcp_public_base_url()
    return f"{base}/api" if base else ""


def upstream_cli_auth_configured() -> bool:
    """Return True when any upstream CLI/OAuth resource variable is configured."""
    from src.config import env

    return bool(
        env.OAUTH_RESOURCE_ISSUER
        or env.OAUTH_RESOURCE_JWKS_URL
        or env.OAUTH_RESOURCE_AUDIENCES
        or env.OAUTH_CLI_CLIENT_ID
        or env.PLATFORM_SERVICE_URL
    )


def cli_login_ready() -> bool:
    """Single readiness check shared by discovery, issuance, and verification."""
    if upstream_cli_auth_configured():
        return False
    return (
        has_capability(CapabilityId.MCP_GATEWAY)
        and oauth.has_local_signing_key()
        and bool(oauth.get_mcp_public_base_url())
    )



def cli_scopes() -> list[str]:
    """Filter upstream ``cli_tokens.SCOPES`` to the first-phase CLI scopes, preserving order."""
    from src.server.services.cli_tokens import SCOPES

    return [scope for scope in SCOPES if scope in _CLI_SCOPE_ALLOWLIST]


def normalize_cli_scopes(raw_scope: str | None) -> list[str]:
    """Validate and normalize requested scopes for ``dalton-cli``.

    Silently drops OIDC identity scopes (``openid``, ``profile``, ``email``),
    requires remaining scopes to be in ``cli_scopes() + ["offline_access"]``,
    and defaults to ``cli_scopes()`` when no resource scope remains.
    """
    defaults = cli_scopes()
    if raw_scope is None or not raw_scope.strip():
        return defaults
    requested = list(dict.fromkeys(raw_scope.strip().split()))
    filtered = [s for s in requested if s not in _OIDC_IGNORED_SCOPES]
    allowed = set(defaults) | {"offline_access"}
    invalid = [s for s in filtered if s not in allowed]
    if invalid:
        raise ValueError(f"Unsupported scope(s): {', '.join(invalid)}")
    default_set = set(defaults)
    if not any(s in default_set for s in filtered):
        return [*defaults, *(s for s in filtered if s == "offline_access")]
    return filtered


def builtin_client(client_id: str) -> dict[str, Any] | None:
    """Return the virtual client descriptor for ``dalton-cli`` (no DB row)."""
    if not is_cli_client(client_id):
        return None
    return {
        "client_id": CLI_CLIENT_ID,
        "client_name": f"{get_brand_name()} CLI",
        "client_secret_hash": None,
        "token_endpoint_auth_method": "none",
        "redirect_uris": [CLI_REDIRECT_URI],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "client_uri": None,
        "logo_uri": None,
        "registration_source": "builtin",
    }


def resource_for_client(client_id: str) -> str:
    """Return target OAuth resource / audience for ``client_id``."""
    if is_cli_client(client_id):
        return get_mcp_api_audience()
    return oauth.get_mcp_resource_url()


def dalton_cli_auth_discovery() -> CliAuthResponse | None:
    """Build ``GET /api/v1/auth/cli`` payload when Dalton CLI login is ready."""
    from src.config import settings
    from src.dalton.auth.dispatch import is_cli_auth_required
    from src.server.app.users import CliAuthResponse

    if not cli_login_ready():
        return None
    return CliAuthResponse(
        auth_required=is_cli_auth_required(host_mode=settings.HOST_MODE),
        issuer=oauth.get_mcp_public_base_url(),
        client_id=CLI_CLIENT_ID,
        scopes=cli_scopes(),
        personal_access_tokens=False,
    )


def is_dalton_cli_token(token: str) -> bool:
    """Return True if unverified claims match Dalton issuer and exact API audience."""
    if not isinstance(token, str) or not token or not cli_login_ready():
        return False
    expected_issuer = oauth.get_mcp_public_base_url()
    expected_audience = get_mcp_api_audience()
    if not expected_issuer or not expected_audience:
        return False
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.InvalidTokenError:
        return False
    if not isinstance(claims, dict) or claims.get("iss") != expected_issuer:
        return False
    aud = claims.get("aud")
    return aud == expected_audience or aud == [expected_audience]


async def verify_dalton_cli_token(token: str) -> OAuthPrincipal:
    """Verify a Dalton CLI RS256 access token via the shared local verifier."""
    if not has_capability(CapabilityId.MCP_GATEWAY):
        from fastapi import HTTPException

        raise HTTPException(
            status_code=401,
            detail="CLI sign-in is disabled",
            headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
        )
    principal = await oauth.verify_local_access_token(
        token,
        expected_audience=get_mcp_api_audience(),
        expected_client_id=CLI_CLIENT_ID,
        fail_closed_on_unknown_revocation=True,
    )
    allowed = set(cli_scopes())
    return OAuthPrincipal(
        user_id=principal.user_id,
        client_id=principal.client_id,
        sid=principal.sid,
        audience=principal.audience,
        scopes=tuple(s for s in principal.scopes if s in allowed),
    )


async def dalton_cli_principal_or_none(token: str) -> OAuthPrincipal | None:
    """Verify ``token`` as a Dalton CLI token if claimed, else return ``None``."""
    if not is_dalton_cli_token(token):
        return None
    return await verify_dalton_cli_token(token)


__all__ = [
    "CLI_CLIENT_ID",
    "CLI_REDIRECT_URI",
    "builtin_client",
    "cli_login_ready",
    "cli_scopes",
    "dalton_cli_auth_discovery",
    "dalton_cli_principal_or_none",
    "get_mcp_api_audience",
    "is_cli_client",
    "is_dalton_cli_token",
    "is_valid_cli_redirect_uri",
    "normalize_cli_scopes",
    "resource_for_client",
    "upstream_cli_auth_configured",
    "verify_dalton_cli_token",
]
