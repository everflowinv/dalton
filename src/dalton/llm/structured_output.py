"""Structured output method selection for Anthropic chat models."""

from __future__ import annotations

from typing import Any


def structured_output_kwargs(llm: Any) -> dict[str, Any]:
    """Return extra kwargs for ``llm.with_structured_output(...)``.

    Uses ``method="json_schema"`` only for official Claude models
    (``ChatAnthropic`` / ``ChatAnthropicOAuth`` whose ``model`` starts with
    ``claude-``) when thinking is ``enabled`` or ``adaptive``. Third-party
    Anthropic-compatible endpoints (e.g. DeepSeek) do not support
    ``output_config.format`` and stay on the default path.
    """
    try:
        from langchain_anthropic import ChatAnthropic
    except ImportError:
        return {}

    if not isinstance(llm, ChatAnthropic):
        return {}

    model = str(getattr(llm, "model", "") or "").strip().lower()
    if not model.startswith("claude-"):
        return {}

    thinking = getattr(llm, "thinking", None)
    if isinstance(thinking, dict) and thinking.get("type") in ("enabled", "adaptive"):
        return {"method": "json_schema"}
    return {}
