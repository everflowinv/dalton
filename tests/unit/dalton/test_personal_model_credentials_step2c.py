"""Unit tests for Lane 686 Step 2c:
1. Company/system tasks always resolve to ("team", COMPANY_SYSTEM_USER_ID),
   including internal dedup team API key resolution via resolve_credential_owner.
2. Multi-user provider status probe & role_warnings resolve strictly to team owner.
3. Quota/capacity cooldown keys use one shared builder and are isolated by owner.
4. Test-model / key-test success clears all cooldown pools strictly under that owner's prefix,
   including single-user lazy-built clients.
5. Step 2b follow-ups: read-only hint paths, local dynamic model discovery,
   system-account Claude Code stamping, unlisted custom fallback OAuth 401 finalization.

All test doubles use ``create_autospec`` (no signature-swallowing mocks).
"""

from __future__ import annotations

import fnmatch
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import pytest
from fastapi import HTTPException

import src.dalton.access_tiers as access_tiers_mod
import src.dalton.app.internal_llm_router as internal_llm_router
import src.dalton.coverage.dedup as dedup_mod
import src.dalton.llm.credential_health as cred_health_mod
import src.dalton.llm.model_resilience_dalton as resilience_mod
import src.dalton.llm.native_catalog as native_catalog_mod
import src.dalton.llm.oauth_refresh as oauth_refresh_mod
import src.dalton.llm.unattended_fallback as unattended_fb_mod
import src.dalton.personal_credentials as pc_mod
import src.dalton.services.model_availability_watch as watch_mod
import src.dalton.services.provider_status as provider_status_mod
import src.llms.llm as llm_mod
import src.server.app.api_keys as api_keys_app
import src.server.database.api_keys as api_keys_db
import src.server.database.oauth_tokens as oauth_tokens_db
import src.server.services.llm.clients as clients_mod
import src.server.services.llm.provider_models.service as pm_service
import src.server.services.oauth_health as oauth_health_mod
import src.server.services.subagents.context as subagent_ctx_mod
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.credentials import TEAM_CREDENTIAL_OWNER_ID
from src.server.services.oauth_protocol import TokenSet
from src.server.services.policy import Policy

ALICE_ID = "11111111-1111-4111-8111-111111111111"
BOB_ID = "22222222-2222-4222-8222-222222222222"

_REAL_GET_BYOK_CONFIGS = api_keys_db.get_byok_configs_for_providers
_REAL_GET_BYOK_ONE = api_keys_db.get_byok_config_for_provider
_REAL_GET_OAUTH_CONN = oauth_tokens_db.get_oauth_connection


def _set_multi_user(monkeypatch: pytest.MonkeyPatch, *, auth_mode: str = "supabase") -> None:
    monkeypatch.setenv("HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", auth_mode)
    monkeypatch.setenv("DALTON_CAPABILITY_NATIVE_OAUTH_SYNC", "true")
    monkeypatch.delenv("DALTON_OPERATOR_LLM_ENDPOINTS", raising=False)


class _StubClient:
    def __init__(self, *, model_name: str, metadata: dict[str, Any] | None = None) -> None:
        self.model_name = model_name
        self.model = model_name
        self.metadata: dict[str, Any] = dict(metadata or {})

    async def ainvoke(self, messages: Any) -> Any:
        return SimpleNamespace(content="PONG", usage_metadata={})


class _FakeRedis:
    """In-memory Redis stand-in supporting ``get``, ``set``, ``delete``, and ``delete_pattern``."""

    def __init__(self) -> None:
        self.enabled = True
        self.client = self
        self.kv: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.kv.get(key)

    async def set(self, key: str, value: Any, *, ex: int | None = None) -> None:
        self.kv[key] = value

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.kv:
                del self.kv[key]
                removed += 1
        return removed

    async def delete_pattern(self, pattern: str) -> int:
        matched = [k for k in list(self.kv) if fnmatch.fnmatchcase(k, pattern)]
        for k in matched:
            del self.kv[k]
        return len(matched)


def _patch_oauth_store(
    monkeypatch: pytest.MonkeyPatch,
    rows: dict[tuple[str, str], dict[str, Any]],
) -> None:
    async def _get_conn(
        uid: str,
        provider: str,
        *,
        conn: Any = None,
        owner_user_id: str | None = None,
    ) -> dict[str, Any] | None:
        target = owner_user_id if owner_user_id is not None else TEAM_CREDENTIAL_OWNER_ID
        row = rows.get((target, provider))
        return dict(row) if row is not None else None

    mock_conn = create_autospec(_REAL_GET_OAUTH_CONN, side_effect=_get_conn)
    monkeypatch.setattr(oauth_tokens_db, "get_oauth_connection", mock_conn)
    monkeypatch.setattr(pc_mod, "get_oauth_connection", mock_conn)


def _patch_byok_store(
    monkeypatch: pytest.MonkeyPatch,
    keys_by_owner: dict[str, dict[str, dict[str, Any]]],
) -> None:
    async def _batch(
        uid: str,
        providers: list[str],
        *,
        owner_user_id: str | None = None,
        conn: Any = None,
    ) -> dict[str, dict[str, Any]]:
        owner = owner_user_id if owner_user_id is not None else TEAM_CREDENTIAL_OWNER_ID
        bucket = keys_by_owner.get(owner, {})
        return {p: dict(bucket[p]) for p in providers if p in bucket}

    async def _one(
        uid: str,
        provider: str,
        *,
        owner_user_id: str | None = None,
        conn: Any = None,
    ) -> dict[str, Any] | None:
        owner = owner_user_id if owner_user_id is not None else TEAM_CREDENTIAL_OWNER_ID
        row = keys_by_owner.get(owner, {}).get(provider)
        return dict(row) if row is not None else None

    batch_mock = create_autospec(_REAL_GET_BYOK_CONFIGS, side_effect=_batch)
    one_mock = create_autospec(_REAL_GET_BYOK_ONE, side_effect=_one)
    monkeypatch.setattr(api_keys_db, "get_byok_configs_for_providers", batch_mock)
    monkeypatch.setattr(api_keys_db, "get_byok_config_for_provider", one_mock)
    monkeypatch.setattr(pc_mod, "get_byok_configs_for_providers", batch_mock)


