"""Unit tests for Lane 686 Step 2a: route scoping, admin web session guard,
OAuth 3-tuple cross-scope 403, personal private-endpoint refusal, and multi-owner DB checks.

All test doubles use ``unittest.mock.create_autospec`` to preserve signatures.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import create_autospec

import pytest
import redis.asyncio as aioredis
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from psycopg import AsyncConnection, AsyncCursor

import src.dalton.app.oauth_native as oauth_native_app
import src.dalton.app.team_credentials_router as team_router_mod
import src.dalton.deployment_credentials.auth as deploy_auth
import src.dalton.llm.egress_policy as egress_policy
import src.dalton.llm.providers.antigravity.oauth as agy_oauth_mod
import src.dalton.personal_credentials as pc_mod
import src.dalton.settings as settings_mod
import src.server.app.api_keys as api_keys_app
import src.server.app.oauth as oauth_app
import src.server.database.api_keys as api_keys_db
import src.server.database.user as user_db
import src.server.services.claude_oauth as claude_oauth_mod
import src.server.services.codex_oauth as codex_oauth_mod
import src.server.services.llm.egress as egress_mod
import src.server.services.onboarding as onboarding_svc
from src.dalton.credentials import TEAM_CREDENTIAL_OWNER_ID
from src.server.app.api_keys import (
    EndpointModelsRequest,
    UpdateApiKeysRequest,
)
from src.server.app.oauth import ClaudeCallbackRequest
from src.server.services.oauth_protocol import DeviceFlow
from src.utils.cache.redis_cache import RedisCacheClient

ADMIN_ID = "11111111-1111-4111-8111-111111111111"
MEMBER_ID = "22222222-2222-4222-8222-222222222222"
EXTERNAL_ID = "33333333-3333-4333-8333-333333333333"
PRIVATE_URL = "http://10.0.0.42:8000/v1"


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(str(key))

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.store[str(key)] = str(value)
        return True

    async def delete(self, *keys: str) -> int:
        removed = 0
        for k in keys:
            if str(k) in self.store:
                del self.store[str(k)]
                removed += 1
        return removed


def _make_fake_cache(store: _FakeRedis | None = None) -> tuple[Any, _FakeRedis]:
    backing = store if store is not None else _FakeRedis()
    cache = create_autospec(RedisCacheClient(), instance=True)
    cache.enabled = True
    redis_client = create_autospec(aioredis.Redis, instance=True)
    redis_client.get.side_effect = backing.get
    redis_client.set.side_effect = backing.set
    redis_client.delete.side_effect = backing.delete
    cache.client = redis_client
    cache.acquire_lock.return_value = True
    cache.release_lock.return_value = None
    return cache, backing


def _set_multi_user_mode(
    monkeypatch: pytest.MonkeyPatch,
    *,
    auth_mode: str = "local",
    host_mode: str = "oss",
) -> None:
    monkeypatch.setenv("HOST_MODE", host_mode)
    monkeypatch.setenv("DALTON_AUTH_MODE", auth_mode)
    settings_mod.get_dalton_config.cache_clear()
    from tests.unit.dalton.conftest import wire_db_roster_doubles

    wire_db_roster_doubles(
        monkeypatch,
        roles_by_id={
            ADMIN_ID: "admin",
            MEMBER_ID: "internal",
            EXTERNAL_ID: "external",
        },
        holder_user_id=ADMIN_ID,
        patch_members_db=False,
    )


def _make_team_credentials_app() -> FastAPI:
    app = FastAPI()
    app.include_router(oauth_native_app.team_router)
    app.include_router(team_router_mod.api_keys_router)
    app.include_router(team_router_mod.oauth_router)
    return app


# ---------------------------------------------------------------------------
# 1. Admin web session guard blocks service token + X-User-Id, CLI, PAT, non-admin
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method, path, body",
    [
        ("PUT", "/api/v1/dalton/team-credentials/api-keys", {"api_keys": {"openai": "sk-test-12345678"}}),
        ("DELETE", "/api/v1/dalton/team-credentials/api-keys/openai", None),
        ("POST", "/api/v1/dalton/team-credentials/keys/test", {"provider": "openai", "api_key": "sk-test-12345678"}),
        ("POST", "/api/v1/dalton/team-credentials/oauth/codex/device/initiate", None),
        ("POST", "/api/v1/dalton/team-credentials/oauth/claude/initiate", None),
        ("POST", "/api/v1/dalton/team-credentials/oauth/muse/device/initiate", None),
        ("POST", "/api/v1/dalton/team-credentials/oauth/antigravity/initiate", None),
        ("POST", "/api/v1/dalton/team-credentials/oauth/xai/device/initiate", None),
        ("DELETE", "/api/v1/dalton/team-credentials/oauth/codex", None),
        ("DELETE", "/api/v1/dalton/team-credentials/oauth/muse", None),
    ],
)
def test_team_write_routes_reject_service_token_and_non_web_session_with_403(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    _set_multi_user_mode(monkeypatch, auth_mode="local")
    monkeypatch.setenv("DALTON_CAPABILITY_NATIVE_OAUTH_SYNC", "true")
    client = TestClient(_make_team_credentials_app())

    # 1a. X-Service-Token + X-User-Id -> 403 session_auth_required
    resp_svc = client.request(
        method,
        path,
        json=body,
        headers={"X-Service-Token": "internal-svc-secret", "X-User-Id": ADMIN_ID},
    )
    assert resp_svc.status_code == 403
    assert resp_svc.json()["detail"]["code"] == "session_auth_required"

    # 1b. CLI token (lac1_...) -> 403 session_auth_required
    resp_cli = client.request(
        method,
        path,
        json=body,
        headers={"Authorization": "Bearer lac1_cli_token_value"},
    )
    assert resp_cli.status_code == 403
    assert resp_cli.json()["detail"]["code"] == "session_auth_required"


def test_team_write_routes_reject_non_admin_web_session_and_oss_mode_with_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = TestClient(_make_team_credentials_app())

    # OSS passwordless mode -> 403 login_mode_required
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    settings_mod.get_dalton_config.cache_clear()
    resp_oss = client.put(
        "/api/v1/dalton/team-credentials/api-keys",
        json={"byok_enabled": True},
    )
    assert resp_oss.status_code == 403
    assert resp_oss.json()["detail"]["code"] == "login_mode_required"

    # Local mode with verified non-admin web session -> 403 admin_required
    _set_multi_user_mode(monkeypatch, auth_mode="local")
    monkeypatch.setattr(
        deploy_auth,
        "dispatch_oss_user_id",
        create_autospec(deploy_auth.dispatch_oss_user_id, return_value=MEMBER_ID),
    )
    resp_member = client.put(
        "/api/v1/dalton/team-credentials/api-keys",
        json={"byok_enabled": True},
        headers={"Authorization": "Bearer valid-web-session-jwt"},
    )
    assert resp_member.status_code == 403
    assert resp_member.json()["detail"]["code"] == "admin_required"


# ---------------------------------------------------------------------------
# 2. Personal vs team API-key route isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_personal_and_team_api_key_routes_target_distinct_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_multi_user_mode(monkeypatch, auth_mode="local")

    @asynccontextmanager
    async def _fake_key_writes(user_id: str, *, owner_user_id: str | None = None):
        yield None

    monkeypatch.setattr(
        api_keys_app,
        "_get_custom_providers",
        create_autospec(api_keys_app._get_custom_providers, return_value=[]),
    )
    monkeypatch.setattr(api_keys_app, "key_writes", _fake_key_writes)
    fake_get = create_autospec(
        api_keys_app.get_user_api_keys,
        return_value={"byok_enabled": True, "keys": {}, "base_urls": {}},
    )
    fake_upsert = create_autospec(api_keys_app.upsert_api_key, return_value=None)
    fake_delete = create_autospec(api_keys_app.delete_api_key, return_value=None)
    fake_inv_byok = create_autospec(api_keys_app.invalidate_byok_cache, return_value=None)
    fake_inv_models = create_autospec(api_keys_app.invalidate_available_models, return_value=None)
    fake_onboard = create_autospec(onboarding_svc.maybe_complete_personalization, return_value=None)
    monkeypatch.setattr(api_keys_app, "get_user_api_keys", fake_get)
    monkeypatch.setattr(api_keys_app, "upsert_api_key", fake_upsert)
    monkeypatch.setattr(api_keys_app, "delete_api_key", fake_delete)
    monkeypatch.setattr(api_keys_app, "invalidate_byok_cache", fake_inv_byok)
    monkeypatch.setattr(api_keys_app, "invalidate_available_models", fake_inv_models)
    monkeypatch.setattr(onboarding_svc, "maybe_complete_personalization", fake_onboard)

    # Personal PUT by external member writes strictly to EXTERNAL_ID (never TEAM_CREDENTIAL_OWNER_ID)
    await api_keys_app.update_api_keys(
        body=UpdateApiKeysRequest(api_keys={"openai": "sk-ext-personal-1234"}),
        user_id=EXTERNAL_ID,
    )
    fake_upsert.assert_awaited_once_with(
        EXTERNAL_ID, "openai", "sk-ext-personal-1234", base_url=None, conn=None, owner_user_id=EXTERNAL_ID
    )
    fake_inv_byok.assert_awaited_once_with(EXTERNAL_ID, owner_user_id=EXTERNAL_ID)

    # Personal GET reads EXTERNAL_ID first, then merges team availability from TEAM_CREDENTIAL_OWNER_ID
    fake_get.reset_mock()
    await api_keys_app.get_api_keys(user_id=EXTERNAL_ID)
    assert [c.kwargs["owner_user_id"] for c in fake_get.await_args_list] == [
        EXTERNAL_ID,
        TEAM_CREDENTIAL_OWNER_ID,
    ]

    # Team GET reads strictly TEAM_CREDENTIAL_OWNER_ID (admin-only route)
    fake_get.reset_mock()
    await team_router_mod.get_team_api_keys_endpoint(admin_user_id=ADMIN_ID)
    fake_get.assert_awaited_once_with(ADMIN_ID, owner_user_id=TEAM_CREDENTIAL_OWNER_ID)

    # Team PUT writes strictly TEAM_CREDENTIAL_OWNER_ID
    fake_upsert.reset_mock()
    await team_router_mod.update_team_api_keys_endpoint(
        body=UpdateApiKeysRequest(api_keys={"openai": "sk-team-shared-9999"}),
        admin_user_id=ADMIN_ID,
    )
    fake_upsert.assert_awaited_once_with(
        ADMIN_ID,
        "openai",
        "sk-team-shared-9999",
        base_url=None,
        conn=None,
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
    )


# ---------------------------------------------------------------------------
# 3. OAuth cross-scope / cross-actor callback & poll -> 403
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_claude_oauth_cross_scope_callback_returns_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_multi_user_mode(monkeypatch, auth_mode="local")
    monkeypatch.setenv("DALTON_CAPABILITY_NATIVE_OAUTH_SYNC", "true")
    cache, backing = _make_fake_cache()
    monkeypatch.setattr(
        "src.server.services.oauth_signin.require_cache",
        create_autospec(oauth_app.require_cache, return_value=cache),
    )
    monkeypatch.setattr(
        oauth_app,
        "user_feature_enabled",
        create_autospec(oauth_app.user_feature_enabled, return_value=True),
    )
    monkeypatch.setattr(
        claude_oauth_mod,
        "generate_authorize_url",
        create_autospec(
            claude_oauth_mod.generate_authorize_url,
            side_effect=[
                ("https://claude.ai/oauth/authorize?state=team-state-1", "v-team", "team-state-1"),
                ("https://claude.ai/oauth/authorize?state=personal-state-2", "v-pers", "personal-state-2"),
            ],
        ),
    )
    exchange_spy = create_autospec(claude_oauth_mod.exchange_code)
    monkeypatch.setattr(claude_oauth_mod, "exchange_code", exchange_spy)

    # Admin initiates a TEAM Claude flow
    await team_router_mod.team_oauth_claude_initiate_endpoint(admin_user_id=ADMIN_ID)
    assert pc_mod.oauth_state_binding_key("claude", "team-state-1") in backing.store

    # Submitting the team state to PERSONAL callback -> 403
    with pytest.raises(HTTPException) as exc_personal:
        await oauth_app.claude_callback(
            user_id=ADMIN_ID,
            body=ClaudeCallbackRequest(callback_input="code123#team-state-1"),
        )
    assert exc_personal.value.status_code == 403
    assert exc_personal.value.detail["code"] == pc_mod.OAUTH_SCOPE_MISMATCH_CODE

    # Member initiates a PERSONAL Claude flow -> submitting to TEAM callback -> 403
    await oauth_app.claude_initiate(user_id=ADMIN_ID)
    with pytest.raises(HTTPException) as exc_team:
        await team_router_mod.team_oauth_claude_callback_endpoint(
            admin_user_id=ADMIN_ID,
            body=ClaudeCallbackRequest(callback_input="code456#personal-state-2"),
        )
    assert exc_team.value.status_code == 403
    assert exc_team.value.detail["code"] == pc_mod.OAUTH_SCOPE_MISMATCH_CODE
    exchange_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_antigravity_cross_scope_callback_returns_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_multi_user_mode(monkeypatch, auth_mode="local")
    cache, backing = _make_fake_cache()
    from src.utils.cache import redis_cache as redis_cache_mod

    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=cache),
    )
    exchange_spy = create_autospec(agy_oauth_mod.exchange_code)
    monkeypatch.setattr(agy_oauth_mod, "exchange_code", exchange_spy)

    # Record a TEAM Antigravity state binding
    await pc_mod.record_oauth_state_binding(
        cache,
        provider_key="antigravity",
        state="agy-team-state",
        actor_user_id=ADMIN_ID,
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
        scope="team",
    )

    # Submitting that state to PERSONAL Antigravity callback -> 403
    with pytest.raises(HTTPException) as exc_403:
        await oauth_native_app.antigravity_callback(
            user_id=ADMIN_ID,
            body=oauth_native_app.AntigravityCallbackRequest(
                callback_input="http://localhost:51121/callback?code=c&state=agy-team-state"
            ),
        )
    assert exc_403.value.status_code == 403
    assert exc_403.value.detail["code"] == pc_mod.OAUTH_SCOPE_MISMATCH_CODE
    exchange_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_device_flow_poll_rejects_mismatched_scope_or_actor_with_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_multi_user_mode(monkeypatch, auth_mode="local")
    cache, backing = _make_fake_cache()
    from src.utils.cache import redis_cache as redis_cache_mod

    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=cache),
    )
    monkeypatch.setattr(
        oauth_app,
        "require_cache",
        create_autospec(oauth_app.require_cache, return_value=cache),
    )

    # Seed a tampered personal codex key carrying scope="team"
    codex_flow = DeviceFlow(
        provider=codex_oauth_mod.DEVICE_FLOW.provider,
        upstream=codex_oauth_mod.DEVICE_FLOW.upstream,
        redis_key=codex_oauth_mod.DEVICE_FLOW.redis_key,
        request=create_autospec(codex_oauth_mod.request_device_code),
        poll=create_autospec(codex_oauth_mod.DEVICE_FLOW.poll),
    )
    backing.store[f"{codex_flow.redis_key}:{MEMBER_ID}"] = json.dumps(
        pc_mod.bind_oauth_flow_state(
            {"device_code": "dc-1", "interval": 5, "next_poll_at": 0},
            actor_user_id=ADMIN_ID,
            owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
            scope="team",
        )
    )
    with pytest.raises(HTTPException) as exc_codex:
        with pc_mod.credential_route_context(
            owner_user_id=MEMBER_ID, scope="personal"
        ):
            await oauth_app._poll_once(cache, codex_flow, MEMBER_ID)
    assert exc_codex.value.status_code == 403
    codex_flow.poll.assert_not_awaited()

    # Seed a team Muse key initiated by ADMIN_ID and poll as a different actor -> 403
    backing.store[f"oauth:muse:device:team:{TEAM_CREDENTIAL_OWNER_ID}"] = json.dumps(
        pc_mod.bind_oauth_flow_state(
            {"device_code": "dc-muse"},
            actor_user_id=ADMIN_ID,
            owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
            scope="team",
        )
    )
    muse_poll_spy = create_autospec(oauth_native_app.muse_poll_device_authorization)
    monkeypatch.setattr(oauth_native_app, "muse_poll_device_authorization", muse_poll_spy)
    with pytest.raises(HTTPException) as exc_muse:
        await oauth_native_app.team_muse_device_poll(admin_user_id=MEMBER_ID)
    assert exc_muse.value.status_code == 403
    muse_poll_spy.assert_not_awaited()


# ---------------------------------------------------------------------------
# 4. Private endpoint refusal for personal credentials (save / test / discovery)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_personal_egress_refuses_private_endpoints_even_when_team_or_operator_allowlisted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In Core local multi-user mode, a private endpoint present in BOTH
    ``saved_team_endpoints`` and ``DALTON_OPERATOR_LLM_ENDPOINTS`` is allowed
    for team scope but refused (HTTP 400) for personal save, key test, and
    custom endpoint discovery."""
    _set_multi_user_mode(monkeypatch, auth_mode="local", host_mode="oss")
    monkeypatch.setenv("DALTON_OPERATOR_LLM_ENDPOINTS", PRIVATE_URL)

    saved_team = {egress_policy.canonical_url_key(PRIVATE_URL): "private"}
    monkeypatch.setattr(
        egress_policy,
        "get_saved_team_endpoints",
        create_autospec(egress_policy.get_saved_team_endpoints, return_value=saved_team),
    )

    # 4a. Direct policy unit checks
    assert (
        egress_policy.ip_policy_for_request_url(
            PRIVATE_URL, saved_team_endpoints=saved_team, credential_scope="team"
        )
        == "private"
    )
    assert (
        egress_policy.ip_policy_for_request_url(
            PRIVATE_URL, saved_team_endpoints=saved_team, credential_scope="personal"
        )
        == "public"
    )
    reason_personal, _ = await egress_policy.check_core_endpoint_refusal(
        PRIVATE_URL,
        require_resolution=True,
        saved_team_endpoints=saved_team,
        credential_scope="personal",
    )
    assert reason_personal == egress_mod.PRIVATE_ADDRESS

    reason_team, cls_team = await egress_policy.check_core_endpoint_refusal(
        PRIVATE_URL,
        require_resolution=True,
        saved_team_endpoints=saved_team,
        credential_scope="team",
    )
    assert reason_team is None
    assert cls_team == "private"

    # 4b. Personal PUT /api/v1/users/me/api-keys rejects private URL with HTTP 400
    monkeypatch.setattr(
        api_keys_app,
        "_get_custom_providers",
        create_autospec(api_keys_app._get_custom_providers, return_value=[]),
    )
    upsert_spy = create_autospec(api_keys_app.upsert_api_key)
    record_cls_spy = create_autospec(egress_policy.record_saved_team_base_url_classes)
    monkeypatch.setattr(api_keys_app, "upsert_api_key", upsert_spy)
    monkeypatch.setattr(egress_policy, "record_saved_team_base_url_classes", record_cls_spy)

    with pytest.raises(HTTPException) as exc_save:
        await api_keys_app.update_api_keys(
            body=UpdateApiKeysRequest(
                api_keys={"openai": "sk-personal-12345678"},
                base_urls={"openai": PRIVATE_URL},
            ),
            user_id=MEMBER_ID,
        )
    assert exc_save.value.status_code == 400
    upsert_spy.assert_not_awaited()
    record_cls_spy.assert_not_awaited()

    # 4c. Personal POST /api/v1/keys/test rejects private URL with HTTP 400
    monkeypatch.setattr(
        api_keys_app,
        "throttle",
        create_autospec(api_keys_app.throttle, return_value=True),
    )
    check_key_spy = create_autospec(api_keys_app.key_probe.check_key)
    monkeypatch.setattr(api_keys_app.key_probe, "check_key", check_key_spy)

    with pytest.raises(HTTPException) as exc_test:
        await api_keys_app.test_api_key(
            body=api_keys_app.TestApiKeyRequest(
                provider="openai",
                api_key="sk-personal-12345678",
                base_url=PRIVATE_URL,
            ),
            user_id=MEMBER_ID,
        )
    assert exc_test.value.status_code == 400
    check_key_spy.assert_not_awaited()

    # 4d. Personal POST /api/v1/providers/custom/models rejects private URL with HTTP 400
    import src.server.services.llm.provider_models as pm_mod

    endpoint_models_spy = create_autospec(pm_mod.endpoint_models)
    monkeypatch.setattr(pm_mod, "endpoint_models", endpoint_models_spy)

    with pytest.raises(HTTPException) as exc_disc:
        await api_keys_app.list_endpoint_models(
            body=EndpointModelsRequest(
                api_format="openai-completions",
                base_url=PRIVATE_URL,
                api_key="sk-personal-12345678",
            ),
            user_id=MEMBER_ID,
        )
    assert exc_disc.value.status_code == 400
    endpoint_models_spy.assert_not_awaited()


