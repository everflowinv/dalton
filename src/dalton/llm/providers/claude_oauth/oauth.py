"""Claude subscription (``claude-oauth``) PKCE flow, token exchange, and refresh.

Upstream removed this sign-in in #1167; Dalton keeps it. What it shares with
the Claude Code setup token's (``claude_code.setup_token``) is imported from
there.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx

from src.server.services.claude_code.setup_token import (
    CLIENT_ID as CLAUDE_CLIENT_ID,
    REDIRECT_URI as CLAUDE_REDIRECT_URI,
    SIGN_IN_TTL_S as CLAUDE_FLOW_TTL,
    TOKEN_URL as CLAUDE_TOKEN_URL,
    PendingSignIn,
    parse_callback_input,
)
from src.server.services.oauth_protocol import TokenSet, upstream_error_code

from .client import CLAUDE_PROVIDER

logger = logging.getLogger(__name__)

CLAUDE_AUTHORIZE_URL = "https://claude.ai/oauth/authorize"
CLAUDE_SCOPES = (
    "org:create_api_key user:profile user:inference "
    "user:sessions:claude_code user:mcp_servers user:file_upload"
)

__all__ = [
    "CLAUDE_AUTHORIZE_URL",
    "CLAUDE_CLIENT_ID",
    "CLAUDE_FLOW_TTL",
    "CLAUDE_PROVIDER",
    "CLAUDE_REDIRECT_URI",
    "CLAUDE_SCOPES",
    "CLAUDE_TOKEN_URL",
    "ClaudePendingSignIn",
    "exchange_code",
    "generate_authorize_url",
    "parse_callback_input",
    "refresh_tokens",
    "token_set",
]


def generate_authorize_url() -> tuple[str, str, str]:
    """A sign-in: its authorize URL, and the verifier and state to keep
    server-side. The params and their order are the CLI's.
    """
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(32)
    params = {
        "code": "true",
        "client_id": CLAUDE_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": CLAUDE_REDIRECT_URI,
        "scope": CLAUDE_SCOPES,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    return f"{CLAUDE_AUTHORIZE_URL}?{urlencode(params)}", verifier, state


class ClaudePendingSignIn(PendingSignIn):
    """A pending sign-in that starts at the subscription's authorize URL, where
    the parent's starts at the setup token's."""

    async def start(self) -> dict:
        authorize_url, verifier, state = generate_authorize_url()
        await self.cache.client.set(
            self.key,
            json.dumps({"verifier": verifier, "state": state}),
            ex=CLAUDE_FLOW_TTL,
        )
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=CLAUDE_FLOW_TTL)
        return {"authorize_url": authorize_url, "expires_at": expires_at.isoformat()}


async def _token_request(body: dict) -> dict:
    # Anthropic takes a JSON body, not form-urlencoded.
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(CLAUDE_TOKEN_URL, json={**body, "client_id": CLAUDE_CLIENT_ID})
    if resp.status_code >= 400:
        # The code only: the body is provider text that may quote the grant.
        logger.error(
            f"[claude_oauth] {body['grant_type']} failed: status={resp.status_code} "
            f"code={upstream_error_code(resp)}"
        )
    resp.raise_for_status()
    return resp.json()


async def _exchange(code: str, state: str, code_verifier: str, **extra) -> dict:
    return await _token_request({
        "grant_type": "authorization_code",
        "code": code,
        "state": state,
        "redirect_uri": CLAUDE_REDIRECT_URI,
        "code_verifier": code_verifier,
        **extra,
    })


async def exchange_code(code: str, state: str, code_verifier: str) -> TokenSet:
    return token_set(await _exchange(code, state, code_verifier))


async def refresh_tokens(refresh_token: str) -> TokenSet:
    return token_set(await _token_request({"grant_type": "refresh_token", "refresh_token": refresh_token}))


def token_set(data: dict) -> TokenSet:
    """A token endpoint answer as stored. Anthropic's tokens name no account
    or plan, so the identity stays empty."""
    return TokenSet(
        access_token=data["access_token"],
        refresh_token=data["refresh_token"],
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=data.get("expires_in", 3600)),
    )