# ---------------------------------------------------------------------------
# 1. Company / system tasks strictly resolve to ("team", COMPANY_SYSTEM_USER_ID)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_internal_llm_complete_uses_company_system_user_not_primary_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 1: /internal/llm/complete runs under COMPANY_SYSTEM_USER_ID in multi-user mode."""
    _set_multi_user(monkeypatch, auth_mode="supabase")

    # Even if a primary admin exists, internal_llm_complete must NOT look up or run under them.
    mock_primary = create_autospec(
        access_tiers_mod.get_primary_admin_user_id,
        side_effect=AssertionError("must not resolve primary admin in multi-user mode"),
    )
    monkeypatch.setattr(access_tiers_mod, "get_primary_admin_user_id", mock_primary)
    monkeypatch.setattr(
        internal_llm_router,
        "get_allowed_host_oauth_models",
        create_autospec(
            internal_llm_router.get_allowed_host_oauth_models,
            return_value=frozenset({"gpt-6.1-terra-oauth"}),
        ),
    )

    seen_users: list[tuple[str, str]] = []

    async def _fake_claim(**kwargs: Any):
        seen_users.append(("claim", str(kwargs.get("user_id"))))
        return "claimed", None, SimpleNamespace(id="j1")

    async def _fake_avail(uid: str, model: str, **kwargs: Any):
        seen_users.append(("avail", uid))
        return unattended_fb_mod.SubscriptionAvailability(available=True, model_name=model)

    async def _fake_complete(**kwargs: Any):
        seen_users.append(("complete", str(kwargs.get("user_id"))))
        return SimpleNamespace(
            ok=True,
            text="ok",
            data=None,
            model=kwargs.get("model"),
            status="done",
            error=None,
            error_kind=None,
            usage={},
            cash_usd=0.0,
            notional_usd=0.0,
        )

    async def _fake_finalize(*args: Any, **kwargs: Any):
        return None

    monkeypatch.setattr(
        internal_llm_router,
        "claim_completion_journal",
        create_autospec(internal_llm_router.claim_completion_journal, side_effect=_fake_claim),
    )
    monkeypatch.setattr(
        unattended_fb_mod,
        "inspect_subscription_availability",
        create_autospec(unattended_fb_mod.inspect_subscription_availability, side_effect=_fake_avail),
    )
    monkeypatch.setattr(
        internal_llm_router,
        "dalton_complete",
        create_autospec(internal_llm_router.dalton_complete, side_effect=_fake_complete),
    )
    monkeypatch.setattr(
        internal_llm_router,
        "finalize_claimed_completion_journal",
        create_autospec(
            internal_llm_router.finalize_claimed_completion_journal, side_effect=_fake_finalize
        ),
    )

    resp = await internal_llm_router.internal_llm_complete(
        internal_llm_router.InternalLLMCompleteRequest(
            model="gpt-6.1-terra-oauth",
            user_prompt="ping",
        )
    )
    assert resp.ok is True
    assert seen_users == [
        ("claim", COMPANY_SYSTEM_USER_ID),
        ("avail", COMPANY_SYSTEM_USER_ID),
        ("complete", COMPANY_SYSTEM_USER_ID),
    ]
    mock_primary.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_availability_watch_and_dedup_strictly_use_team_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 1: availability watch and internal dedup always resolve strictly to team owner."""
    _set_multi_user(monkeypatch, auth_mode="supabase")

    # model_availability_watch resolves directly to COMPANY_SYSTEM_USER_ID without primary admin
    assert watch_mod.resolve_credential_holder_user_id() == COMPANY_SYSTEM_USER_ID

    seen_watch_uids: list[str] = []

    async def _fake_available(uid: str, provider: str, *, refresh: bool = False, q: str | None = None):
        seen_watch_uids.append(uid)
        raise pm_service.NotConnected(provider)

    async def _fake_agy(uid: str, mc: Any):
        seen_watch_uids.append(uid)
        raise pm_service.NotConnected("antigravity-oauth")

    monkeypatch.setattr(
        pm_service,
        "available_models",
        create_autospec(pm_service.available_models, side_effect=_fake_available),
    )
    monkeypatch.setattr(
        watch_mod,
        "_fetch_antigravity_available_models",
        create_autospec(watch_mod._fetch_antigravity_available_models, side_effect=_fake_agy),
    )

    report = await watch_mod.run_model_availability_check(
        user_id=ALICE_ID, probe_codex_upgrade=False
    )
    assert report["user_id"] == COMPANY_SYSTEM_USER_ID
    assert seen_watch_uids and set(seen_watch_uids) == {COMPANY_SYSTEM_USER_ID}

    # Internal dedup resolves strictly via team owner (OAuth, team API key, or platform fallback)
    captured_dedup: list[dict[str, Any]] = []

    async def _fake_dedup_complete(**kwargs: Any):
        captured_dedup.append(dict(kwargs))
        return SimpleNamespace(ok=True, data=dedup_mod.DedupLlmResult(matches=[]), text=None)

    monkeypatch.setattr(
        dedup_mod,
        "dalton_complete",
        create_autospec(dedup_mod.dalton_complete, side_effect=_fake_dedup_complete),
    )
    now = datetime.now(timezone.utc)
    _patch_oauth_store(
        monkeypatch,
        {
            (TEAM_CREDENTIAL_OWNER_ID, "codex-oauth"): {
                "account_id": "acct-team",
                "email": "team@example.com",
                "plan_type": "pro",
                "expires_at": now + timedelta(hours=1),
                "needs_reauth_at": None,
                "last_error_code": None,
            }
        },
    )
    _patch_byok_store(
        monkeypatch,
        {
            ALICE_ID: {"deepseek": {"api_key": "sk-alice-personal", "base_url": None}},
            TEAM_CREDENTIAL_OWNER_ID: {"deepseek": {"api_key": "sk-team-deepseek", "base_url": None}},
        },
    )
    import time

    batch = [
        dedup_mod._CandidateEntry(
            short_id="1",
            order_idx=0,
            ws_id="ws-1",
            unit_id=None,
            unbound_unit=False,
            workspace_name="Existing Co",
            owner_name="Alice",
            lead_analyst_name=None,
            ticker=None,
            unit_ticker=None,
            unit_display_name=None,
            doc_ticker=None,
            doc_name=None,
            doc_name_zh=None,
            is_unit=False,
            activity_ts=0.0,
            ws_row=None,
        )
    ]

    # (a) OAuth model -> team owner, is_byok=True (same team-owner path as API key models)
    await dedup_mod._run_batch_with_fallback(
        uid=ALICE_ID,
        raw_name="Acme Corp",
        batch=batch,
        models=["gpt-6.1-terra-oauth"],
        deadline=time.monotonic() + 30.0,
        is_external=False,
    )
    assert len(captured_dedup) == 1
    assert captured_dedup[0]["credential_user_id"] == COMPANY_SYSTEM_USER_ID
    assert captured_dedup[0]["is_byok"] is True

    # (b) Built-in API model whose key lives only in team settings -> resolves team API key
    #     via resolve_model_client -> resolve_credential_owner(TEAM_CREDENTIAL_OWNER_ID) even without env key!
    captured_dedup.clear()
    await dedup_mod._run_batch_with_fallback(
        uid=ALICE_ID,
        raw_name="Acme Corp",
        batch=batch,
        models=["deepseek-flash"],
        deadline=time.monotonic() + 30.0,
        is_external=False,
    )
    assert len(captured_dedup) == 1
    assert captured_dedup[0]["credential_user_id"] == COMPANY_SYSTEM_USER_ID
    assert captured_dedup[0]["is_byok"] is True

    # Verify end-to-end client resolution with those exact kwargs uses TEAM's API key (not env, not Alice's)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    from src.server.services.llm import user_models as user_models_mod

    monkeypatch.setattr(
        user_models_mod,
        "get_model_preference",
        create_autospec(user_models_mod.get_model_preference, return_value={}),
    )
    built_api = await clients_mod.resolve_model_client(
        captured_dedup[0]["credential_user_id"],
        "deepseek-flash",
        is_byok=captured_dedup[0]["is_byok"],
        allow_platform_fallback=True,
        policy=Policy(),
        ignore_custom_models=True,
    )
    assert built_api.client is not None
    assert built_api.client.metadata["credential_scope"] == "team"
    assert built_api.client.metadata["credential_owner_id"] == COMPANY_SYSTEM_USER_ID
    raw_key = (
        getattr(built_api.client, "anthropic_api_key", None)
        or getattr(built_api.client, "api_key", None)
        or getattr(built_api.client, "openai_api_key", None)
    )
    key_str = raw_key.get_secret_value() if hasattr(raw_key, "get_secret_value") else str(raw_key)
    assert key_str == "sk-team-deepseek"


# ---------------------------------------------------------------------------
# 2, 3, 4 & 6. Per-owner cooldown keys, provider probe & key-test clearing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cooldown_keys_isolated_per_owner_and_multi_user_probe_uses_team_owner_clearing_all_pools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Items 2, 3 & 4: Per-owner cooldown isolation; multi-user probe & role_warnings use team owner
    and clear ALL vendor/capacity pools for that owner+provider without touching personal keys.
    """
    _set_multi_user(monkeypatch, auth_mode="supabase")
    now = datetime.now(timezone.utc)
    fake_redis = _FakeRedis()

    from src.utils.cache import redis_cache

    monkeypatch.setattr(
        redis_cache,
        "get_cache_client",
        create_autospec(redis_cache.get_cache_client, return_value=fake_redis),
    )

    # Same upstream account_id on both Alice and Team -> identical cred_id!
    shared_row = {
        "account_id": "acct-shared-upstream",
        "email": "shared@example.com",
        "plan_type": "pro",
        "expires_at": now + timedelta(hours=1),
        "updated_at": now,
        "needs_reauth_at": None,
        "last_error_code": None,
    }
    _patch_oauth_store(
        monkeypatch,
        {
            (ALICE_ID, "antigravity-oauth"): dict(shared_row),
            (TEAM_CREDENTIAL_OWNER_ID, "antigravity-oauth"): dict(shared_row),
        },
    )

    shared_cred_id = unattended_fb_mod.resolve_oauth_credential_id_from_row(shared_row)

    alice_client = _StubClient(
        model_name="gemini-4-carbon-medium-oauth",
        metadata={
            "manifest_model": "gemini-4-carbon-medium-oauth",
            "pricing_provider": "antigravity-oauth",
            "billing_type": "oauth",
            "credential_scope": "personal",
            "credential_owner_id": ALICE_ID,
        },
    )
    oauth_refresh_mod.tag_oauth_client(
        alice_client,
        oauth_refresh_mod.OAuthRebuildSpec(
            user_id=ALICE_ID,
            model_name="gemini-4-carbon-medium-oauth",
            provider="antigravity-oauth",
            credential_id=shared_cred_id,
            credential_owner_id=ALICE_ID,
        ),
    )
    team_client = _StubClient(
        model_name="gemini-4-carbon-medium-oauth",
        metadata={
            "manifest_model": "gemini-4-carbon-medium-oauth",
            "pricing_provider": "antigravity-oauth",
            "billing_type": "oauth",
            "credential_scope": "team",
            "credential_owner_id": TEAM_CREDENTIAL_OWNER_ID,
        },
    )
    oauth_refresh_mod.tag_oauth_client(
        team_client,
        oauth_refresh_mod.OAuthRebuildSpec(
            user_id=BOB_ID,
            model_name="gemini-4-carbon-medium-oauth",
            provider="antigravity-oauth",
            credential_id=shared_cred_id,
            credential_owner_id=TEAM_CREDENTIAL_OWNER_ID,
        ),
    )

    # Canonical builder matches quota_redis_key
    alice_gemini_key = resilience_mod.quota_redis_key(
        "gemini-4-carbon-medium-oauth", alice_client, user_id=ALICE_ID
    )
    team_gemini_key = resilience_mod.quota_redis_key(
        "gemini-4-carbon-medium-oauth", team_client, user_id=BOB_ID
    )
    team_claude_key = resilience_mod.build_quota_cooldown_key(
        model_name="claude-4.6-sonnet-oauth",
        provider="antigravity-oauth",
        credential_id=shared_cred_id,
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
    )
    assert alice_gemini_key == resilience_mod.build_quota_cooldown_key(
        user_id=ALICE_ID,
        model_name="gemini-4-carbon-medium-oauth",
        provider="antigravity-oauth",
        credential_id=shared_cred_id,
        owner_user_id=ALICE_ID,
    )
    assert alice_gemini_key is not None and team_gemini_key is not None and team_claude_key is not None
    assert f":{ALICE_ID}:" in alice_gemini_key
    assert f":{TEAM_CREDENTIAL_OWNER_ID}:" in team_gemini_key
    assert alice_gemini_key != team_gemini_key
    assert team_claude_key != team_gemini_key

    cooldown_payload = {
        "expires_at": (now + timedelta(days=3)).timestamp(),
        "refusal": {"reason": "quota_exceeded"},
        "model": "gemini-4-carbon-medium-oauth",
    }
    fake_redis.kv[team_gemini_key] = dict(cooldown_payload)
    # Alice is NOT affected by Team's cooldown; Bob (falling back to team) IS blocked!
    alice_avail = await unattended_fb_mod.inspect_subscription_availability(
        ALICE_ID, "gemini-4-carbon-medium-oauth", include_any_cooldown=True
    )
    bob_avail = await unattended_fb_mod.inspect_subscription_availability(
        BOB_ID, "gemini-4-carbon-medium-oauth", include_any_cooldown=True
    )
    assert alice_avail.available is True
    assert bob_avail.available is False
    assert bob_avail.kind == "quota_cooldown"

    # Seed multiple vendor pools (gemini + claude) and capacity_unavailable on TEAM, plus Alice's key
    fake_redis.kv[alice_gemini_key] = dict(cooldown_payload)
    fake_redis.kv[team_claude_key] = dict(cooldown_payload)
    team_cap_key = cred_health_mod.capacity_unavailable_redis_key(
        cred_user_id=TEAM_CREDENTIAL_OWNER_ID,
        provider="antigravity-oauth",
        model_name="claude-4.6-sonnet-oauth",
        credential_id=shared_cred_id,
    )
    assert team_cap_key is not None
    fake_redis.kv[team_cap_key] = {"reason": "capacity_exhausted_503"}

    import src.dalton.llm.complete as complete_mod

    monkeypatch.setattr(
        provider_status_mod,
        "ensure_provider_enabled",
        create_autospec(provider_status_mod.ensure_provider_enabled, return_value=None),
    )
    monkeypatch.setattr(
        provider_status_mod,
        "record_provider_event",
        create_autospec(provider_status_mod.record_provider_event, return_value=None),
    )

    async def _fake_probe_complete(**kwargs: Any):
        return SimpleNamespace(text="PONG", usage={}, cash_usd=0.0, notional_usd=0.0)

    monkeypatch.setattr(
        complete_mod,
        "dalton_complete",
        create_autospec(complete_mod.dalton_complete, side_effect=_fake_probe_complete),
    )

    # Admin Alice clicks "Test" on Provider Status page (no model arg -> default probe model only):
    # MUST resolve client for TEAM_CREDENTIAL_OWNER_ID (not ALICE_ID), clear ALL team vendor pools
    # (gemini + claude + capacity_unavailable), and NEVER touch Alice's personal key!
    seen_resolve_uids: list[str] = []

    async def _fake_resolve_client(uid: str, model_name: str, **kwargs: Any):
        seen_resolve_uids.append(uid)
        return SimpleNamespace(client=team_client)

    monkeypatch.setattr(
        clients_mod,
        "resolve_model_client",
        create_autospec(clients_mod.resolve_model_client, side_effect=_fake_resolve_client),
    )
    res_team = await provider_status_mod.probe_provider(
        "antigravity-oauth", user_id=ALICE_ID
    )
    assert res_team["ok"] is True
    assert seen_resolve_uids == [TEAM_CREDENTIAL_OWNER_ID]
    assert team_gemini_key not in fake_redis.kv
    assert team_claude_key not in fake_redis.kv
    assert team_cap_key not in fake_redis.kv
    assert alice_gemini_key in fake_redis.kv

    # Personal clear NEVER touches team key even when both share the exact same cred_id
    fake_redis.kv[team_gemini_key] = dict(cooldown_payload)
    await pc_mod.clear_cooldowns_on_probe_success(
        owner_user_id=ALICE_ID,
        provider="antigravity-oauth",
    )
    assert alice_gemini_key not in fake_redis.kv
    assert team_gemini_key in fake_redis.kv