# ---------------------------------------------------------------------------
# 5. Multi-owner DB active checks & user profile queries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_is_byok_active_and_user_profile_check_personal_and_team_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_multi_user_mode(monkeypatch, auth_mode="local")
    cache, backing = _make_fake_cache()
    from src.utils.cache import redis_cache as redis_cache_mod

    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=cache),
    )

    # Personal has no BYOK key, team has one -> is_byok_active(MEMBER_ID) checks personal then team -> True
    backing.store[f"byok_active:{MEMBER_ID}"] = b"0"  # type: ignore[assignment]
    backing.store[f"byok_active:{TEAM_CREDENTIAL_OWNER_ID}"] = b"1"  # type: ignore[assignment]
    assert await api_keys_db.is_byok_active(MEMBER_ID) is True
    assert await api_keys_db.is_byok_active(MEMBER_ID, owner_user_id=MEMBER_ID) is False
    assert await api_keys_db.is_byok_active(MEMBER_ID, owner_user_id=TEAM_CREDENTIAL_OWNER_ID) is True

    # user_db.get_user_with_preferences queries ANY([MEMBER_ID, TEAM_CREDENTIAL_OWNER_ID])
    executed: list[tuple[str, Any]] = []
    cur = create_autospec(AsyncCursor, instance=True)

    async def _exec(q: Any, p: Any = None, **kw: Any) -> Any:
        executed.append((str(q), p))
        return cur

    cur.execute.side_effect = _exec
    cur.fetchone.return_value = None

    @asynccontextmanager
    async def _cursor_cm(*a: Any, **kw: Any):
        yield cur

    conn = create_autospec(AsyncConnection, instance=True)
    conn.cursor.side_effect = _cursor_cm

    @asynccontextmanager
    async def _get_conn(existing: Any = None):
        yield conn

    monkeypatch.setattr(
        user_db,
        "get_db_connection",
        create_autospec(user_db.get_db_connection, side_effect=_get_conn),
    )
    await user_db.get_user_with_preferences(MEMBER_ID)
    assert len(executed) == 1
    assert "ANY(%s::text[])" in executed[0][0]
    assert executed[0][1] == (
        [MEMBER_ID, TEAM_CREDENTIAL_OWNER_ID],
        [MEMBER_ID, TEAM_CREDENTIAL_OWNER_ID],
        MEMBER_ID,
    )


