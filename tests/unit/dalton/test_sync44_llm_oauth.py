"""Sync #44 unit tests: Muse/Grok egress & connection pool, Muse zstd opt-out,
OAuthStatus.from_row across Dalton's 5 subscriptions, and team usage scoping.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from unittest.mock import create_autospec

import httpx2
import pytest

from src.dalton import personal_credentials as pc
from src.dalton.llm.providers.muse.client import ChatMuseOpenAI, build_muse_client
from src.dalton.llm.providers.xai_grok.client import build_grok_client
from src.llms.extension.codex import _ZstdTransport
from src.llms.llm import LLM
from src.server.models.oauth import OAuthStatus
from src.server.models.plan_use import PlanUse, SubscriptionUsage
from src.server.services.oauth_providers import SUBSCRIPTIONS


def _make_llm(
    *,
    model: str,
    provider: str,
    base_url: str,
    api_key: str = "test-key",
    egress_transport: Any = None,
    follow_redirects: bool = True,
) -> LLM:
    llm = object.__new__(LLM)
    llm.model = model
    llm.provider = provider
    llm.base_url = base_url
    llm.api_key = api_key
    llm.use_response_api = True
    llm.parameters = {}
    llm.default_headers = {}
    llm.extra_body = None
    llm.egress_transport = egress_transport
    llm.follow_redirects = follow_redirects
    llm.custom_model_name = None
    llm._resolve_api_key = lambda: api_key
    llm._resolve_base_url = lambda param_name="base_url": {param_name: base_url}
    return llm


@pytest.mark.parametrize(
    ("builder", "model", "provider", "base_url"),
    [
        (build_muse_client, "muse-test", "muse-oauth", "https://muse.example.invalid/v1"),
        (build_grok_client, "grok-test", "xai-oauth", "https://grok.example.invalid/v1"),
    ],
)
def test_muse_and_grok_attach_egress_and_no_redirect_and_skip_shared_pool(
    monkeypatch: pytest.MonkeyPatch,
    builder: Any,
    model: str,
    provider: str,
    base_url: str,
) -> None:
    import src.llms.llm as llm_mod

    shared_calls: list[str] = []
    monkeypatch.setattr(
        llm_mod,
        "share_connections",
        lambda _params, family: shared_calls.append(family),
    )

    # 1. With egress_transport: custom transport and follow_redirects=False are attached.
    sentinel_transport = httpx2.MockTransport(lambda req: httpx2.Response(200, json={}))
    families_seen: list[str] = []

    def egress_factory(family: str) -> Any:
        families_seen.append(family)
        return sentinel_transport

    llm_egress = _make_llm(
        model=model,
        provider=provider,
        base_url=base_url,
        egress_transport=egress_factory,
        follow_redirects=True,
    )
    client_egress = builder(llm_egress, cache_key="sess-1")
    assert families_seen == ["openai"]
    assert shared_calls == []
    sync_client = client_egress.root_client._client
    async_client = client_egress.root_async_client._client
    assert sync_client.follow_redirects is False
    assert async_client.follow_redirects is False
    assert sync_client._transport is sentinel_transport
    assert async_client._transport is sentinel_transport

    # 2. Without egress_transport and follow_redirects=False: no-redirect is enforced.
    llm_no_redirect = _make_llm(
        model=model,
        provider=provider,
        base_url=base_url,
        egress_transport=None,
        follow_redirects=False,
    )
    client_no_redirect = builder(llm_no_redirect, cache_key="sess-2")
    assert shared_calls == []
    assert client_no_redirect.root_client._client.follow_redirects is False
    assert client_no_redirect.root_async_client._client.follow_redirects is False

    # 3. Without egress_transport and follow_redirects=True: still skips shared pool.
    llm_plain = _make_llm(
        model=model,
        provider=provider,
        base_url=base_url,
        egress_transport=None,
        follow_redirects=True,
    )
    builder(llm_plain, cache_key="sess-3")
    assert shared_calls == []


def test_muse_does_not_compress_large_requests_over_512kib() -> None:
    seen_headers: list[httpx2.Headers] = []
    seen_bodies: list[bytes] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_headers.append(request.headers)
        seen_bodies.append(request.content)
        return httpx2.Response(
            200,
            json={"id": "resp_1", "object": "response", "output": [], "usage": {}},
        )

    transport = httpx2.MockTransport(handler)
    sync_http = httpx2.Client(transport=transport)
    async_http = httpx2.AsyncClient(transport=transport)

    muse = ChatMuseOpenAI(
        model="muse-test",
        api_key="test-key",
        base_url="https://muse.example.invalid/v1",
        http_client=sync_http,
        http_async_client=async_http,
    )
    assert not isinstance(muse.root_client._client._transport, _ZstdTransport)
    assert not isinstance(muse.root_async_client._client._transport, _ZstdTransport)

    payload = b'{"input":"' + (b"a" * (600 * 1024)) + b'"}'
    response = muse.root_client._client.post(
        "https://muse.example.invalid/v1/responses",
        content=payload,
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 200
    assert len(seen_bodies) == 1
    assert seen_bodies[0] == payload
    assert seen_headers[0].get("content-encoding") is None


@pytest.mark.parametrize(
    ("provider", "plan_type", "expected"),
    [
        ("codex-oauth", "plus", "Plus"),
        ("claude-oauth", "max", "Max"),
        ("claude-oauth", "claude", None),
        ("antigravity-oauth", "antigravity", None),
        ("antigravity-oauth", "Google AI Ultra", "Google AI Ultra"),
        ("muse-oauth", "muse", None),
        ("xai-oauth", "supergrok", None),
        ("xai-oauth", "SuperGrok", "SuperGrok"),
        ("xai-oauth", "SuperGrok Plus", "SuperGrok Plus"),
    ],
)
def test_oauth_status_from_row_returns_plan_name_for_all_five_dalton_subscriptions(
    provider: str,
    plan_type: str,
    expected: str,
) -> None:
    assert provider in SUBSCRIPTIONS
    status = OAuthStatus.from_row(
        {
            "account_id": "acct-1",
            "email": "user@example.com",
            "plan_type": plan_type,
            "expires_at": datetime(2027, 2, 1, tzinfo=timezone.utc),
            "needs_reauth_at": None,
            "last_error_code": None,
        },
        provider,
    )
    assert status.connected is True
    assert status.plan_name == expected


@pytest.mark.asyncio
async def test_team_subscription_usage_visibility_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_usage = SubscriptionUsage(
        account_id="acct-secret-123",
        five_hour=PlanUse(used=0.25, resets_at=datetime(2027, 1, 2, tzinfo=timezone.utc)),
        observed_at=datetime(2027, 1, 1, tzinfo=timezone.utc),
    )

    async def fake_fetch(user_id: str, provider: str) -> SubscriptionUsage:
        assert provider == "codex-oauth"
        return sample_usage.model_copy(update={"account_id": f"acct-of-{user_id}"})

    orig_is_auth_enabled = pc.is_dalton_auth_enabled
    orig_resolve_target = pc.resolve_route_credential_target
    orig_is_admin = pc.is_caller_admin_for_credential_details

    # 1. Single-user mode: returns usage with account_id intact.
    monkeypatch.setattr(pc, "is_dalton_auth_enabled", create_autospec(orig_is_auth_enabled, return_value=False))
    res_single = await pc.read_route_subscription_usage("u-solo", "codex-oauth", fetch=fake_fetch)
    assert res_single is not None
    assert res_single.account_id == "acct-of-u-solo"

    # Multi-user mode tests below.
    monkeypatch.setattr(pc, "is_dalton_auth_enabled", create_autospec(orig_is_auth_enabled, return_value=True))

    # 2. Explicit team route, non-admin -> None (no error raised).
    monkeypatch.setattr(
        pc,
        "resolve_route_credential_target",
        create_autospec(
            orig_resolve_target,
            return_value=(pc.TEAM_CREDENTIAL_OWNER_ID, pc.CREDENTIAL_SCOPE_TEAM),
        ),
    )
    monkeypatch.setattr(
        pc,
        "is_caller_admin_for_credential_details",
        create_autospec(orig_is_admin, return_value=False),
    )
    assert await pc.read_route_subscription_usage("member-1", "codex-oauth", fetch=fake_fetch) is None

    # 3. Explicit team route, admin -> usage with account_id stripped (None).
    monkeypatch.setattr(
        pc,
        "is_caller_admin_for_credential_details",
        create_autospec(orig_is_admin, return_value=True),
    )
    res_team_admin = await pc.read_route_subscription_usage("admin-1", "codex-oauth", fetch=fake_fetch)
    assert res_team_admin is not None
    assert res_team_admin.account_id is None
    assert res_team_admin.five_hour is not None and res_team_admin.five_hour.used == 0.25

    # 4. Personal route with usable personal connection -> owner sees usage with account_id intact.
    monkeypatch.setattr(
        pc,
        "resolve_route_credential_target",
        create_autospec(
            orig_resolve_target,
            return_value=("member-1", pc.CREDENTIAL_SCOPE_PERSONAL),
        ),
    )

    async def conn_with_personal(_actor: str, _provider: str, *, owner_user_id: str | None = None):
        if owner_user_id == "member-1":
            return {"needs_reauth_at": None}
        return {"needs_reauth_at": None}

    monkeypatch.setattr(
        pc,
        "is_caller_admin_for_credential_details",
        create_autospec(orig_is_admin, return_value=False),
    )
    res_personal = await pc.read_route_subscription_usage(
        "member-1",
        "codex-oauth",
        fetch=fake_fetch,
        get_connection=conn_with_personal,
    )
    assert res_personal is not None
    assert res_personal.account_id == "acct-of-member-1"

    # 5. Personal route falling back to team connection -> internal & admin get stripped usage; external gets None.
    from src.dalton import access_tiers as access_tiers_mod

    orig_is_internal_or_admin = access_tiers_mod.is_internal_or_admin

    async def conn_team_only(_actor: str, _provider: str, *, owner_user_id: str | None = None):
        if owner_user_id == pc.TEAM_CREDENTIAL_OWNER_ID:
            return {"needs_reauth_at": None}
        return None

    monkeypatch.setattr(
        pc,
        "is_caller_admin_for_credential_details",
        create_autospec(orig_is_admin, return_value=False),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "is_internal_or_admin",
        create_autospec(orig_is_internal_or_admin, return_value=False),
    )
    assert (
        await pc.read_route_subscription_usage(
            "external-1",
            "codex-oauth",
            fetch=fake_fetch,
            get_connection=conn_team_only,
        )
        is None
    )

    monkeypatch.setattr(
        access_tiers_mod,
        "is_internal_or_admin",
        create_autospec(orig_is_internal_or_admin, return_value=True),
    )
    res_fallback_internal = await pc.read_route_subscription_usage(
        "member-1",
        "codex-oauth",
        fetch=fake_fetch,
        get_connection=conn_team_only,
    )
    assert res_fallback_internal is not None
    assert res_fallback_internal.account_id is None
    assert res_fallback_internal.five_hour is not None and res_fallback_internal.five_hour.used == 0.25

    monkeypatch.setattr(
        pc,
        "is_caller_admin_for_credential_details",
        create_autospec(orig_is_admin, return_value=True),
    )
    res_fallback_admin = await pc.read_route_subscription_usage(
        "admin-1",
        "codex-oauth",
        fetch=fake_fetch,
        get_connection=conn_team_only,
    )
    assert res_fallback_admin is not None
    assert res_fallback_admin.account_id is None


@pytest.mark.asyncio
async def test_oauth_usage_route_uses_real_oauth_owner_id_for_personal_vs_team(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """From oauth_app.oauth_usage through real _oauth_owner_id: member with both
    personal and team logins reads own token; member with team only gets None."""
    from contextlib import asynccontextmanager
    from dataclasses import replace
    from datetime import timedelta

    from src.dalton import credentials as creds
    from src.server.app import oauth as oauth_app
    from src.server.database import oauth_tokens as oauth_tokens_db
    from src.server.models.plan_use import PlanReading
    from src.server.services import subscription_usage as sub_usage_mod

    member_id = "member-usage-1"
    team_id = creds.TEAM_CREDENTIAL_OWNER_ID
    future_exp = datetime.now(timezone.utc) + timedelta(hours=2)

    token_rows: dict[tuple[str, str], dict[str, Any]] = {
        (member_id, "codex-oauth"): {
            "access_token": "tok-personal",
            "refresh_token": "ref-personal",
            "account_id": "acct-personal",
            "email": "member@example.com",
            "plan_type": "plus",
            "expires_at": future_exp,
            "updated_at": datetime.now(timezone.utc),
            "needs_reauth_at": None,
            "last_error_code": None,
        },
        (team_id, "codex-oauth"): {
            "access_token": "tok-team",
            "refresh_token": "ref-team",
            "account_id": "acct-team",
            "email": "team@example.com",
            "plan_type": "team",
            "expires_at": future_exp,
            "updated_at": datetime.now(timezone.utc),
            "needs_reauth_at": None,
            "last_error_code": None,
        },
    }

    class _FakeCur:
        def __init__(self) -> None:
            self._row: dict[str, Any] | None = None

        async def __aenter__(self) -> _FakeCur:
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        async def execute(self, sql: str, params: Any = None) -> None:
            if "FROM user_oauth_tokens" in sql:
                # get_oauth_tokens passes (enc_key, enc_key, user_id, provider);
                # get_oauth_connection passes (user_id, provider).
                uid, prov = params[-2], params[-1]
                row = token_rows.get((uid, prov))
                self._row = dict(row) if row is not None else None
            else:
                self._row = None

        async def fetchone(self) -> dict[str, Any] | None:
            return self._row

    class _FakeConn:
        def cursor(self, row_factory: Any = None) -> _FakeCur:
            return _FakeCur()

    @asynccontextmanager
    async def _fake_get_db_connection(conn: Any = None):
        yield conn if conn is not None else _FakeConn()

    class _FakeCache:
        async def get(self, _key: str) -> None:
            return None

        async def set(self, _key: str, _val: Any, ttl: int | None = None) -> None:
            return None

    seen_tokens: list[tuple[str, str]] = []

    async def _fake_read_usage(tokens: Any) -> PlanReading:
        seen_tokens.append((tokens.access_token, tokens.account_id))
        return PlanReading(
            five_hour=PlanUse(used=0.33, resets_at=future_exp),
            observed_at=datetime.now(timezone.utc),
        )

    from src.dalton import access_tiers as access_tiers_mod

    monkeypatch.setattr(pc, "is_dalton_auth_enabled", create_autospec(pc.is_dalton_auth_enabled, return_value=True))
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
    monkeypatch.setattr(oauth_tokens_db, "get_db_connection", _fake_get_db_connection)
    monkeypatch.setattr(oauth_tokens_db, "get_encryption_key", lambda: "test-key")
    monkeypatch.setattr(sub_usage_mod, "get_cache_client", lambda: _FakeCache())
    monkeypatch.setattr(
        "src.dalton.capabilities.require_subscription_oauth_enabled",
        lambda: None,
    )
    monkeypatch.setattr(
        sub_usage_mod,
        "SUBSCRIPTIONS",
        {
            **sub_usage_mod.SUBSCRIPTIONS,
            "codex-oauth": replace(sub_usage_mod.SUBSCRIPTIONS["codex-oauth"], read_usage=_fake_read_usage),
        },
    )
    monkeypatch.setattr(creds, "get_team_credential_owner_id", lambda: team_id)

    # 1. Both personal and team logged in -> real _oauth_owner_id must stay on member_id.
    res = await oauth_app.oauth_usage("codex", member_id)
    assert res is not None
    assert res.account_id == "acct-personal"
    assert seen_tokens == [("tok-personal", "acct-personal")]

    # 2. Only team logged in -> non-admin gets None without fetching team tokens.
    seen_tokens.clear()
    token_rows.pop((member_id, "codex-oauth"))
    assert await oauth_app.oauth_usage("codex", member_id) is None
    assert seen_tokens == []


def test_team_oauth_usage_endpoint_admin_allowed_and_non_admin_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /api/v1/dalton/team-credentials/oauth/{key}/usage requires admin web
    session and returns usage with account_id=None for admins."""
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    from src.dalton.app import team_credentials_router as team_router_mod
    from src.dalton.deployment_credentials import auth as deploy_auth
    from src.server.app import oauth as oauth_app

    app = FastAPI()
    app.include_router(team_router_mod.oauth_router)

    sample = SubscriptionUsage(
        account_id="acct-team-secret",
        five_hour=PlanUse(used=0.42, resets_at=datetime(2027, 1, 2, tzinfo=timezone.utc)),
        observed_at=datetime(2027, 1, 1, tzinfo=timezone.utc),
    )

    monkeypatch.setattr(
        "src.dalton.capabilities.has_capability",
        lambda _cap: True,
    )
    monkeypatch.setattr(
        "src.dalton.capabilities.require_subscription_oauth_enabled",
        lambda: None,
    )
    monkeypatch.setattr(pc, "is_dalton_auth_enabled", create_autospec(pc.is_dalton_auth_enabled, return_value=True))
    monkeypatch.setattr(
        pc,
        "is_caller_admin_for_credential_details",
        create_autospec(pc.is_caller_admin_for_credential_details, return_value=True),
    )

    async def _fake_subscription_usage(owner: str, provider: str) -> SubscriptionUsage:
        assert owner == pc.TEAM_CREDENTIAL_OWNER_ID
        assert provider == "codex-oauth"
        return sample

    monkeypatch.setattr(
        oauth_app,
        "subscription_usage",
        create_autospec(oauth_app.subscription_usage, side_effect=_fake_subscription_usage),
    )

    client = TestClient(app)

    # Admin web session -> 200 with account_id nulled out.
    app.dependency_overrides[deploy_auth.require_deployment_admin_session] = lambda: "admin-1"
    resp = client.get("/api/v1/dalton/team-credentials/oauth/codex/usage")
    assert resp.status_code == 200
    body = resp.json()
    assert body["account_id"] is None
    assert body["five_hour"]["used"] == 0.42

    # Non-admin -> 403.
    def _deny() -> str:
        raise HTTPException(status_code=403, detail="admin session required")

    app.dependency_overrides[deploy_auth.require_deployment_admin_session] = _deny
    denied = client.get("/api/v1/dalton/team-credentials/oauth/codex/usage")
    assert denied.status_code == 403
