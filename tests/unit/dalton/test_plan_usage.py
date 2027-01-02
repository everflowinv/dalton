"""Unit tests for Dalton subscription plan usage parsers, readers, registry, and route."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest
from fastapi import HTTPException

from src.dalton.llm import plan_usage
from src.dalton.llm.providers.antigravity.client import (
    ANTIGRAVITY_DEFAULT_BASE_URL,
    ANTIGRAVITY_USER_AGENT,
)
from src.dalton.llm.providers.claude_oauth.client import _ANTHROPIC_OAUTH_BETA
from src.llms.claude_code import PLAN_LIMITS
from src.server.app import oauth as oauth_app
from src.server.models.plan_use import PlanReading, PlanUse, SubscriptionUsage
from src.server.services import subscription_usage as sub_usage_mod
from src.server.services.oauth_protocol import TokenSet
from src.server.services.oauth_providers import SUBSCRIPTIONS

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
SOON = NOW + timedelta(hours=2)
LATER = NOW + timedelta(days=5)
PAST = NOW - timedelta(minutes=5)


def _tokens(access: str = "tok-secret-123") -> TokenSet:
    return TokenSet(access, "ref-secret-456", LATER, account_id="acct-1")


def test_claude_plan_reading_normal_full_scoped_and_invalid() -> None:
    payload = {
        "five_hour": {"utilization": 25.0, "resets_at": SOON.isoformat()},
        "seven_day": {"utilization": 100.0, "resets_at": LATER.isoformat()},
        "limits": [
            {
                "kind": "weekly_all",
                "percent": 100,
                "resets_at": LATER.isoformat(),
                "scope": None,
            },
            {
                "kind": "weekly_scoped",
                "percent": 100,
                "resets_at": LATER.isoformat(),
                "scope": {"model": {"id": None, "display_name": "Fable"}},
            },
            {
                "kind": "weekly_scoped",
                "percent": 100,
                "resets_at": LATER.isoformat(),
                "scope": {"model": {"id": None, "display_name": "Opus"}},
            },
            {
                "kind": "weekly_scoped",
                "percent": 100,
                "resets_at": LATER.isoformat(),
                "scope": {"model": {"id": None, "display_name": "Sonnet"}},
            },
            {
                "kind": "weekly_scoped",
                "percent": 50,
                "resets_at": LATER.isoformat(),
                "scope": {"model": {"id": None, "display_name": "Fable"}},
            },
            {
                "kind": "weekly_scoped",
                "percent": 100,
                "resets_at": PAST.isoformat(),
                "scope": {"model": {"id": None, "display_name": "Opus"}},
            },
            {
                "kind": "weekly_scoped",
                "percent": 100,
                "resets_at": LATER.isoformat(),
                "scope": {"model": {"id": None, "display_name": "Unknown"}},
            },
        ],
    }
    reading = plan_usage.claude_plan_reading(payload, NOW)
    assert reading.five_hour == PlanUse(used=0.25, resets_at=SOON)
    assert reading.seven_day == PlanUse(used=1.0, resets_at=LATER)
    assert [(h.window, h.family, h.until) for h in reading.limits] == [
        ("seven_day", None, LATER),
        (
            next((w for w, f in PLAN_LIMITS.items() if f == "fable"), None),
            "fable",
            LATER,
        ),
        (
            next((w for w, f in PLAN_LIMITS.items() if f == "opus"), None),
            "opus",
            LATER,
        ),
        (
            next((w for w, f in PLAN_LIMITS.items() if f == "sonnet"), None),
            "sonnet",
            LATER,
        ),
    ]

    bad = {
        "five_hour": {"utilization": True, "resets_at": SOON.isoformat()},
        "seven_day": {"utilization": float("nan"), "resets_at": LATER.isoformat()},
    }
    empty = plan_usage.claude_plan_reading(bad, NOW)
    assert empty.five_hour is None and empty.seven_day is None and empty.limits == []

    missing_or_past = {
        "five_hour": {"utilization": 10, "resets_at": None},
        "seven_day": {"utilization": 10, "resets_at": PAST.isoformat()},
    }
    empty2 = plan_usage.claude_plan_reading(missing_or_past, NOW)
    assert empty2.five_hour is None and empty2.seven_day is None and empty2.limits == []


def test_grok_plan_reading_weekly_full_other_period_and_failure() -> None:
    weekly = {
        "ok": True,
        "credit_usage_percent": 19.0,
        "current_period": {
            "type": "USAGE_PERIOD_TYPE_WEEKLY",
            "start": PAST.isoformat(),
            "end": LATER.isoformat(),
        },
    }
    reading = plan_usage.grok_plan_reading(weekly, NOW)
    assert reading.five_hour is None
    assert reading.seven_day == PlanUse(used=0.19, resets_at=LATER)
    assert reading.limits == []

    full = {
        "ok": True,
        "credit_usage_percent": 100.0,
        "current_period": {
            "type": "USAGE_PERIOD_TYPE_WEEKLY",
            "end": LATER.isoformat(),
        },
    }
    full_reading = plan_usage.grok_plan_reading(full, NOW)
    assert full_reading.seven_day == PlanUse(used=1.0, resets_at=LATER)
    assert len(full_reading.limits) == 1
    assert (full_reading.limits[0].window, full_reading.limits[0].until) == ("seven_day", LATER)

    monthly = {
        "ok": True,
        "credit_usage_percent": 40.0,
        "current_period": {
            "type": "USAGE_PERIOD_TYPE_MONTHLY",
            "end": LATER.isoformat(),
        },
    }
    other = plan_usage.grok_plan_reading(monthly, NOW)
    assert other.five_hour is None and other.seven_day is None and other.limits == []

    expired = {
        "ok": True,
        "credit_usage_percent": 100.0,
        "current_period": {
            "type": "USAGE_PERIOD_TYPE_WEEKLY",
            "end": PAST.isoformat(),
        },
    }
    exp_reading = plan_usage.grok_plan_reading(expired, NOW)
    assert exp_reading.seven_day is None and exp_reading.limits == []

    with pytest.raises(RuntimeError):
        plan_usage.grok_plan_reading({"ok": False, "error": "http_502"}, NOW)


def test_antigravity_plan_reading_reports_only_gemini_clamps_and_never_limits() -> None:
    sooner = NOW + timedelta(hours=1)
    payload = {
        "groups": [
            {
                "displayName": "Gemini Models",
                "buckets": [
                    {
                        "bucketId": "gemini-weekly",
                        "window": "weekly",
                        "resetTime": LATER.isoformat().replace("+00:00", "Z"),
                        "remainingFraction": -0.1,  # clamps to 1.0 used
                    },
                    {
                        "bucketId": "gemini-5h",
                        "window": "5h",
                        "resetTime": SOON.isoformat().replace("+00:00", "Z"),
                        "remainingFraction": 1.2,  # clamps to 0.0 used
                    },
                    {
                        "bucketId": "gemini-5h",
                        "window": "5h",
                        "resetTime": PAST.isoformat().replace("+00:00", "Z"),
                        "remainingFraction": 0.0,  # expired, ignored
                    },
                ],
            },
            {
                "displayName": "Claude and GPT models",
                "buckets": [
                    {
                        "bucketId": "3p-weekly",
                        "window": "weekly",
                        "resetTime": sooner.isoformat().replace("+00:00", "Z"),
                        "remainingFraction": 0.0,  # other group, ignored
                    },
                    {
                        "bucketId": "3p-5h",
                        "window": "5h",
                        "resetTime": sooner.isoformat().replace("+00:00", "Z"),
                        "remainingFraction": 0.0,  # other group, ignored
                    },
                ],
            },
        ]
    }
    reading = plan_usage.antigravity_plan_reading(payload, NOW)
    assert reading.five_hour == PlanUse(used=0.0, resets_at=SOON)
    assert reading.seven_day == PlanUse(used=1.0, resets_at=LATER)
    assert reading.limits == []


@pytest.mark.asyncio
async def test_read_claude_usage_request_and_error() -> None:
    seen: list[httpx.Request] = []
    future_reset = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.headers.get("x-fail"):
            return httpx.Response(503, text="secret-upstream-body")
        return httpx.Response(
            200,
            json={"seven_day": {"utilization": 12.5, "resets_at": future_reset}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reading = await plan_usage.read_claude_usage(_tokens(), client=client)
    assert len(seen) == 1
    req = seen[0]
    assert req.method == "GET"
    assert str(req.url) == "https://api.anthropic.com/api/oauth/usage"
    assert req.headers["authorization"] == "Bearer tok-secret-123"
    assert req.headers["anthropic-beta"] == _ANTHROPIC_OAUTH_BETA
    assert req.headers["accept"] == "application/json"
    assert reading.seven_day is not None and reading.seven_day.used == 0.125

    def fail_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="internal-body")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await plan_usage.read_claude_usage(_tokens(), client=client)


@pytest.mark.asyncio
async def test_read_grok_usage_reuses_fetch_xai_billing() -> None:
    seen: list[httpx.Request] = []
    future_end = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "config": {"creditUsagePercent": 33.0},
                "currentPeriod": {
                    "type": "USAGE_PERIOD_TYPE_WEEKLY",
                    "end": future_end,
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reading = await plan_usage.read_grok_usage(_tokens(), client=client)
    assert len(seen) == 1
    assert seen[0].method == "GET"
    assert seen[0].url.path.endswith("/billing")
    assert seen[0].url.params.get("format") == "credits"
    assert seen[0].headers["authorization"] == "Bearer tok-secret-123"
    assert reading.seven_day is not None and reading.seven_day.used == 0.33

    def fail_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="expired")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as client:
        with pytest.raises(RuntimeError):
            await plan_usage.read_grok_usage(_tokens(), client=client)


@pytest.mark.asyncio
async def test_read_antigravity_usage_request_and_error() -> None:
    seen: list[httpx.Request] = []
    future_reset = (datetime.now(timezone.utc) + timedelta(days=4)).isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "groups": [
                    {
                        "displayName": "Gemini Models",
                        "buckets": [
                            {
                                "window": "weekly",
                                "resetTime": future_reset,
                                "remainingFraction": 0.75,
                            }
                        ],
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        reading = await plan_usage.read_antigravity_usage(_tokens(), client=client)
    assert len(seen) == 1
    req = seen[0]
    assert req.method == "POST"
    assert str(req.url) == f"{ANTIGRAVITY_DEFAULT_BASE_URL}/v1internal:retrieveUserQuotaSummary"
    assert req.content == b"{}"
    assert req.headers["authorization"] == "Bearer tok-secret-123"
    assert req.headers["user-agent"] == ANTIGRAVITY_USER_AGENT
    assert reading.seven_day is not None and reading.seven_day.used == 0.25
    assert reading.limits == []

    def fail_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="no valid license")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await plan_usage.read_antigravity_usage(_tokens(), client=client)


@pytest.mark.asyncio
async def test_subscriptions_registry_and_oauth_usage_route_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for pid in ("codex-oauth", "claude-oauth", "antigravity-oauth", "xai-oauth"):
        assert SUBSCRIPTIONS[pid].read_usage is not None
    assert SUBSCRIPTIONS["muse-oauth"].read_usage is None

    monkeypatch.setattr(
        "src.dalton.capabilities.require_subscription_oauth_enabled",
        lambda: None,
    )
    called: list[tuple[str, str]] = []
    sample = SubscriptionUsage(
        five_hour=PlanUse(used=0.1, resets_at=SOON),
        observed_at=NOW,
        account_id=None,
    )

    async def fake_read_route(
        user_id: str,
        provider: str,
        *,
        fetch: Any,
        get_connection: Any = None,
    ) -> SubscriptionUsage:
        called.append((user_id, provider))
        assert fetch is oauth_app.subscription_usage
        return sample

    import src.dalton.personal_credentials as pc

    orig_read_route = pc.read_route_subscription_usage
    monkeypatch.setattr(
        pc,
        "read_route_subscription_usage",
        create_autospec(orig_read_route, side_effect=fake_read_route),
    )

    for key, provider in (
        ("claude", "claude-oauth"),
        ("xai", "xai-oauth"),
        ("antigravity", "antigravity-oauth"),
    ):
        got = await oauth_app.oauth_usage(key, "u-1")
        assert got == sample
        assert called[-1] == ("u-1", provider)

    with pytest.raises(HTTPException) as not_found:
        await oauth_app.oauth_usage("unknown-line", "u-1")
    assert not_found.value.status_code == 404

    async def fail_unavailable(
        user_id: str,
        provider: str,
        *,
        fetch: Any,
        get_connection: Any = None,
    ) -> SubscriptionUsage:
        raise sub_usage_mod.UsageUnavailable("boom")

    monkeypatch.setattr(
        pc,
        "read_route_subscription_usage",
        create_autospec(orig_read_route, side_effect=fail_unavailable),
    )
    for key, expected_name in (
        ("codex", "OpenAI"),
        ("claude", "Claude"),
        ("xai", "Grok"),
        ("antigravity", "Google Antigravity"),
    ):
        with pytest.raises(HTTPException) as err:
            await oauth_app.oauth_usage(key, "u-1")
        assert err.value.status_code == 502
        assert err.value.error["message"].startswith(f"{expected_name} ")


def test_plan_reading_return_type() -> None:
    reading = plan_usage.antigravity_plan_reading({}, NOW)
    assert isinstance(reading, PlanReading)