# ---------------------------------------------------------------------------
# 6. Round 2 fixes: team GET admin guard (#6), transactional demotion (#4),
#    Claude Code personal owner (#5), supabase personal egress (#7),
#    and unified Claude fragment callback parser (#8)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_team_credential_get_endpoints_require_admin_web_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #6: team status / detail GET routes require interactive admin web session (403 for members & service tokens)."""
    _set_multi_user_mode(monkeypatch, auth_mode="local")
    service_token = "svc-secret-token-for-team-get-test-1234567890"
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", service_token)
    from src.dalton.capability_parts import guards as capability_guards

    monkeypatch.setattr(
        capability_guards,
        "has_capability",
        create_autospec(capability_guards.has_capability, return_value=True),
    )

    from src.dalton.app import oauth_native as oauth_native_app
    from src.server.app import api_keys as api_keys_app
    from src.server.app import oauth as oauth_app

    monkeypatch.setattr(
        api_keys_app,
        "get_user_api_keys",
        create_autospec(
            api_keys_app.get_user_api_keys,
            return_value={"byok_enabled": False, "keys": {}, "base_urls": {}},
        ),
    )
    monkeypatch.setattr(
        oauth_app,
        "get_oauth_connection",
        create_autospec(oauth_app.get_oauth_connection, return_value=None),
    )
    monkeypatch.setattr(
        oauth_app,
        "user_feature_enabled",
        create_autospec(oauth_app.user_feature_enabled, return_value=True),
    )
    monkeypatch.setattr(
        oauth_native_app,
        "get_oauth_connection",
        create_autospec(oauth_native_app.get_oauth_connection, return_value=None),
    )

    team_get_paths = [
        "/api/v1/dalton/team-credentials/api-keys",
        "/api/v1/dalton/team-credentials/oauth/codex/status",
        "/api/v1/dalton/team-credentials/oauth/claude/status",
        "/api/v1/dalton/team-credentials/oauth/muse/status",
        "/api/v1/dalton/team-credentials/oauth/antigravity/status",
        "/api/v1/dalton/team-credentials/oauth/xai/status",
    ]

    app = _make_team_credentials_app()
    orig_dispatch = deploy_auth.dispatch_oss_user_id
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Regular member web session -> 403 admin_required on every team GET route
        monkeypatch.setattr(
            deploy_auth,
            "dispatch_oss_user_id",
            create_autospec(orig_dispatch, return_value=MEMBER_ID),
        )
        for path in team_get_paths:
            resp = await client.get(
                path,
                headers={"Authorization": "Bearer valid-member-session-jwt"},
            )
            assert resp.status_code == 403, f"member GET {path} expected 403, got {resp.status_code}"
            assert resp.json()["detail"]["code"] == "admin_required"

        # 2. X-Service-Token + X-User-Id (even targeting admin) -> 403 session_auth_required
        for path in team_get_paths:
            resp = await client.get(
                path,
                headers={"X-Service-Token": service_token, "X-User-Id": ADMIN_ID},
            )
            assert resp.status_code == 403, f"service GET {path} expected 403, got {resp.status_code}"
            assert resp.json()["detail"]["code"] == "session_auth_required"

        # 3. Interactive admin web session -> 200 on every team GET route
        monkeypatch.setattr(
            deploy_auth,
            "dispatch_oss_user_id",
            create_autospec(orig_dispatch, return_value=ADMIN_ID),
        )
        for path in team_get_paths:
            resp = await client.get(
                path,
                headers={"Authorization": "Bearer valid-admin-session-jwt"},
            )
            assert resp.status_code == 200, f"admin GET {path} expected 200, got {resp.status_code}: {resp.text}"