@pytest.mark.asyncio
async def test_multi_user_provider_status_role_warnings_use_team_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 2: get_providers_status computes role_warnings via TEAM_CREDENTIAL_OWNER_ID in multi-user mode."""
    _set_multi_user(monkeypatch, auth_mode="supabase")
    import src.dalton.llm.model_prefs as model_prefs_mod
    import src.dalton.services.team_model_catalog.compiled as compiled_mod

    fake_mc = SimpleNamespace(llm_config={}, flat_providers={})
    monkeypatch.setattr(
        compiled_mod,
        "confirmed_catalog",
        create_autospec(
            compiled_mod.confirmed_catalog,
            return_value=SimpleNamespace(model_config=fake_mc, dalton_meta={}, provider_variants={}),
        ),
    )
    monkeypatch.setattr(
        provider_status_mod,
        "_fetch_usage_stats_24h",
        create_autospec(provider_status_mod._fetch_usage_stats_24h, return_value={}),
    )
    monkeypatch.setattr(
        provider_status_mod,
        "list_recent_provider_events",
        create_autospec(provider_status_mod.list_recent_provider_events, return_value=[]),
    )
    monkeypatch.setattr(
        api_keys_db,
        "get_user_api_keys",
        create_autospec(api_keys_db.get_user_api_keys, return_value={"keys": {}}),
    )
    monkeypatch.setattr(
        pc_mod,
        "is_caller_admin_for_credential_details",
        create_autospec(pc_mod.is_caller_admin_for_credential_details, return_value=True),
    )

    seen_role_uids: list[tuple[str, str | None]] = []

    async def _fake_explain(*, user_id: str | None = None):
        seen_role_uids.append(("explain", user_id))
        return {}

    async def _fake_assist(user_id: str) -> str:
        seen_role_uids.append(("assist", user_id))
        return "gpt-6.1-terra-oauth"

    async def _fake_fb(user_id: str) -> list[str]:
        seen_role_uids.append(("assist_fb", user_id))
        return []

    async def _fake_rev(user_id: str) -> list[str]:
        seen_role_uids.append(("reviewer", user_id))
        return []

    monkeypatch.setattr(
        provider_status_mod,
        "explain_model_availability",
        create_autospec(provider_status_mod.explain_model_availability, side_effect=_fake_explain),
    )
    monkeypatch.setattr(
        model_prefs_mod,
        "resolve_dalton_assist_model",
        create_autospec(model_prefs_mod.resolve_dalton_assist_model, side_effect=_fake_assist),
    )
    monkeypatch.setattr(
        model_prefs_mod,
        "resolve_dalton_assist_fallback_models",
        create_autospec(model_prefs_mod.resolve_dalton_assist_fallback_models, side_effect=_fake_fb),
    )
    monkeypatch.setattr(
        model_prefs_mod,
        "resolve_dalton_reviewer_models",
        create_autospec(model_prefs_mod.resolve_dalton_reviewer_models, side_effect=_fake_rev),
    )
    _patch_oauth_store(monkeypatch, {})

    await provider_status_mod.get_providers_status(user_id=ALICE_ID)
    assert seen_role_uids == [
        ("explain", TEAM_CREDENTIAL_OWNER_ID),
        ("assist", TEAM_CREDENTIAL_OWNER_ID),
        ("assist_fb", TEAM_CREDENTIAL_OWNER_ID),
        ("reviewer", TEAM_CREDENTIAL_OWNER_ID),
    ]


@pytest.mark.asyncio
async def test_run_route_key_test_clears_cooldowns_on_success_and_isolates_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Items 1 & 4: run_route_key_test checks ``success`` (not ``valid``) and clears only that owner's keys."""
    _set_multi_user(monkeypatch, auth_mode="supabase")
    fake_redis = _FakeRedis()

    from contextlib import asynccontextmanager
    from src.dalton.llm import tool_probe as tool_probe_mod
    from src.server.services.llm import key_probe as key_probe_mod
    from src.utils.cache import redis_cache

    monkeypatch.setattr(
        redis_cache,
        "get_cache_client",
        create_autospec(redis_cache.get_cache_client, return_value=fake_redis),
    )

    @asynccontextmanager
    async def _noop_transport_scope(transport: Any):
        yield transport

    monkeypatch.setattr(
        tool_probe_mod,
        "core_key_test_transport_scope",
        create_autospec(tool_probe_mod.core_key_test_transport_scope, side_effect=_noop_transport_scope),
    )
    monkeypatch.setattr(
        tool_probe_mod,
        "core_key_probe_options",
        create_autospec(tool_probe_mod.core_key_probe_options, return_value={}),
    )

    async def _passthrough_tool_probe(
        *,
        user_id: str,
        provider: str,
        provider_info: dict[str, Any],
        api_key: str,
        base_url: str | None,
        check_result: dict[str, Any],
        model: str | None = None,
        models: list[str] | None = None,
        custom_provider_entry: dict[str, Any] | None = None,
        transport: Any = None,
    ) -> dict[str, Any]:
        return dict(check_result)

    monkeypatch.setattr(
        tool_probe_mod,
        "probe_tool_calling_for_key_test",
        create_autospec(
            tool_probe_mod.probe_tool_calling_for_key_test,
            side_effect=_passthrough_tool_probe,
        ),
    )

    async def _fake_transport(url: str | None, *, user_id: str | None = None) -> Any:
        return None

    transport_mock = create_autospec(api_keys_app._user_endpoint_transport, side_effect=_fake_transport)

    alice_key = resilience_mod.build_quota_cooldown_key(
        model_name="deepseek-flash",
        provider="deepseek",
        owner_user_id=ALICE_ID,
    )
    team_key = resilience_mod.build_quota_cooldown_key(
        model_name="deepseek-flash",
        provider="deepseek",
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
    )
    assert alice_key is not None and team_key is not None
    body = SimpleNamespace(
        provider="deepseek",
        api_key="sk-test",
        base_url="https://api.deepseek.com",
        model="deepseek-flash",
        models=None,
    )
    prov_info = {"base_url": "https://api.deepseek.com"}

    # (a) success=False does NOT clear cooldowns
    fake_redis.kv[alice_key] = {"reason": "quota_exceeded"}
    fake_redis.kv[team_key] = {"reason": "quota_exceeded"}
    fail_check = create_autospec(
        key_probe_mod.check_key,
        return_value={"success": False, "message": "Invalid key"},
    )
    with pc_mod.credential_route_context(owner_user_id=ALICE_ID, scope="personal"):
        res_fail = await pc_mod.run_route_key_test(
            ALICE_ID, body, prov_info, None, transport_fn=transport_mock, check_key_fn=fail_check
        )
    assert res_fail["success"] is False
    assert alice_key in fake_redis.kv
    assert team_key in fake_redis.kv

    # (b) Personal key test with success=True (no "valid" field) clears ONLY Alice's key, never Team's
    ok_check = create_autospec(
        key_probe_mod.check_key,
        return_value={"success": True, "message": "Connected"},
    )
    with pc_mod.credential_route_context(owner_user_id=ALICE_ID, scope="personal"):
        res_personal = await pc_mod.run_route_key_test(
            ALICE_ID, body, prov_info, None, transport_fn=transport_mock, check_key_fn=ok_check
        )
    assert res_personal["success"] is True
    assert alice_key not in fake_redis.kv
    assert team_key in fake_redis.kv

    # (c) Re-seed Alice's key; Team key test with success=True clears ONLY Team's key, never Alice's
    fake_redis.kv[alice_key] = {"reason": "quota_exceeded"}
    with pc_mod.credential_route_context(owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope="team"):
        res_team = await pc_mod.run_route_key_test(
            ALICE_ID, body, prov_info, None, transport_fn=transport_mock, check_key_fn=ok_check
        )
    assert res_team["success"] is True
    assert team_key not in fake_redis.kv
    assert alice_key in fake_redis.kv


