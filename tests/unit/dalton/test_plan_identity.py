"""Unit tests for OAuth plan identity readers, Redis mark/guard, redaction ordering, and Grok refresh."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

from src.dalton import personal_credentials as pc
from src.dalton.llm import plan_identity as pi
from src.dalton.llm import subscriptions as subs
from src.dalton.llm.providers.antigravity.client import (
    ANTIGRAVITY_DEFAULT_BASE_URL,
    ANTIGRAVITY_USER_AGENT,
)
from src.dalton.llm.providers.claude_oauth.client import _ANTHROPIC_OAUTH_BETA
from src.dalton.llm.providers.xai_grok.oauth import XAI_PROXY_BASE_URL
from src.server.database import oauth_tokens as oauth_tokens_db
from src.utils.cache import redis_cache as redis_cache_mod

T1 = datetime(2027, 1, 1, 10, 0, tzinfo=timezone.utc)
T2 = datetime(2027, 1, 1, 11, 0, tzinfo=timezone.utc)


class _FakeRedisClient:
    def __init__(self) -> None:
        self.data: dict[str, tuple[str, int | None]] = {}

    async def set(
        self,
        key: str,
        value: str,
        *,
        nx: bool = False,
        ex: int | None = None,
    ) -> bool | None:
        if nx and key in self.data:
            return None
        self.data[key] = (value, ex)
        return True


class _FakeCache:
    def __init__(self, *, enabled: bool = True, client: Any = None) -> None:
        self.enabled = enabled
        self.client = client


def test_parse_claude_antigravity_and_xai_identity() -> None:
    assert pi.parse_claude_identity(
        {
            "account": {"email": "user@example.com", "has_claude_max": True},
            "organization": {"plan_display_name": "Ultra"},
        }
    ) == pi.PlanIdentity(email="user@example.com", plan_type="Ultra")
    assert pi.parse_claude_identity(
        {"account": {"email": "user@example.com", "has_claude_max": True}}
    ) == pi.PlanIdentity(email="user@example.com", plan_type="Max")
    assert pi.parse_claude_identity(
        {"account": {"has_claude_pro": True}}
    ) == pi.PlanIdentity(email=None, plan_type="Pro")
    for bad in ({"account": "bad", "organization": 123}, {}, None):
        with pytest.raises(ValueError):
            pi.parse_claude_identity(bad)

    assert pi.parse_antigravity_identity(
        {"paidTier": {"name": "Google AI Ultra"}}
    ) == pi.PlanIdentity(email=None, plan_type="Google AI Ultra")
    assert pi.parse_antigravity_identity({"currentTier": {"id": "free-tier"}}) == pi.PlanIdentity()
    assert pi.parse_antigravity_identity({"paidTier": None}) == pi.PlanIdentity()
    assert pi.parse_antigravity_identity({"paidTier": {"name": 42}}) == pi.PlanIdentity()
    for bad in ({}, {"other": 1}, None):
        with pytest.raises(ValueError):
            pi.parse_antigravity_identity(bad)

    assert pi.parse_xai_identity(
        {"subscription_tier_display": "SuperGrok Plus"}
    ) == pi.PlanIdentity(email=None, plan_type="SuperGrok Plus")
    assert pi.parse_xai_identity({"subscription_tier_display": "   "}) == pi.PlanIdentity()
    assert pi.parse_xai_identity({"subscription_tier_display": None}) == pi.PlanIdentity()
    for bad in ({}, {"other": "x"}, []):
        with pytest.raises(ValueError):
            pi.parse_xai_identity(bad)


@pytest.mark.asyncio
async def test_identity_http_readers() -> None:
    seen: list[httpx.Request] = []

    def claude_handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200,
            json={
                "account": {"email": "user@example.com"},
                "organization": {"plan_display_name": "Ultra"},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(claude_handler)) as client:
        got = await pi.read_claude_identity("tok-1", client=client)
    assert got == pi.PlanIdentity(email="user@example.com", plan_type="Ultra")
    assert seen[-1].method == "GET"
    assert str(seen[-1].url) == pi.CLAUDE_PROFILE_URL
    assert seen[-1].headers["anthropic-beta"] == _ANTHROPIC_OAUTH_BETA

    def ag_handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"paidTier": {"name": "Google AI Ultra"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(ag_handler)) as client:
        got_ag = await pi.read_antigravity_identity("tok-2", client=client)
    assert got_ag == pi.PlanIdentity(email=None, plan_type="Google AI Ultra")
    assert seen[-1].method == "POST"
    assert str(seen[-1].url) == f"{ANTIGRAVITY_DEFAULT_BASE_URL}/v1internal:loadCodeAssist"
    assert seen[-1].headers["user-agent"] == ANTIGRAVITY_USER_AGENT
    assert b'"ideType":"ANTIGRAVITY"' in seen[-1].content or b'"ideType": "ANTIGRAVITY"' in seen[-1].content

    def xai_handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"subscription_tier_display": "SuperGrok Plus"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(xai_handler)) as client:
        got_xai = await pi.read_xai_identity("tok-3", client=client)
    assert got_xai == pi.PlanIdentity(email=None, plan_type="SuperGrok Plus")
    assert seen[-1].method == "GET"
    assert str(seen[-1].url) == f"{XAI_PROXY_BASE_URL}/settings"
    assert seen[-1].headers["x-xai-token-auth"] == "xai-grok-cli"


@pytest.mark.asyncio
async def test_refresh_oauth_plan_identity_mark_failure_reconnect_and_token_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _FakeRedisClient()
    cache = _FakeCache(enabled=True, client=redis)
    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=cache),
    )
    orig_get_tokens = oauth_tokens_db.get_oauth_tokens
    monkeypatch.setattr(
        oauth_tokens_db,
        "get_oauth_tokens",
        create_autospec(
            orig_get_tokens,
            return_value={"access_token": "acc-1", "refresh_token": "ref-1"},
        ),
    )
    orig_update = pi.update_oauth_plan_identity
    update_spy = create_autospec(orig_update, return_value=True)
    monkeypatch.setattr(pi, "update_oauth_plan_identity", update_spy)

    calls: list[str] = []

    async def ok_reader(tok: str) -> pi.PlanIdentity:
        calls.append(tok)
        return pi.PlanIdentity(email="user@example.com", plan_type="Ultra")

    monkeypatch.setitem(pi.PLAN_IDENTITY_READERS, "claude-oauth", ok_reader)

    row = {"account_id": "", "email": None, "plan_type": None, "updated_at": T1, "needs_reauth_at": None}
    updated = await pi.refresh_oauth_plan_identity("u-1", "claude-oauth", row, owner_user_id="u-1")
    assert updated["email"] == "user@example.com"
    assert updated["plan_type"] == "Ultra"
    assert calls == ["acc-1"]
    assert update_spy.await_count == 1
    assert any(ttl == pi.SUCCESS_MARK_TTL_S for _v, ttl in redis.data.values())

    # Second read with same connection is blocked by Redis mark.
    await pi.refresh_oauth_plan_identity("u-1", "claude-oauth", row, owner_user_id="u-1")
    assert calls == ["acc-1"]

    # Reconnect (new updated_at) triggers a fresh read.
    reconnected = {**row, "updated_at": T2}
    await pi.refresh_oauth_plan_identity("u-1", "claude-oauth", reconnected, owner_user_id="u-1")
    assert calls == ["acc-1", "acc-1"]

    # Refresh token moved on -> update returns False -> original row preserved.
    update_spy.return_value = False
    moved_row = {**row, "updated_at": datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)}
    kept = await pi.refresh_oauth_plan_identity("u-1", "claude-oauth", moved_row, owner_user_id="u-1")
    assert kept["email"] is None and kept["plan_type"] is None

    # Reader failure does not raise, keeps existing row, sets 10m failure mark.
    async def fail_reader(_tok: str) -> pi.PlanIdentity:
        raise TimeoutError("boom")

    monkeypatch.setitem(pi.PLAN_IDENTITY_READERS, "claude-oauth", fail_reader)
    fail_row = {**row, "updated_at": datetime(2027, 1, 1, 13, 0, tzinfo=timezone.utc)}
    redis.data.clear()
    after_fail = await pi.refresh_oauth_plan_identity("u-1", "claude-oauth", fail_row, owner_user_id="u-1")
    assert after_fail["email"] is None and after_fail["plan_type"] is None
    assert any(ttl == pi.FAILURE_MARK_TTL_S for _v, ttl in redis.data.values())

    # Redis disabled -> skips read cleanly.
    cache.enabled = False
    orig_calls = len(calls)
    await pi.refresh_oauth_plan_identity("u-1", "claude-oauth", fail_row, owner_user_id="u-1")
    assert len(calls) == orig_calls


@pytest.mark.asyncio
async def test_read_route_oauth_connection_refreshes_before_non_admin_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []

    async def fake_refresh(_uid: str, _prov: str, row: Any, *, owner_user_id: str) -> dict[str, Any]:
        order.append("refresh")
        assert owner_user_id == pc.TEAM_CREDENTIAL_OWNER_ID
        return {**row, "email": "user@example.com", "plan_type": "Ultra"}

    async def fake_fetch(_uid: str, _prov: str, *, owner_user_id: str | None = None) -> dict[str, Any] | None:
        if owner_user_id == pc.TEAM_CREDENTIAL_OWNER_ID:
            return {"account_id": "acct-t", "email": None, "plan_type": None, "needs_reauth_at": None}
        return None

    monkeypatch.setattr(
        pc,
        "is_dalton_auth_enabled",
        create_autospec(pc.is_dalton_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        pc,
        "resolve_route_credential_target",
        create_autospec(pc.resolve_route_credential_target, return_value=("member-1", pc.CREDENTIAL_SCOPE_PERSONAL)),
    )
    monkeypatch.setattr(
        pc,
        "is_caller_admin_for_credential_details",
        create_autospec(pc.is_caller_admin_for_credential_details, return_value=False),
    )
    monkeypatch.setattr(
        pi,
        "refresh_oauth_plan_identity",
        create_autospec(pi.refresh_oauth_plan_identity, side_effect=fake_refresh),
    )

    out = await pc.read_route_oauth_connection("member-1", "claude-oauth", fetch=fake_fetch)
    assert order == ["refresh"]
    assert out is not None
    assert out["email"] is None
    assert out["plan_type"] is None
    assert out["source"] == "team"


@pytest.mark.asyncio
async def test_dalton_oauth_status_team_branch_refreshes_plan_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.app import oauth_native

    orig_get_conn = oauth_native.get_oauth_connection
    monkeypatch.setattr(
        oauth_native,
        "get_oauth_connection",
        create_autospec(
            orig_get_conn,
            return_value={
                "account_id": "acct-t",
                "email": None,
                "plan_type": None,
                "needs_reauth_at": None,
            },
        ),
    )

    async def fake_refresh(_uid: str, prov: str, row: Any, *, owner_user_id: str) -> dict[str, Any]:
        assert prov == "claude-oauth"
        assert owner_user_id == "team-owner"
        return {**row, "email": "user@example.com", "plan_type": "Ultra"}

    monkeypatch.setattr(
        pi,
        "refresh_oauth_plan_identity",
        create_autospec(pi.refresh_oauth_plan_identity, side_effect=fake_refresh),
    )
    status = await oauth_native._dalton_oauth_status(
        "admin-1", "claude-oauth", owner_user_id="team-owner", merge_team=False
    )
    assert status["email"] == "user@example.com"
    assert status["plan_name"] == "Ultra"


@pytest.mark.asyncio
async def test_external_member_sees_own_oauth_identity_and_usage_not_team(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import access_tiers as access_tiers_mod
    from src.server.models.plan_use import PlanUse, SubscriptionUsage

    external_id = "ext-user-1"
    monkeypatch.setattr(
        pc,
        "is_dalton_auth_enabled",
        create_autospec(pc.is_dalton_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        pc,
        "resolve_route_credential_target",
        create_autospec(
            pc.resolve_route_credential_target,
            return_value=(external_id, pc.CREDENTIAL_SCOPE_PERSONAL),
        ),
    )
    monkeypatch.setattr(
        pc,
        "is_caller_admin_for_credential_details",
        create_autospec(pc.is_caller_admin_for_credential_details, return_value=False),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "is_internal_or_admin",
        create_autospec(access_tiers_mod.is_internal_or_admin, return_value=False),
    )
    monkeypatch.setattr(
        pi,
        "refresh_oauth_plan_identity",
        create_autospec(
            pi.refresh_oauth_plan_identity,
            side_effect=lambda _u, _p, row, *, owner_user_id: dict(row),
        ),
    )

    own_row = {
        "account_id": "acct-ext",
        "email": "user@example.com",
        "plan_type": "Ultra",
        "needs_reauth_at": None,
    }
    team_row = {
        "account_id": "acct-team",
        "email": "team@example.com",
        "plan_type": "Max",
        "needs_reauth_at": None,
    }

    async def fetch_own(_actor: str, _prov: str, *, owner_user_id: str | None = None):
        return own_row if owner_user_id == external_id else team_row

    async def fetch_team_only(_actor: str, _prov: str, *, owner_user_id: str | None = None):
        return team_row if owner_user_id == pc.TEAM_CREDENTIAL_OWNER_ID else None

    async def fetch_usage(owner: str, _prov: str) -> SubscriptionUsage:
        return SubscriptionUsage(
            account_id=f"acct-of-{owner}",
            five_hour=PlanUse(used=0.3, resets_at=T2),
            observed_at=T1,
        )

    # Own OAuth login: external member sees own email, plan_type, and usage.
    conn_own = await pc.read_route_oauth_connection(external_id, "claude-oauth", fetch=fetch_own)
    assert conn_own is not None
    assert conn_own["email"] == "user@example.com"
    assert conn_own["plan_type"] == "Ultra"
    usage_own = await pc.read_route_subscription_usage(
        external_id, "claude-oauth", fetch=fetch_usage, get_connection=fetch_own
    )
    assert usage_own is not None and usage_own.account_id == f"acct-of-{external_id}"

    # Team fallback only: external member sees redacted identity and NO usage.
    conn_team = await pc.read_route_oauth_connection(external_id, "claude-oauth", fetch=fetch_team_only)
    assert conn_team is not None
    assert conn_team["email"] is None
    assert conn_team["plan_type"] is None
    assert conn_team["source"] == "team"
    assert (
        await pc.read_route_subscription_usage(
            external_id, "claude-oauth", fetch=fetch_usage, get_connection=fetch_team_only
        )
        is None
    )


@pytest.mark.asyncio
async def test_xai_refresh_does_not_overwrite_with_placeholder_and_plan_name_drops_placeholders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.dalton.llm.providers.xai_grok.oauth as xai_oauth

    monkeypatch.setattr(
        xai_oauth,
        "refresh_tokens",
        create_autospec(
            xai_oauth.refresh_tokens,
            return_value={"access_token": "acc", "refresh_token": "ref", "expires_in": 3600},
        ),
    )
    fresh = await subs._xai_refresh("old-ref")
    assert fresh.plan_type is None

    assert subs._claude_plan_name(None) is None
    assert subs._claude_plan_name("claude") is None
    assert subs._claude_plan_name("Ultra") == "Ultra"
    assert subs._antigravity_plan_name(None) is None
    assert subs._antigravity_plan_name("antigravity") is None
    assert subs._antigravity_plan_name("Google AI Ultra") == "Google AI Ultra"
    assert subs._muse_plan_name(None) is None
    assert subs._muse_plan_name("muse") is None
    assert subs._xai_plan_name(None) is None
    assert subs._xai_plan_name("supergrok") is None
    assert subs._xai_plan_name("SuperGrok") == "SuperGrok"
    assert subs._xai_plan_name("SuperGrok Plus") == "SuperGrok Plus"