@pytest.mark.asyncio
async def test_demoted_admin_during_write_lock_wait_rejected_in_tx_for_api_keys_and_native_oauth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #4: admin who passed pre-check but was demoted while waiting for the write lock
    is rejected with HTTP 403 inside the write transaction across API keys, Muse, xAI, and Antigravity."""
    _set_multi_user_mode(monkeypatch, auth_mode="local")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "unit-test-byok-key-1234567890")

    from src.dalton import credentials as creds_mod
    from src.dalton.app import oauth_native as oauth_native_app
    from src.dalton.llm.providers.antigravity import oauth as ag_oauth
    from src.dalton.personal_credentials import bind_oauth_flow_state
    from src.server.database import oauth_tokens as oauth_tokens_db

    # Pre-check passes (simulating admin was still admin before waiting on DB lock)
    monkeypatch.setattr(
        creds_mod,
        "require_credential_write_admin",
        create_autospec(creds_mod.require_credential_write_admin, return_value=None),
    )

    # Inside the write transaction, dalton_user_roles now shows actor was demoted to internal
    writes_executed: list[str] = []

    def _make_demoted_conn() -> Any:
        conn = create_autospec(AsyncConnection, instance=True)

        @asynccontextmanager
        async def _tx(*a: Any, **kw: Any):
            yield None

        @asynccontextmanager
        async def _cursor(*a: Any, **kw: Any):
            cur = create_autospec(AsyncCursor, instance=True)

            async def _exec(sql: Any, params: Any = None, **k: Any) -> Any:
                q = " ".join(str(sql).split())
                if "FROM dalton_user_roles" in q and "FOR SHARE" in q:
                    cur.fetchone.return_value = {"tier": "internal"}
                else:
                    writes_executed.append(q)
                    cur.fetchone.return_value = None
                return cur

            cur.execute.side_effect = _exec
            yield cur

        conn.transaction.side_effect = _tx
        conn.cursor.side_effect = _cursor
        return conn

    @asynccontextmanager
    async def _demoted_get_db(existing: Any = None):
        yield existing if existing is not None else _make_demoted_conn()

    @asynccontextmanager
    async def _demoted_conn_change(uid: str, prov: str, *, owner_user_id: str | None = None):
        yield _make_demoted_conn()

    monkeypatch.setattr(
        api_keys_db,
        "get_db_connection",
        create_autospec(api_keys_db.get_db_connection, side_effect=_demoted_get_db),
    )
    monkeypatch.setattr(
        oauth_tokens_db,
        "get_db_connection",
        create_autospec(oauth_tokens_db.get_db_connection, side_effect=_demoted_get_db),
    )
    orig_conn_change = oauth_tokens_db.connection_change
    monkeypatch.setattr(
        oauth_tokens_db,
        "connection_change",
        create_autospec(orig_conn_change, side_effect=_demoted_conn_change),
    )
    monkeypatch.setattr(
        oauth_native_app,
        "connection_change",
        create_autospec(orig_conn_change, side_effect=_demoted_conn_change),
    )

    # A. Team API key upsert & delete (explicit TEAM_CREDENTIAL_OWNER_ID) -> 403 inside tx
    with pytest.raises(HTTPException) as exc_key_up:
        await api_keys_db.upsert_api_key(
            ADMIN_ID, "openai", "sk-demoted", owner_user_id=TEAM_CREDENTIAL_OWNER_ID
        )
    assert exc_key_up.value.status_code == 403
    with pytest.raises(HTTPException) as exc_key_del:
        await api_keys_db.delete_api_key(
            ADMIN_ID, "openai", owner_user_id=TEAM_CREDENTIAL_OWNER_ID
        )
    assert exc_key_del.value.status_code == 403

    # B. Team Muse poll -> 403 inside connection_change tx, before saving
    cache, backing = _make_fake_cache()
    from src.utils.cache import redis_cache as redis_cache_mod

    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=cache),
    )
    muse_key = f"oauth:muse:device:team:{TEAM_CREDENTIAL_OWNER_ID}"
    backing.store[muse_key] = json.dumps(
        bind_oauth_flow_state(
            {"device_code": "dc-muse"},
            actor_user_id=ADMIN_ID,
            owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
            scope="team",
        )
    )
    monkeypatch.setattr(
        oauth_native_app,
        "muse_poll_device_authorization",
        create_autospec(
            oauth_native_app.muse_poll_device_authorization,
            return_value={"api_key": "minted", "email": "a@b.test"},
        ),
    )
    muse_save_spy = create_autospec(oauth_native_app.muse_save_minted_credentials)
    monkeypatch.setattr(oauth_native_app, "muse_save_minted_credentials", muse_save_spy)
    with pytest.raises(HTTPException) as exc_muse:
        await oauth_native_app._muse_device_poll_impl(
            ADMIN_ID, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope="team"
        )
    assert exc_muse.value.status_code == 403
    muse_save_spy.assert_not_awaited()

    # C. Team xAI poll -> 403 inside connection_change tx, before saving
    xai_key = f"oauth:xai:device:team:{TEAM_CREDENTIAL_OWNER_ID}"
    backing.store[xai_key] = json.dumps(
        bind_oauth_flow_state(
            {"device_code": "dc-xai", "interval": 1},
            actor_user_id=ADMIN_ID,
            owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
            scope="team",
        )
    )
    monkeypatch.setattr(
        oauth_native_app,
        "xai_poll_device_authorization",
        create_autospec(
            oauth_native_app.xai_poll_device_authorization,
            return_value={"access_token": "xai-tok"},
        ),
    )
    xai_save_spy = create_autospec(oauth_native_app.save_xai_tokens)
    monkeypatch.setattr(oauth_native_app, "save_xai_tokens", xai_save_spy)
    with pytest.raises(HTTPException) as exc_xai:
        await oauth_native_app._xai_device_poll_impl(
            ADMIN_ID, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope="team"
        )
    assert exc_xai.value.status_code == 403
    xai_save_spy.assert_not_awaited()

    # D. Team Antigravity _finalize_token_save -> 403 inside connection_change tx, before claim/upsert
    flow_key, _done_key = ag_oauth._flow_keys(
        ADMIN_ID, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope="team"
    )
    expected_raw = json.dumps({"state": "st-ag"})
    backing.store[flow_key] = expected_raw
    ag_upsert_spy = create_autospec(ag_oauth.upsert_oauth_tokens)
    monkeypatch.setattr(ag_oauth, "upsert_oauth_tokens", ag_upsert_spy)
    with pytest.raises(HTTPException) as exc_ag:
        await ag_oauth._finalize_token_save(
            ADMIN_ID,
            {"access_token": "a", "refresh_token": "r", "id_token": "", "expires_in": 3600},
            expected_flow_raw=expected_raw,
            owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
            scope="team",
        )
    assert exc_ag.value.status_code == 403
    ag_upsert_spy.assert_not_awaited()
    assert writes_executed == []


@pytest.mark.asyncio
async def test_claude_code_setup_token_always_uses_personal_actor_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #5: claude-code rows always read & write under the human actor's user_id, never TEAM_CREDENTIAL_OWNER_ID."""
    _set_multi_user_mode(monkeypatch, auth_mode="supabase")

    from src.server.services.claude_code import launchers as cc_launchers
    from src.server.services.claude_code import saved as cc_saved

    seen_owners: list[tuple[str, str | None]] = []

    async def _fake_get_oauth_tokens(uid: str, prov: str, *, conn=None, owner_user_id=None):
        seen_owners.append(("get", owner_user_id))
        return {"access_token": "tok-personal", "updated_at": datetime.now(timezone.utc)}

    @asynccontextmanager
    async def _fake_conn_change(uid: str, prov: str, *, owner_user_id=None):
        seen_owners.append(("lock", owner_user_id))
        yield None

    async def _fake_upsert(uid: str, prov: str, **kw: Any):
        seen_owners.append(("upsert", kw.get("owner_user_id")))

    async def _fake_delete(uid: str, prov: str, conn=None, *, owner_user_id=None):
        seen_owners.append(("delete", owner_user_id))

    monkeypatch.setattr(
        cc_saved,
        "get_oauth_tokens",
        create_autospec(cc_saved.get_oauth_tokens, side_effect=_fake_get_oauth_tokens),
    )
    monkeypatch.setattr(
        cc_saved,
        "connection_change",
        create_autospec(cc_saved.connection_change, side_effect=_fake_conn_change),
    )
    monkeypatch.setattr(
        cc_saved,
        "upsert_oauth_tokens",
        create_autospec(cc_saved.upsert_oauth_tokens, side_effect=_fake_upsert),
    )
    monkeypatch.setattr(
        cc_saved,
        "delete_oauth_tokens",
        create_autospec(cc_saved.delete_oauth_tokens, side_effect=_fake_delete),
    )

    # 1. stored_row reads personal row
    row = await cc_saved.stored_row(MEMBER_ID)
    assert row is not None and row["access_token"] == "tok-personal"

    # 2. launchers.HostedCredential.read reads personal row via stored_row
    from src.server.services.claude_code.hosted import Hosted, OnCloud

    monkeypatch.setattr(
        cc_launchers,
        "cli_placement",
        create_autospec(
            cc_launchers.cli_placement,
            return_value=OnCloud(hosted=Hosted(runs_on="saved_token")),
        ),
    )
    hosted_cred = cc_launchers.HostedCredential(MEMBER_ID, admitted="saved_token", workspace_id="ws-1")
    cred = await hosted_cred.read()
    assert cred is not None and cred.secret == "tok-personal"

    # 3. Saved.keep and Saved.remove lock & mutate personal row
    monkeypatch.setattr(cc_saved, "keep_check", create_autospec(cc_saved.keep_check, return_value=None))
    monkeypatch.setattr(cc_saved, "saved_token_runs", create_autospec(cc_saved.saved_token_runs, return_value=True))
    monkeypatch.setattr(cc_saved.claude_code_plan, "forget_plan", create_autospec(cc_saved.claude_code_plan.forget_plan, return_value=None))
    monkeypatch.setattr(cc_saved, "plan_views", create_autospec(cc_saved.plan_views, return_value={}))
    monkeypatch.setattr(cc_saved, "stop_stored_turns", create_autospec(cc_saved.stop_stored_turns, return_value=None))
    cache, _ = _make_fake_cache()
    from src.utils.cache import redis_cache as redis_cache_mod

    monkeypatch.setattr(cc_saved, "get_cache_client", create_autospec(cc_saved.get_cache_client, return_value=cache))
    monkeypatch.setattr(redis_cache_mod, "get_cache_client", create_autospec(redis_cache_mod.get_cache_client, return_value=cache))

    store = cc_saved.SavedHome(MEMBER_ID)

    async def _still_held() -> bool:
        return True

    await store.keep(
        "tok-new",
        held=_still_held,
        email="m@example.test",
        expires_at=datetime.now(timezone.utc) + timedelta(days=30),
        token_uuid="uuid-1",
    )
    await store.remove(held=_still_held)

    assert ("get", MEMBER_ID) in seen_owners
    assert ("lock", MEMBER_ID) in seen_owners
    assert ("upsert", MEMBER_ID) in seen_owners
    assert ("delete", MEMBER_ID) in seen_owners
    assert all(owner == MEMBER_ID for _op, owner in seen_owners)