@pytest.mark.asyncio
async def test_single_user_lazy_client_cooldown_cleared_on_probe_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 6: In single-user (Core OSS) mode, cooldown written by a lazy-built client
    is cleared when probe_provider succeeds for that user.
    """
    monkeypatch.setenv("HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    fake_redis = _FakeRedis()

    from src.dalton.llm.client_identity import stamp_client_credential_metadata
    from src.dalton.llm import complete as complete_mod
    from src.utils.cache import redis_cache

    monkeypatch.setattr(
        redis_cache,
        "get_cache_client",
        create_autospec(redis_cache.get_cache_client, return_value=fake_redis),
    )

    core_user = "local-core-user-1"
    # Lazy-built client (via LLM.get_llm() -> stamp_client_credential_metadata(client))
    lazy_client = _StubClient(
        model_name="deepseek-flash",
        metadata={
            "manifest_model": "deepseek-flash",
            "pricing_provider": "deepseek",
            "billing_type": "byok",
        },
    )
    stamp_client_credential_metadata(lazy_client)
    assert "credential_owner_id" not in lazy_client.metadata

    # Cooldown written using the lazy client under core_user
    lazy_key = resilience_mod.quota_redis_key("deepseek-flash", lazy_client, user_id=core_user)
    assert lazy_key is not None
    assert f":{core_user}:" in lazy_key
    fake_redis.kv[lazy_key] = {"reason": "quota_exceeded"}

    # Explicit client built by probe_provider in single-user mode
    explicit_client = _StubClient(
        model_name="deepseek-flash",
        metadata={
            "manifest_model": "deepseek-flash",
            "pricing_provider": "deepseek",
            "billing_type": "byok",
            "credential_scope": "team",
            "credential_owner_id": core_user,
        },
    )
    monkeypatch.setattr(
        provider_status_mod,
        "ensure_provider_enabled",
        create_autospec(provider_status_mod.ensure_provider_enabled, return_value=None),
    )
    monkeypatch.setattr(
        provider_status_mod,
        "record_provider_event",
        create_autospec(provider_status_mod.record_provider_event, return_value=None),
    )
    monkeypatch.setattr(
        clients_mod,
        "resolve_model_client",
        create_autospec(
            clients_mod.resolve_model_client,
            return_value=SimpleNamespace(client=explicit_client),
        ),
    )

    async def _fake_probe_complete(**kwargs: Any):
        return SimpleNamespace(text="PONG", usage={}, cash_usd=0.0, notional_usd=0.0)

    monkeypatch.setattr(
        complete_mod,
        "dalton_complete",
        create_autospec(complete_mod.dalton_complete, side_effect=_fake_probe_complete),
    )

    res = await provider_status_mod.probe_provider(
        "deepseek", user_id=core_user, model="deepseek-flash"
    )
    assert res["ok"] is True
    assert lazy_key not in fake_redis.kv


# ---------------------------------------------------------------------------
# 5. Step 2b follow-ups
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_step2b_followups_subagent_native_local_discovery_claude_code_and_unlisted_fallback_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 5: subagent model_has_key, native_catalog valid_token, local discovery egress,
    system-account Claude Code stamping, and unlisted custom fallback OAuth 401 finalization.
    """
    _set_multi_user(monkeypatch, auth_mode="supabase")

    # 5a-1: SubagentContext.model_has_key recognizes Alice's personal key even when team has none
    _patch_byok_store(
        monkeypatch,
        {
            ALICE_ID: {"openai": {"api_key": "sk-alice", "base_url": None}},
            BOB_ID: {},
            TEAM_CREDENTIAL_OWNER_ID: {},
        },
    )
    monkeypatch.setattr(
        llm_mod,
        "platform_key_configured",
        create_autospec(llm_mod.platform_key_configured, return_value=False),
    )
    def _allow_all(*_a: Any, **_kw: Any) -> bool:
        return True

    alice_ctx = subagent_ctx_mod.SubagentContext(
        user_id=ALICE_ID,
        bases={},
        offered=(),
        model_pref={},
        is_byok=True,
        permits=_allow_all,
        search_provider="tavily",
        search_depth="fast",
        skills=frozenset(),
        connectors=(),
        brokerages_connected=False,
        oauth_accounts={},
    )
    bob_ctx = subagent_ctx_mod.SubagentContext(
        user_id=BOB_ID,
        bases={},
        offered=(),
        model_pref={},
        is_byok=True,
        permits=_allow_all,
        search_provider="tavily",
        search_depth="fast",
        skills=frozenset(),
        connectors=(),
        brokerages_connected=False,
        oauth_accounts={},
    )
    assert await alice_ctx.model_has_key("gpt-6.1-terra") is True
    assert await bob_ctx.model_has_key("gpt-6.1-terra") is False

    # 5a-2: native_catalog._resolve_provider_token uses actual owner (personal for Alice, team for Bob/company)
    now = datetime.now(timezone.utc)
    _patch_oauth_store(
        monkeypatch,
        {
            (ALICE_ID, "codex-oauth"): {
                "account_id": "acct-alice",
                "email": "alice@example.com",
                "plan_type": "pro",
                "expires_at": now + timedelta(hours=1),
                "needs_reauth_at": None,
                "last_error_code": None,
            },
            (TEAM_CREDENTIAL_OWNER_ID, "codex-oauth"): {
                "account_id": "acct-team",
                "email": "team@example.com",
                "plan_type": "pro",
                "expires_at": now + timedelta(hours=1),
                "needs_reauth_at": None,
                "last_error_code": None,
            },
        },
    )
    seen_native_owners: list[tuple[str, str | None]] = []

    async def _fake_valid_token(uid: str, provider: str) -> TokenSet:
        seen_native_owners.append((uid, pc_mod.active_oauth_owner_override()))
        return TokenSet(
            access_token=f"tok-{uid}",
            refresh_token="rt",
            expires_at=now + timedelta(hours=1),
            account_id=f"acct-{uid}",
            plan_type="pro",
        )

    monkeypatch.setattr(
        oauth_health_mod,
        "valid_token",
        create_autospec(oauth_health_mod.valid_token, side_effect=_fake_valid_token),
    )
    tok_alice = await native_catalog_mod._resolve_provider_token("codex-oauth", ALICE_ID)
    tok_company = await native_catalog_mod._resolve_provider_token(
        "codex-oauth", COMPANY_SYSTEM_USER_ID
    )
    assert tok_alice is not None and tok_alice["access_token"] == f"tok-{ALICE_ID}"
    assert tok_company is not None and tok_company["access_token"] == f"tok-{COMPANY_SYSTEM_USER_ID}"
    assert seen_native_owners == [
        (ALICE_ID, ALICE_ID),
        (COMPANY_SYSTEM_USER_ID, COMPANY_SYSTEM_USER_ID),
    ]

    # 5b: Local dynamic model discovery reads strictly personal endpoint and enforces personal egress scope
    seen_local_owner_args: list[str | None] = []
    seen_egress_scopes: list[str | None] = []

    async def _fake_key_and_url(uid: str, prov: str, *, owner_user_id: str | None = None):
        seen_local_owner_args.append(owner_user_id)
        return {"base_url": "http://127.0.0.1:11434/v1", "api_key": None}

    async def _fake_transport(url: str | None, *, user_id: str | None = None):
        seen_egress_scopes.append(pc_mod.resolve_egress_scope())
        raise HTTPException(status_code=400, detail="private address blocked under personal scope")

    monkeypatch.setattr(
        api_keys_app,
        "get_key_and_base_url_for_provider",
        create_autospec(api_keys_db.get_key_and_base_url_for_provider, side_effect=_fake_key_and_url),
    )
    monkeypatch.setattr(
        api_keys_app,
        "_user_endpoint_transport",
        create_autospec(api_keys_app._user_endpoint_transport, side_effect=_fake_transport),
    )
    with pytest.raises(HTTPException) as local_exc:
        await api_keys_app.list_provider_models("ollama", ALICE_ID)
    assert local_exc.value.status_code == 400
    assert seen_local_owner_args == [ALICE_ID]
    assert seen_egress_scopes == ["personal"]

    # 5c: Company system user calling Claude Code stamps credential_scope="team"; human stamps "personal"
    from src.server.services.llm import user_models

    monkeypatch.setattr(
        user_models,
        "classify_model",
        create_autospec(
            user_models.classify_model,
            return_value=(user_models.ModelSource.SYSTEM, {"provider": "claude-code"}),
        ),
    )
    def _make_stub_llm(model: str, **_kw: Any) -> _StubClient:
        return _StubClient(model_name=model)

    monkeypatch.setattr(
        llm_mod,
        "create_llm",
        create_autospec(
            llm_mod.create_llm,
            side_effect=_make_stub_llm,
        ),
    )
    monkeypatch.setattr(
        clients_mod,
        "is_claude_code_model",
        create_autospec(clients_mod.is_claude_code_model, return_value=True),
    )
    cc_sys = await clients_mod.resolve_model_client(
        COMPANY_SYSTEM_USER_ID, "claude-code-sonnet", is_byok=False, policy=Policy()
    )
    cc_human = await clients_mod.resolve_model_client(
        ALICE_ID, "claude-code-sonnet", is_byok=False, policy=Policy()
    )
    assert cc_sys.client.metadata["credential_scope"] == "team"
    assert cc_human.client.metadata["credential_scope"] == "personal"

    # 5d: Unlisted custom-named OAuth fallback model 401 finalization resolves BOTH provider & owner
    from src.server.services.runs.executor import LocalRunExecutor

    expired_calls: list[tuple[str, str, str | None]] = []

    async def _fake_expire(
        uid: str, provider: str, *, owner_user_id: str | None = None
    ) -> bool:
        expired_calls.append((uid, provider, owner_user_id))
        return True

    monkeypatch.setattr(
        oauth_health_mod,
        "expire_oauth_access_token",
        create_autospec(oauth_tokens_db.expire_oauth_access_token, side_effect=_fake_expire),
    )
    primary_client = _StubClient(
        model_name="gpt-5.4",
        metadata={"manifest_model": "gpt-5.4", "pricing_provider": "openai"},
    )
    unlisted_fb_client = _StubClient(
        model_name="my-unlisted-custom-codex-fb",
        metadata={
            "manifest_model": "my-unlisted-custom-codex-fb",
            "pricing_provider": "codex-oauth",
            "credential_scope": "personal",
            "credential_owner_id": ALICE_ID,
        },
    )

    def _record() -> SimpleNamespace:
        return SimpleNamespace(
            model_fallbacks=[
                {
                    "props": {
                        "from_model": "my-unlisted-custom-codex-fb",
                        "status_code": 401,
                        "error": "Unauthorized",
                    }
                }
            ]
        )

    handler = SimpleNamespace(
        agent_config=SimpleNamespace(
            llm_client=primary_client,
            fallback_llm_clients=[unlisted_fb_client],
            subsidiary_llm_clients={},
        ),
        record=_record,
    )
    await LocalRunExecutor._note_credential_refusal(handler, ALICE_ID, None)
    assert expired_calls == [(ALICE_ID, "codex-oauth", ALICE_ID)]

    # 5e: flagged_oauth_connection returns personal row when present; otherwise falls back to team
    seen_flagged_owners: list[str] = []

    async def _fake_flagged_fetch(uid: str) -> dict[str, Any] | None:
        seen_flagged_owners.append(uid)
        if uid == TEAM_CREDENTIAL_OWNER_ID:
            return {"provider": "codex-oauth", "last_error_code": "invalid_grant"}
        return None

    fetch_mock = create_autospec(oauth_tokens_db.flagged_oauth_connection, side_effect=_fake_flagged_fetch)
    # Personal row present -> returns personal without querying team
    personal_row = {"provider": "claude-oauth", "last_error_code": "token_revoked"}
    assert await pc_mod.fallback_flagged_oauth_connection(personal_row, ALICE_ID, fetch_mock) == personal_row
    assert seen_flagged_owners == []
    # Personal row absent -> falls back to team owner once
    assert await pc_mod.fallback_flagged_oauth_connection(None, ALICE_ID, fetch_mock) == {
        "provider": "codex-oauth",
        "last_error_code": "invalid_grant",
    }
    assert seen_flagged_owners == [TEAM_CREDENTIAL_OWNER_ID]
    # Team owner with no row -> stops (no recursion)
    seen_flagged_owners.clear()
    assert await pc_mod.fallback_flagged_oauth_connection(None, TEAM_CREDENTIAL_OWNER_ID, fetch_mock) is None
    assert seen_flagged_owners == []


