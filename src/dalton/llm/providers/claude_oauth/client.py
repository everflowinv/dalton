"""ChatAnthropic client and runtime hooks for Dalton's ``claude-oauth`` line.

Kept free of ``src.server.*`` imports so ``src/llms`` can call into this module
safely from function bodies without crossing layer boundaries.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, ClassVar, Mapping

from langchain_anthropic import ChatAnthropic
from langchain_core.language_models import LanguageModelInput

from src.llms.cache_markers import _MARKER_PATHS

CLAUDE_PROVIDER = "claude-oauth"
# Required by Anthropic's API for OAuth subscription tokens to access Sonnet/Opus.
_CLAUDE_CODE_IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude."
_ANTHROPIC_OAUTH_BETA = "oauth-2025-04-20"


def with_ttl(value: Any, ttl: str) -> Any:
    """``value``, a request payload or a part of one, with every cache marker
    asking for ``ttl``, as a copy: the payload shares its marker dicts with the
    request state. Anthropic refuses a request whose lifetimes are out of
    order, so a route's lifetime goes on every marker at once."""
    if isinstance(value, list):
        return [with_ttl(item, ttl) for item in value]
    if not isinstance(value, dict):
        return value
    copied = {key: with_ttl(item, ttl) if key in _MARKER_PATHS else item for key, item in value.items()}
    if isinstance(marker := copied.get("cache_control"), dict):
        copied["cache_control"] = {**marker, "ttl": ttl}
    return copied


class ChatAnthropicOAuth(ChatAnthropic):
    """ChatAnthropic for a Claude subscription's OAuth token.

    Built with ``auth_token``, which goes out as ``Authorization: Bearer``. Each
    request leads with the Claude Code identity, required for Sonnet and Opus
    access. The clients are the parent's own: langchain-anthropic stops
    refusing a cut stream for a subclass that overrides how they are built.
    """

    #: How long every cache entry this client writes lives. A subscription's
    #: turns are paced by a person, and a 5-minute entry has usually expired by
    #: the next message, so the whole prefix is written again each time; an
    #: hour keeps it.
    cache_ttl: ClassVar[str] = "1h"

    def _get_request_payload(
        self,
        input_: LanguageModelInput,
        *,
        stop: list[str] | None = None,
        **kwargs: dict,
    ) -> dict:
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        # Prepend Claude Code identity — required for Sonnet/Opus with OAuth tokens.
        system = payload.get("system")
        identity_block = {"type": "text", "text": _CLAUDE_CODE_IDENTITY}
        if isinstance(system, list):
            payload["system"] = [identity_block, *system]
        elif isinstance(system, str) and system:
            payload["system"] = [identity_block, {"type": "text", "text": system}]
        else:
            payload["system"] = [identity_block]
        return with_ttl(payload, self.cache_ttl)


def is_claude_oauth_provider(provider: str) -> bool:
    """Return True when ``provider`` is Dalton's Claude subscription provider."""
    return provider == CLAUDE_PROVIDER


def is_claude_oauth_client(model: Any) -> bool:
    """Return True when ``model`` is a Claude subscription OAuth client."""
    return isinstance(model, ChatAnthropicOAuth)


def build_claude_oauth_client(params: dict[str, Any], auth_token: str) -> ChatAnthropicOAuth:
    """Build a ``ChatAnthropicOAuth`` client using the subscription token and SDK identity."""
    from src.dalton.llm.providers import prepare_claude_oauth_params

    return ChatAnthropicOAuth(**prepare_claude_oauth_params(params, auth_token))


def apply_anthropic_oauth_list_headers(headers: dict[str, str], api_key: str | None) -> None:
    """Set Bearer authorization and OAuth beta header for Anthropic subscription model listing."""
    headers["Authorization"] = f"Bearer {api_key}"
    beta = [b for b in headers.get("anthropic-beta", "").split(",") if b]
    if _ANTHROPIC_OAUTH_BETA not in beta:
        beta.append(_ANTHROPIC_OAUTH_BETA)
    headers["anthropic-beta"] = ",".join(beta)


def _header(headers: Mapping[str, str] | None, name: str) -> str | None:
    if headers is None:
        return None
    value = headers.get(name)
    return value if isinstance(value, str) and value else None


def _epoch(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def subscription_limit_refusal(headers: Mapping[str, str] | None):
    """Read a Claude subscription plan-limit refusal from Anthropic unified ratelimit headers."""
    from src.llms.claude_code import PLAN_LIMITS
    from src.llms.provider_errors import ProviderRefusal

    if (_header(headers, "anthropic-ratelimit-unified-status") or "").lower() == "rejected":
        # Usage credits on the Claude account would have paid; only a refusal
        # with them off or spent is the plan's limit.
        overage = (_header(headers, "anthropic-ratelimit-unified-overage-status") or "").lower()
        if overage in ("", "rejected"):
            claim = _header(headers, "anthropic-ratelimit-unified-representative-claim")
            return ProviderRefusal(
                "plan_limit",
                window=claim if claim in PLAN_LIMITS else None,  # type: ignore[arg-type]
                until=_epoch(_header(headers, "anthropic-ratelimit-unified-reset")),
            )
    return None
