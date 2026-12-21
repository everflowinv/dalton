"""Tests ensuring subscription 429 failures never expose synthetic 600s reset times."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import httpx
import openai
import pytest

from harness.agent.middleware.model_resilience import ModelResilienceMiddleware
from harness.config.agent import CredentialPayer
from src.dalton.llm import model_resilience_dalton as mr_dalton
from src.dalton.llm.model_resilience_dalton import (
    _RemoteQuotaExhaustedError,
    _format_deployment_recovery_time,
    apply_remote_quota_state,
    build_benched_refusal,
    check_oauth_quota_cooldown_info,
    evaluate_cooldown,
    format_cooldown_refusal_message,
    format_quota_cooldown_message,
)
from src.dalton.llm.subagent_failure import build_subagent_error_frame
from src.llms.error_classification import DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS
from src.llms.provider_errors import ProviderRefusal
from src.server.services.runs.stream_errors import error_event_data


class _FakeQuota429Error(RuntimeError):
    def __init__(self, message: str, status_code: int = 429, headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response = httpx.Response(
            status_code,
            request=httpx.Request("POST", "https://example.invalid/v1/messages"),
            headers=headers or {},
        )


def _make_mw(model_name: str = "gemini-4-neon-high-oauth") -> ModelResilienceMiddleware:
    return ModelResilienceMiddleware(primary_name=model_name, max_retries=0)


def _ag_config() -> SimpleNamespace:
    return SimpleNamespace(
        credential_source="oauth",
        credential_payer=CredentialPayer("subscription", "Google Antigravity"),
    )


def _attach_trace(exc: BaseException, model: str = "gemini-4-neon-high-oauth") -> None:
    setattr(
        exc,
        "__model_resilience__",
        {
            "model": model,
            "billing_type": "oauth",
            "pricing_provider": "antigravity-oauth",
            "attempted_models": [
                {"model": model, "error": str(exc), "status_code": 429, "attempts": 1}
            ],
        },
    )


def test_formatters_omit_time_when_expires_at_is_none() -> None:
    msg = format_quota_cooldown_message("demo-model", None)
    assert "demo-model" in msg
    assert "预计" not in msg
    assert "稍后再派" in msg

    vendor_msg = format_cooldown_refusal_message(
        "demo-model", None, shared_antigravity_vendor=True
    )
    assert "demo-model" in vendor_msg
    assert "预计" not in vendor_msg
    assert "稍后再试" in vendor_msg

    # bool must not be coerced to an epoch timestamp (1970-01-01)
    bool_msg = format_quota_cooldown_message("demo-model", True)
    assert "预计" not in bool_msg


def test_formatters_include_time_when_expires_at_provided() -> None:
    reset_dt = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
    expected = _format_deployment_recovery_time(reset_dt)

    msg = format_quota_cooldown_message("demo-model", reset_dt.timestamp())
    assert expected in msg
    assert "预计" in msg

    vendor_msg = format_cooldown_refusal_message(
        "demo-model", reset_dt.timestamp(), shared_antigravity_vendor=True
    )
    assert expected in vendor_msg
    assert "预计" in vendor_msg


def test_failure_frames_omit_until_without_provider_reset_and_keep_internal_horizon() -> None:
    now_dt = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    mw = _make_mw()
    exc = _FakeQuota429Error("Subscription quota exhausted for this window", 429)

    horizon, frozen_refusal, frozen_expires_at = evaluate_cooldown(
        mw, exc, now_epoch=now_ts
    )

    # Internal retry / Redis cooldown pacing still uses the 600s default.
    assert horizon == float(DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS)
    assert frozen_expires_at == pytest.approx(now_ts + DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS)
    assert getattr(exc, "_dalton_reset_at_synthetic", False) is True
    # The user-visible ProviderRefusal carries no fabricated reset timestamp.
    assert isinstance(frozen_refusal, ProviderRefusal)
    assert frozen_refusal.reason == "plan_limit"
    assert frozen_refusal.until is None

    # Simulate middleware attaching frozen_refusal before re-raising.
    exc.provider_refusal = frozen_refusal  # type: ignore[attr-defined]
    _attach_trace(exc)

    main_frame = error_event_data(
        "thread-main", str(exc), exc=exc, config=_ag_config()
    )
    assert main_frame["plan_limit"]["until"] is None

    sub_frame = build_subagent_error_frame(exc)
    assert sub_frame is not None
    assert sub_frame["plan_limit"]["until"] is None


def test_failure_frames_show_until_when_provider_reports_reset_time() -> None:
    now_dt = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    expected_dt = now_dt + timedelta(minutes=10)
    mw = _make_mw()
    exc = _FakeQuota429Error("Individual quota reached. Resets in 10m0s.", 429)

    horizon, frozen_refusal, frozen_expires_at = evaluate_cooldown(
        mw, exc, now_epoch=now_ts
    )

    assert horizon == pytest.approx(600.0)
    assert frozen_expires_at == pytest.approx(expected_dt.timestamp())
    assert isinstance(frozen_refusal, ProviderRefusal)
    assert frozen_refusal.reason == "plan_limit"
    assert frozen_refusal.until is not None
    assert frozen_refusal.until.isoformat() == expected_dt.isoformat()

    exc.provider_refusal = frozen_refusal  # type: ignore[attr-defined]
    _attach_trace(exc)

    main_frame = error_event_data(
        "thread-main", str(exc), exc=exc, config=_ag_config()
    )
    assert main_frame["plan_limit"]["until"] == expected_dt.isoformat()

    sub_frame = build_subagent_error_frame(exc)
    assert sub_frame is not None
    assert sub_frame["plan_limit"]["until"] == expected_dt.isoformat()


def test_build_benched_refusal_never_fabricates_until_for_synthetic_raw_exception() -> None:
    mw = _make_mw()
    exc = _FakeQuota429Error("Individual quota reached.", 429)
    exc._dalton_reset_at_synthetic = True  # type: ignore[attr-defined]
    remembered = (time.monotonic() + 600.0, exc)

    benched_exc, status = build_benched_refusal(mw, "gemini-4-neon-high-oauth", remembered)
    assert status == 429
    assert isinstance(benched_exc, _RemoteQuotaExhaustedError)
    assert benched_exc.provider_refusal.until is None
    assert "预计" not in str(benched_exc)


def test_apply_remote_quota_state_omits_eta_for_rate_limit_without_provider_reset() -> None:
    mw = _make_mw()
    future_ts = datetime.now(timezone.utc).timestamp() + 600.0
    payload = {
        "expires_at": future_ts,
        "provider_reset_at": None,
        "status_code": 429,
        "model": "gemini-4-neon-high-oauth",
        "refusal": {"reason": "rate_limited"},
    }
    assert apply_remote_quota_state(mw, "scope-rl", "gemini-4-neon-high-oauth", payload) is True
    exc = mw._quota_exhausted["scope-rl"][1]
    assert "预计" not in str(exc)


@pytest.mark.asyncio
async def test_check_oauth_quota_cooldown_info_omits_eta_without_provider_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    future_ts = datetime.now(timezone.utc).timestamp() + 600.0
    reset_dt = datetime.fromtimestamp(future_ts, tz=timezone.utc)
    expected_label = _format_deployment_recovery_time(reset_dt)
    fake_store: dict[str, Any] = {}

    class _FakeCache:
        async def get(self, key: str) -> Any:
            return fake_store.get(key)

    from src.utils.cache import redis_cache as redis_cache_mod

    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=_FakeCache()),
    )
    monkeypatch.setattr(
        mr_dalton,
        "quota_redis_key",
        create_autospec(
            mr_dalton.quota_redis_key,
            return_value="dalton:quota_exhausted:u1:antigravity-oauth:vendor:google:c1",
        ),
    )

    client = SimpleNamespace(
        _dalton_billing_type="oauth",
        _dalton_manifest_model="gemini-4-neon-high-oauth",
    )
    monkeypatch.setattr(mr_dalton, "_stamped", lambda _c, key: "oauth" if key == "billing_type" else "gemini-4-neon-high-oauth")

    # Without provider_reset_at -> no ETA rendered
    fake_store["dalton:quota_exhausted:u1:antigravity-oauth:vendor:google:c1"] = {
        "expires_at": future_ts,
        "provider_reset_at": None,
        "status_code": 429,
        "model": "gemini-4-neon-high-oauth",
        "refusal": {"reason": "rate_limited"},
    }
    msg_no_reset, reason = await check_oauth_quota_cooldown_info(client, model_name="gemini-4-neon-high-oauth")
    assert reason == "rate_limited"
    assert msg_no_reset is not None
    assert "预计" not in msg_no_reset

    # With provider_reset_at -> ETA rendered
    fake_store["dalton:quota_exhausted:u1:antigravity-oauth:vendor:google:c1"] = {
        "expires_at": future_ts,
        "provider_reset_at": reset_dt.isoformat(),
        "status_code": 429,
        "model": "gemini-4-neon-high-oauth",
        "refusal": {"reason": "rate_limited"},
    }
    msg_with_reset, reason2 = await check_oauth_quota_cooldown_info(client, model_name="gemini-4-neon-high-oauth")
    assert reason2 == "rate_limited"
    assert msg_with_reset is not None
    assert expected_label in msg_with_reset

    # Sanity check: OpenAI RateLimitError with Retry-After header still exposes real reset time
    mw = _make_mw("gpt-6-oauth")
    now_ts = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc).timestamp()
    rl_exc = openai.RateLimitError(
        "Error code: 429 - usage limit reached",
        response=httpx.Response(
            429,
            request=httpx.Request("POST", "https://example.invalid/v1/responses"),
            headers={"Retry-After": "900"},
        ),
        body={"error": {"type": "usage_limit_reached", "message": "limit reached"}},
    )
    _h, fr, fe = evaluate_cooldown(mw, rl_exc, now_epoch=now_ts)
    assert fe == pytest.approx(now_ts + 900.0)
    assert fr.until is not None
    assert fr.until.timestamp() == pytest.approx(now_ts + 900.0)


def test_failure_frames_show_real_anthropic_unified_reset_not_600s() -> None:
    now_dt = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    real_reset_dt = now_dt + timedelta(seconds=60)
    mw = _make_mw("claude-sonnet-5-oauth")

    exc = _FakeQuota429Error(
        "Subscription quota exhausted for this window",
        429,
        headers={
            "anthropic-ratelimit-unified-reset": str(int(real_reset_dt.timestamp())),
        },
    )

    horizon, frozen_refusal, frozen_expires_at = evaluate_cooldown(
        mw, exc, now_epoch=now_ts
    )

    # Internal cooldown pacing still uses the 600s default.
    assert horizon == float(DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS)
    assert frozen_expires_at == pytest.approx(now_ts + DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS)
    # User-visible refusal & failure frames show the upstream +60s reset time.
    assert isinstance(frozen_refusal, ProviderRefusal)
    assert frozen_refusal.reason == "plan_limit"
    assert frozen_refusal.until == real_reset_dt

    exc.provider_refusal = frozen_refusal  # type: ignore[attr-defined]
    _attach_trace(exc, model="claude-sonnet-5-oauth")

    main_frame = error_event_data(
        "thread-main", str(exc), exc=exc, config=_ag_config()
    )
    assert main_frame["plan_limit"]["until"] == real_reset_dt.isoformat()

    sub_frame = build_subagent_error_frame(exc)
    assert sub_frame is not None
    assert sub_frame["plan_limit"]["until"] == real_reset_dt.isoformat()


def test_failure_frames_use_refused_window_reset_not_longer_other_window() -> None:
    now_dt = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    five_hour_reset = now_dt + timedelta(seconds=60)
    seven_day_reset = now_dt + timedelta(days=3)
    mw = _make_mw("claude-sonnet-5-oauth")

    exc = _FakeQuota429Error(
        "Subscription quota exhausted for this window",
        429,
        headers={
            "anthropic-ratelimit-unified-status": "rejected",
            "anthropic-ratelimit-unified-overage-status": "rejected",
            "anthropic-ratelimit-unified-representative-claim": "five_hour",
            "anthropic-ratelimit-unified-reset": str(int(five_hour_reset.timestamp())),
            "anthropic-ratelimit-unified-7d-reset": str(int(seven_day_reset.timestamp())),
        },
    )

    horizon, frozen_refusal, frozen_expires_at = evaluate_cooldown(
        mw, exc, now_epoch=now_ts
    )

    # Internal cooldown pacing still uses the 600s default.
    assert horizon == float(DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS)
    assert frozen_expires_at == pytest.approx(now_ts + DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS)
    assert isinstance(frozen_refusal, ProviderRefusal)
    assert frozen_refusal.reason == "plan_limit"
    assert frozen_refusal.window == "five_hour"
    assert frozen_refusal.until == five_hour_reset

    exc.provider_refusal = frozen_refusal  # type: ignore[attr-defined]
    _attach_trace(exc, model="claude-sonnet-5-oauth")

    main_frame = error_event_data(
        "thread-main", str(exc), exc=exc, config=_ag_config()
    )
    assert main_frame["plan_limit"]["until"] == five_hour_reset.isoformat()

    sub_frame = build_subagent_error_frame(exc)
    assert sub_frame is not None
    assert sub_frame["plan_limit"]["until"] == five_hour_reset.isoformat()


def test_refused_window_header_beats_later_unified_reset() -> None:
    now_dt = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    five_hour_reset = now_dt + timedelta(seconds=60)
    unified_reset = now_dt + timedelta(seconds=300)
    mw = _make_mw("claude-sonnet-5-oauth")

    exc = _FakeQuota429Error(
        "Subscription quota exhausted for this window",
        429,
        headers={
            "anthropic-ratelimit-unified-status": "rejected",
            "anthropic-ratelimit-unified-overage-status": "rejected",
            "anthropic-ratelimit-unified-representative-claim": "five_hour",
            "anthropic-ratelimit-unified-reset": str(int(unified_reset.timestamp())),
            "anthropic-ratelimit-unified-5h-reset": str(int(five_hour_reset.timestamp())),
        },
    )

    horizon, frozen_refusal, _ = evaluate_cooldown(mw, exc, now_epoch=now_ts)

    assert horizon == float(DEFAULT_QUOTA_EXHAUSTION_TTL_SECONDS)
    assert isinstance(frozen_refusal, ProviderRefusal)
    assert frozen_refusal.window == "five_hour"
    assert frozen_refusal.until == five_hour_reset