@pytest.mark.asyncio
async def test_personal_private_endpoint_refused_under_supabase_everflow_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #7: personal save / key test / custom discovery reject private endpoints under
    Everflow (HOST_MODE=oss + DALTON_AUTH_MODE=supabase), while team scope stays unchanged."""
    _set_multi_user_mode(monkeypatch, auth_mode="supabase")

    from src.dalton.llm import egress_policy
    from src.dalton.personal_credentials import egress_scope_context
    from src.server.app import api_keys as api_keys_app
    from src.server.app.api_keys import (
        EndpointModelsRequest,
        TestApiKeyRequest,
        UpdateApiKeysRequest,
    )
    from src.server.services.llm import egress, key_probe

    # Verify enforcement predicate directly: personal -> True, team -> False in supabase/Everflow
    with egress_scope_context("personal"):
        assert egress_policy.is_core_llm_egress_enforced() is True
        assert egress.enforced() is True
    with egress_scope_context("team"):
        assert egress_policy.is_core_llm_egress_enforced() is False
        assert egress.enforced() is False

    private_url = "http://127.0.0.1:8080/v1"
    monkeypatch.setattr(
        api_keys_app,
        "_get_custom_providers",
        create_autospec(api_keys_app._get_custom_providers, return_value=[]),
    )
    monkeypatch.setattr(
        api_keys_app,
        "throttle",
        create_autospec(api_keys_app.throttle, return_value=True),
    )
    upsert_spy = create_autospec(api_keys_app.upsert_api_key)
    monkeypatch.setattr(api_keys_app, "upsert_api_key", upsert_spy)

    # 1. Personal PUT /api/v1/users/me/api-keys rejects private URL in supabase mode
    with pytest.raises(HTTPException) as exc_save:
        await api_keys_app.update_api_keys(
            body=UpdateApiKeysRequest(
                api_keys={"openai": "sk-personal-12345678"},
                base_urls={"openai": private_url},
            ),
            user_id=MEMBER_ID,
        )
    assert exc_save.value.status_code == 400
    upsert_spy.assert_not_awaited()

    # 2. Personal POST /api/v1/keys/test rejects private URL in supabase mode
    check_key_spy = create_autospec(key_probe.check_key)
    monkeypatch.setattr(key_probe, "check_key", check_key_spy)
    with pytest.raises(HTTPException) as exc_test:
        await api_keys_app.test_api_key(
            body=TestApiKeyRequest(
                provider="openai",
                api_key="sk-personal-12345678",
                base_url=private_url,
            ),
            user_id=MEMBER_ID,
        )
    assert exc_test.value.status_code == 400
    check_key_spy.assert_not_awaited()

    # 3. Personal POST /api/v1/providers/custom/models rejects private URL in supabase mode
    import src.server.services.llm.provider_models as pm_mod

    endpoint_models_spy = create_autospec(pm_mod.endpoint_models)
    monkeypatch.setattr(pm_mod, "endpoint_models", endpoint_models_spy)
    with pytest.raises(HTTPException) as exc_disc:
        await api_keys_app.list_endpoint_models(
            body=EndpointModelsRequest(
                api_format="openai-completions",
                base_url=private_url,
                api_key="sk-personal-12345678",
            ),
            user_id=MEMBER_ID,
        )
    assert exc_disc.value.status_code == 400
    endpoint_models_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_claude_callback_url_fragment_uses_unified_parser_and_blocks_cross_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #8: URL fragment callback (#code=...&state=...) is parsed by claude_oauth.parse_callback_input
    so cross-scope replay returns HTTP 403."""
    _set_multi_user_mode(monkeypatch, auth_mode="local")
    from src.dalton.personal_credentials import (
        OAUTH_SCOPE_MISMATCH_CODE,
        extract_callback_state,
        record_oauth_state_binding,
        verify_route_claude_callback,
    )

    fragment_url = "https://platform.claude.com/oauth/code/callback#code=authcode-1&state=team-frag-state"
    assert extract_callback_state(fragment_url) == "team-frag-state"
    assert extract_callback_state("authcode-1#team-frag-state") == "team-frag-state"

    cache, _backing = _make_fake_cache()
    await record_oauth_state_binding(
        cache,
        provider_key="claude",
        state="team-frag-state",
        actor_user_id=ADMIN_ID,
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
        scope="team",
    )

    # Replaying team fragment URL on personal callback route -> HTTP 403 oauth_scope_mismatch
    with pytest.raises(HTTPException) as exc_403:
        await verify_route_claude_callback(cache, ADMIN_ID, fragment_url)
    assert exc_403.value.status_code == 403
    assert exc_403.value.detail["code"] == OAUTH_SCOPE_MISMATCH_CODE


