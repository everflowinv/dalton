"""User-facing Chinese quota / rate-limit formatting for subagent failures.

Persisted ``subagent_runs.failure`` stays raw for diagnostics; display surfaces
(history/status task cards and TaskOutput) call
:func:`format_subagent_failure_for_display` so model provider rate-limit and
quota refusals show Dalton's existing Chinese wording instead of raw English
SDK errors.
"""

from __future__ import annotations


from harness.agent.wire import (
    AGENT_STOP_ERROR_TYPE,
    CREDIT_STOP_ERROR_TYPE,
    RESTART_STOP_ERROR_TYPE,
)
from src.dalton.llm.model_resilience_dalton import (
    format_cooldown_refusal_message,
    is_confirmed_subscription_quota,
)
from src.llms.provider_errors import ProviderRefusal, read_refusal

_QUOTA_OR_RATE_LIMIT_REASONS: frozenset[str] = frozenset({
    "rate_limited",
    "plan_limit",
    "quota_exceeded",
    "out_of_credit",
})

_INTERNAL_STOP_ERROR_TYPES: frozenset[str] = frozenset({
    CREDIT_STOP_ERROR_TYPE,
    RESTART_STOP_ERROR_TYPE,
    AGENT_STOP_ERROR_TYPE,
})

# Matches ``_TRANSPORT_LOST`` in
# ``src/harness/agent/middleware/background_subagent/outcomes.py:27``: a torn
# stream's error carries the subagent's last text and transcript path, which
# must never be replaced even if that text mentions quota phrases.
_TRANSPORT_LOST_ERROR_TYPE = "transport_lost"


def classify_subagent_quota_refusal(
    error: str | None,
    *,
    error_type: str | None = None,
) -> ProviderRefusal | None:
    """Classify a subagent failure via existing provider refusal and quota helpers."""
    if (
        error_type in _INTERNAL_STOP_ERROR_TYPES
        or error_type == _TRANSPORT_LOST_ERROR_TYPE
    ):
        return None
    text = (error or "").strip()
    if not text:
        return None

    probe = RuntimeError(text)
    refusal = read_refusal(probe)
    if refusal is not None:
        if refusal.reason not in _QUOTA_OR_RATE_LIMIT_REASONS:
            return None
        if refusal.reason == "rate_limited" and is_confirmed_subscription_quota(
            probe, refusal
        ):
            return ProviderRefusal(
                "plan_limit",
                tier=refusal.tier,
                window=refusal.window,
                until=refusal.until,
            )
        return refusal

    if is_confirmed_subscription_quota(probe, None):
        return ProviderRefusal("plan_limit")
    return None


def format_subagent_failure_for_display(
    error: str | None,
    *,
    error_type: str | None = None,
) -> str | None:
    """Return Dalton's Chinese quota/rate-limit notice for provider limit errors; else ``error`` unchanged."""
    if not isinstance(error, str) or not error.strip():
        return error

    refusal = classify_subagent_quota_refusal(error, error_type=error_type)
    if refusal is None:
        return error

    # No reset time: a stored error may only carry a relative reset
    # ("resets in N seconds"), which would re-anchor at every read.
    return format_cooldown_refusal_message("", None, reason=refusal.reason)