@pytest.mark.asyncio
async def test_probe_provider_rejects_mismatched_model_and_unknown_or_glob_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Item 1: probe_provider returns HTTP 400 and never probes or clears cooldowns when
    provider is unknown/contains glob wildcards or explicit model_key belongs to another provider.
    """
    _set_multi_user(monkeypatch, auth_mode="supabase")
    fake_redis = _FakeRedis()
    from src.utils.cache import redis_cache

    monkeypatch.setattr(
        redis_cache,
        "get_cache_client",
        create_autospec(redis_cache.get_cache_client, return_value=fake_redis),
    )
    team_xai_key = resilience_mod.build_quota_cooldown_key(
        model_name="grok-4.7",
        provider="xai",
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
    )
    team_ds_key = resilience_mod.build_quota_cooldown_key(
        model_name="deepseek-flash",
        provider="deepseek",
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
    )
    assert team_xai_key is not None and team_ds_key is not None
    fake_redis.kv[team_xai_key] = {"reason": "quota_exceeded"}
    fake_redis.kv[team_ds_key] = {"reason": "quota_exceeded"}

    resolve_spy = create_autospec(
        clients_mod.resolve_model_client,
        side_effect=AssertionError("probe_provider must reject invalid input before resolving client"),
    )
    monkeypatch.setattr(clients_mod, "resolve_model_client", resolve_spy)

    # 1. Explicit model_key from another provider -> 400
    with pytest.raises(HTTPException) as mismatch_exc:
        await provider_status_mod.probe_provider(
            "deepseek", user_id=ALICE_ID, model_key="grok-4.7"
        )
    assert mismatch_exc.value.status_code == 400

    # 2. Unknown provider / glob characters -> 400
    for bad_provider in ("*", "antigravity-*", "xai?", "xai[0]", "unknown-provider-xyz"):
        with pytest.raises(HTTPException) as bad_exc:
            await provider_status_mod.probe_provider(bad_provider, user_id=ALICE_ID)
        assert bad_exc.value.status_code == 400

    resolve_spy.assert_not_awaited()
    assert team_xai_key in fake_redis.kv
    assert team_ds_key in fake_redis.kv


@pytest.mark.asyncio
async def test_capacity_cooldown_writer_and_clearer_share_prefix_and_owner_resolver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Item 2: capacity writer & clearer share capacity_unavailable_redis_prefix and resolve_cooldown_cred_user."""
    _set_multi_user(monkeypatch, auth_mode="supabase")
    prefix = cred_health_mod.capacity_unavailable_redis_prefix(TEAM_CREDENTIAL_OWNER_ID, "antigravity-oauth")
    cap_key = cred_health_mod.capacity_unavailable_redis_key(
        cred_user_id=TEAM_CREDENTIAL_OWNER_ID,
        provider="antigravity-oauth",
        model_name="gemini-4-carbon-medium-oauth",
        credential_id="cred-1",
    )
    patterns = resilience_mod.provider_cooldown_key_patterns(
        owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
        provider="antigravity-oauth",
    )
    assert cap_key is not None
    assert cap_key.startswith(f"{prefix}:")
    assert f"{prefix}:*" in patterns
    assert fnmatch.fnmatchcase(cap_key, f"{prefix}:*")
    assert cred_health_mod.resolve_cooldown_cred_user(owner_user_id=ALICE_ID) == ALICE_ID
    assert cred_health_mod.resolve_cooldown_cred_user(user_id="platform") == "platform"