# ---------------------------------------------------------------------------
# 7. Round 3 fixes: merged general reads + redaction (#1), providers/status
#    redaction (#2), two-admin legacy-holder removal with keep_data (#4),
#    disconnect auth before Redis delete (#6), strict OAuth actor binding (#9),
#    and Core team key-test probe owner (#10)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_general_api_keys_and_oauth_status_merge_team_availability_and_redact_for_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #1: multi-user general reads merge personal rows + team availability;
    non-admins get connected/has_key with NO team email/account_id/plan/expires/masked_key/base_url;
    admins see team details; personal custom endpoints always appear with full details."""
    _set_multi_user_mode(monkeypatch, auth_mode="local")

    # 1. API keys merge: team has openai key + endpoint; member & admin each have a personal custom provider
    custom_row = {
        "name": "my-custom-gw",
        "parent_provider": "openai",
        "base_url": "https://my-gw.example/v1",
    }
    monkeypatch.setattr(
        api_keys_app,
        "_get_custom_providers",
        create_autospec(api_keys_app._get_custom_providers, return_value=[custom_row]),
    )

    async def _fake_get_keys(uid: str, *, owner_user_id: str | None = None) -> dict[str, Any]:
        if owner_user_id == TEAM_CREDENTIAL_OWNER_ID:
            return {
                "byok_enabled": True,
                "keys": {"openai": "sk-team-secret-9999"},
                "base_urls": {"openai": "https://team-proxy.internal/v1"},
            }
        return {
            "byok_enabled": False,
            "keys": {"my-custom-gw": "sk-personal-custom-1234"},
            "base_urls": {"my-custom-gw": "https://my-gw.example/v1"},
        }

    monkeypatch.setattr(
        api_keys_app,
        "get_user_api_keys",
        create_autospec(api_keys_app.get_user_api_keys, side_effect=_fake_get_keys),
    )

    member_view = await api_keys_app.get_api_keys(user_id=MEMBER_ID)
    assert member_view["byok_enabled"] is True
    member_by_prov = {p["provider"]: p for p in member_view["providers"]}
    assert member_by_prov["openai"]["has_key"] is True
    assert member_by_prov["openai"]["source"] == "team"
    assert member_by_prov["openai"]["masked_key"] is None
    assert member_by_prov["openai"]["base_url"] is None
    assert member_by_prov["my-custom-gw"]["has_key"] is True
    assert member_by_prov["my-custom-gw"].get("source") != "team"
    assert member_by_prov["my-custom-gw"]["masked_key"] == api_keys_app._mask_key("sk-personal-custom-1234")
    assert member_by_prov["my-custom-gw"]["base_url"] == "https://my-gw.example/v1"

    admin_view = await api_keys_app.get_api_keys(user_id=ADMIN_ID)
    admin_by_prov = {p["provider"]: p for p in admin_view["providers"]}
    assert admin_by_prov["openai"]["has_key"] is True
    assert admin_by_prov["openai"]["source"] == "team"
    assert admin_by_prov["openai"]["masked_key"] == api_keys_app._mask_key("sk-team-secret-9999")
    assert admin_by_prov["openai"]["base_url"] == "https://team-proxy.internal/v1"
    assert admin_by_prov["my-custom-gw"]["has_key"] is True
    assert admin_by_prov["my-custom-gw"].get("source") != "team"
    assert admin_by_prov["my-custom-gw"]["masked_key"] == api_keys_app._mask_key("sk-personal-custom-1234")

    # 2. OAuth status merge (built-in codex + native antigravity/muse): team details redacted for member, shown for admin
    from src.dalton.llm.providers.muse.oauth import MUSE_API_KEY_ACCOUNT_ID

    exp = datetime(2027, 6, 1, tzinfo=timezone.utc)
    team_conn_row = {
        "account_id": MUSE_API_KEY_ACCOUNT_ID,
        "email": "boss@company.test",
        "plan_type": "pro",
        "expires_at": exp,
        "needs_reauth_at": None,
        "last_error_code": None,
    }

    async def _fake_get_oauth_conn(
        uid: str, provider: str, *, owner_user_id: str | None = None
    ) -> dict[str, Any] | None:
        if owner_user_id == TEAM_CREDENTIAL_OWNER_ID:
            return dict(team_conn_row)
        return None

    monkeypatch.setattr(
        oauth_app,
        "get_oauth_connection",
        create_autospec(oauth_app.get_oauth_connection, side_effect=_fake_get_oauth_conn),
    )
    monkeypatch.setattr(
        oauth_app,
        "user_feature_enabled",
        create_autospec(oauth_app.user_feature_enabled, return_value=True),
    )
    monkeypatch.setattr(
        oauth_native_app,
        "get_oauth_connection",
        create_autospec(oauth_native_app.get_oauth_connection, side_effect=_fake_get_oauth_conn),
    )
    monkeypatch.setattr(
        oauth_native_app,
        "get_muse_cached_meta",
        create_autospec(
            oauth_native_app.get_muse_cached_meta,
            return_value={"is_subs_active": True, "subs_tier_name": "Max"},
        ),
    )
    monkeypatch.setenv("DALTON_CAPABILITY_NATIVE_OAUTH_SYNC", "true")

    member_codex = await oauth_app.oauth_status("codex", user_id=MEMBER_ID)
    assert member_codex.connected is True
    assert member_codex.state == "connected"
    assert member_codex.source == "team"
    assert member_codex.email is None
    assert member_codex.account_id is None
    assert member_codex.plan_type is None
    assert member_codex.expires_at is None

    admin_codex = await oauth_app.oauth_status("codex", user_id=ADMIN_ID)
    assert admin_codex.connected is True
    assert admin_codex.source == "team"
    assert admin_codex.email == "boss@company.test"
    assert admin_codex.account_id == MUSE_API_KEY_ACCOUNT_ID
    assert admin_codex.plan_type == "pro"
    assert admin_codex.expires_at is not None

    member_muse = await oauth_native_app.muse_status(user_id=MEMBER_ID)
    assert member_muse["connected"] is True
    assert member_muse["source"] == "team"
    assert member_muse["email"] is None
    assert member_muse["account_id"] is None
    assert member_muse["plan_type"] is None
    assert "subs_tier_name" not in member_muse

    admin_muse = await oauth_native_app.muse_status(user_id=ADMIN_ID)
    assert admin_muse["connected"] is True
    assert admin_muse["source"] == "team"
    assert admin_muse["email"] == "boss@company.test"
    assert admin_muse["subs_tier_name"] == "Max"


@pytest.mark.asyncio
async def test_providers_status_redacts_team_oauth_details_for_non_admins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #2: GET /api/v1/dalton/providers/status reuses redact_team_oauth_connection so
    non-admins do not see team OAuth email, plan_type, expires_at, or seconds_left."""
    _set_multi_user_mode(monkeypatch, auth_mode="local")
    from src.dalton.services import provider_status as ps_mod
    from src.server.database import oauth_tokens as oauth_tokens_db

    exp = datetime(2027, 6, 1, tzinfo=timezone.utc)
    team_row = {
        "account_id": "acct-team-1",
        "email": "team-secret@company.test",
        "plan_type": "enterprise",
        "expires_at": exp,
        "needs_reauth_at": None,
        "last_error_code": None,
    }
    monkeypatch.setattr(
        oauth_tokens_db,
        "get_oauth_connection",
        create_autospec(oauth_tokens_db.get_oauth_connection, return_value=team_row),
    )
    monkeypatch.setattr(
        ps_mod,
        "get_last_refresh_event",
        create_autospec(ps_mod.get_last_refresh_event, return_value={"at": "2026-12-01T00:00:00Z"}),
    )
    monkeypatch.setattr(
        ps_mod,
        "list_recent_provider_events",
        create_autospec(ps_mod.list_recent_provider_events, return_value=[]),
    )
    monkeypatch.setattr(
        ps_mod,
        "count_provider_errors_24h",
        create_autospec(ps_mod.count_provider_errors_24h, return_value=0),
    )
    monkeypatch.setattr(
        ps_mod,
        "_fetch_usage_stats_24h",
        create_autospec(ps_mod._fetch_usage_stats_24h, return_value={}),
    )
    monkeypatch.setattr(
        ps_mod,
        "explain_model_availability",
        create_autospec(ps_mod.explain_model_availability, return_value={}),
    )
    monkeypatch.setattr(
        api_keys_db,
        "get_user_api_keys",
        create_autospec(
            api_keys_db.get_user_api_keys,
            return_value={"byok_enabled": False, "keys": {}, "base_urls": {}},
        ),
    )
    from src.dalton.llm import model_prefs as mp_mod

    monkeypatch.setattr(mp_mod, "resolve_dalton_assist_model", create_autospec(mp_mod.resolve_dalton_assist_model, return_value="m1"))
    monkeypatch.setattr(mp_mod, "resolve_dalton_assist_fallback_models", create_autospec(mp_mod.resolve_dalton_assist_fallback_models, return_value=[]))
    monkeypatch.setattr(mp_mod, "resolve_dalton_reviewer_models", create_autospec(mp_mod.resolve_dalton_reviewer_models, return_value=[]))
    monkeypatch.setattr(ps_mod, "check_roles", create_autospec(ps_mod.check_roles, return_value=[]))

    member_status = await ps_mod.get_providers_status(user_id=MEMBER_ID)
    member_codex = next(p for p in member_status["providers"] if p["provider"] == "codex-oauth")
    assert member_codex["configured"] is True
    assert member_codex["credential"]["email"] is None
    assert member_codex["credential"]["plan_type"] is None
    assert member_codex["credential"]["expires_at"] is None
    assert member_codex["credential"]["seconds_left"] is None

    admin_status = await ps_mod.get_providers_status(user_id=ADMIN_ID)
    admin_codex = next(p for p in admin_status["providers"] if p["provider"] == "codex-oauth")
    assert admin_codex["configured"] is True
    assert admin_codex["credential"]["email"] == "team-secret@company.test"
    assert admin_codex["credential"]["plan_type"] == "enterprise"
    assert admin_codex["credential"]["expires_at"] is not None


