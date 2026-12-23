"""Dalton-owned native LLM providers: SDK builders, kill switch (P0N.2, P0N.8).

The per-provider OAuth token getters are gone: every line (Antigravity, Muse,
xAI) serves through the unified refresh protocol in
``src/server/services/oauth_health.valid_token`` behind the subscription
registry (DALTON-HOOK(oauth-dispatch)).
"""

from __future__ import annotations

from typing import Any, Callable

from src.dalton.settings import get_disabled_providers

SdkBuilder = Callable[[Any, str | None], Any]

DALTON_OAUTH_PROVIDERS: frozenset[str] = frozenset(
    {"antigravity-oauth", "muse-oauth", "xai-oauth"}
)
_ANTHROPIC_CREDENTIAL_KEYS: frozenset[str] = frozenset(
    {"api_key", "anthropic_api_key", "auth_token", "anthropic_auth_token"}
)


def prepare_claude_oauth_params(params: dict[str, Any], auth_token: str) -> dict[str, Any]:
    """Use the resolved subscription token and let LangChain identify its own requests."""
    from src.llms.llm import param_levels

    # LangChain promotes constructor fields saved in model_kwargs (including UserDict).
    out: dict[str, Any] = {}
    for prefix, level in param_levels(params):
        cleaned = {k: v for k, v in level.items() if k not in _ANTHROPIC_CREDENTIAL_KEYS}
        if prefix:
            out["model_kwargs"] = cleaned
        else:
            out = cleaned
    # An empty key keeps LangChain from reading ANTHROPIC_API_KEY from the environment.
    out["api_key"] = ""
    out["auth_token"] = auth_token

    headers = params.get("default_headers")
    if headers:
        out["default_headers"] = {
            name: value for name, value in headers.items()
            if not (name.lower() == "user-agent" and str(value).strip().lower().startswith("claude-cli/"))
        }
    return out


class ProviderDisabledError(RuntimeError):
    """Raised when a model provider is disabled in Dalton configuration (L17)."""

    def __init__(self, provider: str):
        super().__init__(
            f"模型供应商 {provider} 已在 Dalton 配置中关闭"
            "（DALTON_DISABLED_PROVIDERS / dalton.yaml models.disabled_providers）"
        )
        self.provider = provider
        self.status_code = 403


def _sdk_builders() -> dict[str, SdkBuilder]:
    from .antigravity import build_antigravity_client
    from .muse.client import build_muse_client
    from .xai_grok.client import build_grok_client

    return {
        "antigravity": lambda llm, ck: build_antigravity_client(llm),
        "muse": build_muse_client,
        "grok": build_grok_client,
    }


def build_dalton_client(llm: Any, *, cache_key: str | None = None) -> Any | None:
    """Build a Dalton-owned native SDK client for ``llm.sdk``, or return None if unknown."""
    builder = _sdk_builders().get(getattr(llm, "sdk", ""))
    return builder(llm, cache_key) if builder else None


def is_dalton_oauth_provider(provider: str) -> bool:
    """Whether ``provider`` is a Dalton-owned OAuth provider."""
    return provider in DALTON_OAUTH_PROVIDERS


def is_isolated_coding_plan_provider(provider: str, mc: Any) -> bool:
    """Return True when ``provider`` is a coding-plan variant that only accepts its own slug key."""
    if not provider or mc is None:
        return False
    info = mc.get_provider_info(provider) if hasattr(mc, "get_provider_info") else None
    return isinstance(info, dict) and info.get("access_type") == "coding_plan"


def disabled_providers() -> set[str]:
    """Return the set of disabled provider slugs from env / dalton.yaml."""
    return get_disabled_providers()


def ensure_provider_enabled(provider: str, parent_provider: str | None = None) -> None:
    """Raise ``ProviderDisabledError`` if ``provider`` (or its parent) is disabled (P0N.8 / L17)."""
    if not provider:
        return
    disabled = get_disabled_providers()
    if not disabled:
        return
    p_norm = provider.strip().lower()
    parent_norm = (parent_provider or "").strip().lower()
    if not parent_norm:
        try:
            from src.dalton.services.team_model_catalog.compiled import (
                current_catalog,
            )

            mc = current_catalog().model_config
            if mc is not None:
                parent_norm = (mc.get_parent_provider(provider) or "").strip().lower()
        except Exception:
            parent_norm = ""
    if p_norm in disabled or (parent_norm and parent_norm in disabled):
        raise ProviderDisabledError(provider)