@pytest.mark.asyncio
async def test_subagent_bound_to_personal_custom_provider_without_key_reports_model_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Item 3: A member binding a subagent to a personal custom provider whose key was
    deleted must see ``model_unavailable`` on the subagent panel (never falsely True).
    """
    from src.server.services.subagents.view import build_views
    from tests.unit.server.services.subagents._fakes import World

    _set_multi_user(monkeypatch, auth_mode="supabase")
    slug = "my-personal-gw"
    alice_pref = {
        "custom_providers": [{"name": slug, "parent_provider": "openai"}],
    }
    # Team has an openai key, Alice deleted her personal my-personal-gw key!
    _patch_byok_store(
        monkeypatch,
        {
            ALICE_ID: {},
            TEAM_CREDENTIAL_OWNER_ID: {"openai": {"api_key": "sk-team-openai", "base_url": None}},
        },
    )

    def _allow_all(*_a: Any, **_kw: Any) -> bool:
        return True

    world = World()
    world.override("research", model=slug)
    ctx_no_key = subagent_ctx_mod.SubagentContext(
        user_id=ALICE_ID,
        bases=dict(world.bases),
        offered=tuple(world.offered),
        model_pref=alice_pref,
        is_byok=True,
        permits=_allow_all,
        search_provider="tavily",
        search_depth="fast",
        skills=frozenset(),
        connectors=(),
        brokerages_connected=False,
        oauth_accounts={},
    )
    views_no_key = await build_views(ctx_no_key, list(world.rows.values()))
    research_no_key = next(v for v in views_no_key if v["name"] == "research")
    assert {"code": "model_unavailable", "detail": slug} in research_no_key["problems"]

    # Once Alice adds back her personal key for my-personal-gw, model_unavailable clears
    _patch_byok_store(
        monkeypatch,
        {
            ALICE_ID: {slug: {"api_key": "sk-alice-gw", "base_url": "https://gw.example.com/v1"}},
            TEAM_CREDENTIAL_OWNER_ID: {"openai": {"api_key": "sk-team-openai", "base_url": None}},
        },
    )
    ctx_with_key = subagent_ctx_mod.SubagentContext(
        user_id=ALICE_ID,
        bases=dict(world.bases),
        offered=tuple(world.offered),
        model_pref=alice_pref,
        is_byok=True,
        permits=_allow_all,
        search_provider="tavily",
        search_depth="fast",
        skills=frozenset(),
        connectors=(),
        brokerages_connected=False,
        oauth_accounts={},
    )
    views_with_key = await build_views(ctx_with_key, list(world.rows.values()))
    research_with_key = next(v for v in views_with_key if v["name"] == "research")
    assert {"code": "model_unavailable", "detail": slug} not in research_with_key["problems"]