@pytest.mark.asyncio
async def test_team_oauth_disconnect_verifies_admin_in_tx_before_deleting_redis_pending_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #6: Claude & Codex team disconnect re-checks admin role inside connection_change
    BEFORE deleting the pending Redis flow key (demoted admin leaves Redis untouched)."""
    _set_multi_user_mode(monkeypatch, auth_mode="local")
    monkeypatch.setenv("DALTON_CAPABILITY_NATIVE_OAUTH_SYNC", "true")
    cache, backing = _make_fake_cache()
    from src.utils.cache import redis_cache as redis_cache_mod

    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=cache),
    )

    conn = create_autospec(AsyncConnection, instance=True)

    @asynccontextmanager
    async def _cursor(*a: Any, **kw: Any):
        cur = create_autospec(AsyncCursor, instance=True)
        cur.fetchone.return_value = {"tier": "internal"}  # demoted mid-flight
        yield cur

    conn.cursor.side_effect = _cursor

    @asynccontextmanager
    async def _fake_lock(uid: str, prov: str, *, owner_user_id: str | None = None):
        yield conn

    orig_lock = oauth_app.connection_change
    monkeypatch.setattr(
        oauth_app,
        "connection_change",
        create_autospec(orig_lock, side_effect=_fake_lock),
    )
    delete_spy = create_autospec(oauth_app.delete_oauth_tokens)
    monkeypatch.setattr(oauth_app, "delete_oauth_tokens", delete_spy)

    codex_pending_key = f"{codex_oauth_mod.DEVICE_FLOW.redis_key}:team:{TEAM_CREDENTIAL_OWNER_ID}"
    claude_pending_key = f"oauth:claude:team:{TEAM_CREDENTIAL_OWNER_ID}"
    backing.store[codex_pending_key] = json.dumps({"device_code": "live-codex"})
    backing.store[claude_pending_key] = json.dumps({"state": "live-claude-state"})

    with pytest.raises(HTTPException) as exc_codex:
        await team_router_mod.team_oauth_disconnect_endpoint(key="codex", admin_user_id=ADMIN_ID)
    assert exc_codex.value.status_code == 403
    assert codex_pending_key in backing.store

    with pytest.raises(HTTPException) as exc_claude:
        await team_router_mod.team_oauth_disconnect_endpoint(key="claude", admin_user_id=ADMIN_ID)
    assert exc_claude.value.status_code == 403
    assert claude_pending_key in backing.store
    delete_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_claude_missing_binding_rejected_and_antigravity_done_marker_bound_to_initiator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #9: (a) Claude callback in multi-user mode refuses when Redis state binding is missing;
    (b) Antigravity done marker binds initiating admin A so admin B polling never claims A's flow."""
    _set_multi_user_mode(monkeypatch, auth_mode="local")
    cache, backing = _make_fake_cache()
    from src.utils.cache import redis_cache as redis_cache_mod

    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=cache),
    )

    # (a) Team pending Claude flow exists in Redis, but state binding key is absent -> 403
    with pc_mod.credential_route_context(owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope="team"):
        with pytest.raises(HTTPException) as exc_missing:
            await pc_mod.verify_route_claude_callback(
                cache, ADMIN_ID, "code123#unbound-state"
            )
    assert exc_missing.value.status_code == 403
    assert exc_missing.value.detail["code"] == pc_mod.OAUTH_SCOPE_MISMATCH_CODE

    # (b) Antigravity team flow completed by ADMIN_ID: ADMIN_B cannot claim it, ADMIN_ID can
    admin_b = "99999999-9999-4999-8999-999999999999"
    flow_raw = json.dumps(
        pc_mod.bind_oauth_flow_state(
            {"verifier": "v", "state": "s"},
            actor_user_id=ADMIN_ID,
            owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
            scope="team",
        )
    )
    marker = agy_oauth_mod._flow_marker(flow_raw, actor_user_id=ADMIN_ID, scope="team")
    _fk, done_key = agy_oauth_mod._flow_keys(
        ADMIN_ID, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope="team"
    )
    cur_key = agy_oauth_mod._current_flow_key(
        ADMIN_ID, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope="team"
    )
    backing.store[cur_key] = marker
    backing.store[done_key] = marker
    monkeypatch.setattr(
        agy_oauth_mod,
        "get_oauth_tokens",
        create_autospec(agy_oauth_mod.get_oauth_tokens, return_value={"access_token": "ag-tok"}),
    )

    # Admin B polling team flow gets False (pending), never claiming Admin A's completion
    assert (
        await agy_oauth_mod.check_login_complete(
            admin_b, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope="team"
        )
        is False
    )
    # Initiating Admin A gets True
    assert (
        await agy_oauth_mod.check_login_complete(
            ADMIN_ID, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope="team"
        )
        is True
    )


