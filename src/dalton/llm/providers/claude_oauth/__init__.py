"""Dalton-owned Claude subscription (``claude-oauth``) provider package."""

from .client import (
    CLAUDE_PROVIDER,
    ChatAnthropicOAuth,
    apply_anthropic_oauth_list_headers,
    build_claude_oauth_client,
    is_claude_oauth_client,
    is_claude_oauth_provider,
    subscription_limit_refusal,
    with_ttl,
)

__all__ = [
    "CLAUDE_PROVIDER",
    "ChatAnthropicOAuth",
    "apply_anthropic_oauth_list_headers",
    "build_claude_oauth_client",
    "is_claude_oauth_client",
    "is_claude_oauth_provider",
    "subscription_limit_refusal",
    "with_ttl",
]