@pytest.mark.asyncio
async def test_core_key_test_records_probe_verdict_on_team_owner_for_team_route_and_actor_for_personal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #10: team key test records Core tool-calling probe results on TEAM_CREDENTIAL_OWNER_ID,
    while personal key test records them on the calling user_id."""
    _set_multi_user_mode(monkeypatch, auth_mode="local")
    from src.dalton.llm import tool_probe as tp_mod

    monkeypatch.setattr(
        api_keys_app,
        "_get_custom_providers",
        create_autospec(api_keys_app._get_custom_providers, return_value=[]),
    )
    monkeypatch.setattr(
        api_keys_app,
        "throttle",
        create_autospec(api_keys_app.throttle, return_value=True),
    )
    monkeypatch.setattr(
        api_keys_app,
        "_user_endpoint_transport",
        create_autospec(api_keys_app._user_endpoint_transport, return_value=None),
    )
    monkeypatch.setattr(
        api_keys_app.key_probe,
        "check_key",
        create_autospec(api_keys_app.key_probe.check_key, return_value={"success": True}),
    )

    recorded_owners: list[str] = []

    async def _fake_probe(*, user_id: str, **kwargs: Any) -> dict[str, Any]:
        recorded_owners.append(user_id)
        return {"success": True, "tool_calling": True}

    monkeypatch.setattr(
        tp_mod,
        "probe_tool_calling_for_key_test",
        create_autospec(tp_mod.probe_tool_calling_for_key_test, side_effect=_fake_probe),
    )

    await team_router_mod.test_team_api_key_endpoint(
        body=api_keys_app.TestApiKeyRequest(provider="openai", api_key="sk-team-probe"),
        admin_user_id=ADMIN_ID,
    )
    await api_keys_app.test_api_key(
        body=api_keys_app.TestApiKeyRequest(provider="openai", api_key="sk-pers-probe"),
        user_id=MEMBER_ID,
    )

    assert recorded_owners == [TEAM_CREDENTIAL_OWNER_ID, MEMBER_ID]


@pytest.mark.asyncio
async def test_read_route_oauth_connection_marks_personal_needs_reauth_on_team_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a member's personal OAuth row needs reauth and the team row for the
    same provider is healthy, read_route_oauth_connection returns the redacted
    team row with personal_needs_reauth=True; without a healthy team row it
    returns the personal row without personal_needs_reauth."""
    _set_multi_user_mode(monkeypatch, auth_mode="local")
    from datetime import datetime, timezone
    from src.dalton.personal_credentials import read_route_oauth_connection
    from src.server.database.oauth_tokens import get_oauth_connection
    from src.server.models.oauth import OAuthStatus

    flagged_at = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    personal_expired = {
        "account_id": "pers-acct",
        "email": "member@example.com",
        "plan_type": "plus",
        "expires_at": flagged_at,
        "needs_reauth_at": flagged_at,
        "last_error_code": "invalid_grant",
    }
    team_healthy = {
        "account_id": "team-acct",
        "email": "team@example.com",
        "plan_type": "team",
        "expires_at": datetime(2027, 1, 1, tzinfo=timezone.utc),
        "needs_reauth_at": None,
        "last_error_code": None,
    }

    monkeypatch.setattr(
        "src.dalton.personal_credentials.is_caller_admin_for_credential_details",
        create_autospec(
            pc_mod.is_caller_admin_for_credential_details,
            return_value=False,
        ),
    )

    async def _fetch_both(
        _user_id: str, _provider: str, *, owner_user_id: str | None = None
    ) -> dict[str, Any] | None:
        return team_healthy if owner_user_id == TEAM_CREDENTIAL_OWNER_ID else personal_expired

    fetch_both = create_autospec(get_oauth_connection, side_effect=_fetch_both)
    row_with_team = await read_route_oauth_connection(MEMBER_ID, "codex-oauth", fetch=fetch_both)
    assert row_with_team is not None
    assert row_with_team["source"] == "team"
    assert row_with_team["personal_needs_reauth"] is True
    assert row_with_team["email"] is None  # redacted for non-admin
    status_with_team = OAuthStatus.from_row(row_with_team)
    assert status_with_team.state == "connected"
    assert status_with_team.source == "team"
    assert status_with_team.personal_needs_reauth is True

    async def _fetch_personal_only(
        _user_id: str, _provider: str, *, owner_user_id: str | None = None
    ) -> dict[str, Any] | None:
        return None if owner_user_id == TEAM_CREDENTIAL_OWNER_ID else personal_expired

    fetch_personal_only = create_autospec(
        get_oauth_connection, side_effect=_fetch_personal_only
    )
    row_no_team = await read_route_oauth_connection(
        MEMBER_ID, "codex-oauth", fetch=fetch_personal_only
    )
    assert row_no_team is not None
    assert row_no_team.get("source") is None
    assert row_no_team.get("personal_needs_reauth") is None
    status_no_team = OAuthStatus.from_row(row_no_team)
    assert status_no_team.state == "needs_reauth"
    assert status_no_team.personal_needs_reauth is None
