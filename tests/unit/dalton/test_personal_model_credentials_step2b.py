"""Unit tests for Lane 686 Step 2b: per-call credential ownership, dual-key BYOK cache,
per-owner model-list cache, egress scope isolation, and OAuth refresh/provider cache isolation.

All test doubles use ``create_autospec`` (no signature-swallowing mocks).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import pytest
from fastapi import HTTPException

import src.dalton.llm.egress_policy as egress_policy_mod
import src.dalton.llm.oauth_refresh as oauth_refresh_mod
import src.dalton.llm.providers.antigravity.oauth as agy_oauth_mod
import src.dalton.llm.providers.muse.oauth as muse_oauth_mod
import src.dalton.llm.providers.xai_grok.oauth as xai_oauth_mod
import src.dalton.personal_credentials as pc_mod
import src.llms.llm as llm_mod
import src.server.database.api_keys as api_keys_db
import src.server.database.oauth_tokens as oauth_tokens_db
import src.server.services.account as account_svc
import src.server.services.llm.clients as clients_mod
import src.server.services.llm.custom_catalog as custom_catalog_mod
import src.server.services.llm.egress as egress_mod
import src.server.services.llm.payers as payers_mod
import src.server.services.llm.provider_models.service as pm_service
import src.server.services.llm.task_model as task_model_mod
import src.server.services.llm.user_models as user_models_mod
import src.server.services.oauth_health as oauth_health_mod
from src.dalton.credentials import TEAM_CREDENTIAL_OWNER_ID
from src.server.services.oauth_protocol import TokenSet
from src.server.services.policy import Policy

ALICE_ID = "11111111-1111-4111-8111-111111111111"
BOB_ID = "22222222-2222-4222-8222-222222222222"


def _set_multi_user(monkeypatch: pytest.MonkeyPatch, *, auth_mode: str = "local") -> None:
    monkeypatch.setenv("HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", auth_mode)
    monkeypatch.setenv("DALTON_CAPABILITY_NATIVE_OAUTH_SYNC", "true")
    monkeypatch.delenv("DALTON_OPERATOR_LLM_ENDPOINTS", raising=False)


class _StubClient:
    """Minimal chat-client stand-in preserving ``metadata`` and ``model_copy``."""

    def __init__(self, *, model_name: str, api_key: str | None = None, base_url: str | None = None, egress_transport: Any = None):
        self.model_name = model_name
        self.api_key = api_key
        self.base_url = base_url
        self.egress_transport = egress_transport
        self.metadata: dict[str, Any] = {}
        self.profile: dict[str, Any] = {}

    def model_copy(self) -> "_StubClient":
        copy = _StubClient(
            model_name=self.model_name,
            api_key=self.api_key,
            base_url=self.base_url,
            egress_transport=self.egress_transport,
        )
        copy.metadata = dict(self.metadata)
        return copy


class _FakeRedis:
    """Minimal in-memory Redis client for lock & hash cache assertions."""

    def __init__(self) -> None:
        self.enabled = True
        self.client = self
        self.kv: dict[str, Any] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.locks_acquired: list[str] = []
        self.locks_released: list[str] = []

    async def acquire_lock(self, key: str, token: str, ttl_ms: int) -> bool:
        self.locks_acquired.append(key)
        return True

    async def release_lock(self, key: str, token: str) -> None:
        self.locks_released.append(key)

    async def get(self, key: str) -> Any:
        return self.kv.get(key)

    async def set(self, key: str, value: Any, *, ex: int | None = None) -> None:
        self.kv[key] = value

    async def delete(self, *keys: str) -> None:
        for k in keys:
            self.kv.pop(k, None)
            self.hashes.pop(k, None)

    async def hget(self, key: str, field: str) -> str | None:
        return self.hashes.get(key, {}).get(field)

    async def hset(self, key: str, field: str, value: str) -> None:
        self.hashes.setdefault(key, {})[field] = value

    async def expire(self, key: str, ttl: int) -> None:
        return None


def _patch_byok_store(
    monkeypatch: pytest.MonkeyPatch,
    keys_by_owner: dict[str, dict[str, dict[str, Any]]],
) -> None:
    async def _batch(
        user_id: str,
        providers: list[str],
        *,
        owner_user_id: str | None = None,
        conn: Any = None,
    ) -> dict[str, dict[str, Any]]:
        owner = owner_user_id if owner_user_id is not None else TEAM_CREDENTIAL_OWNER_ID
        bucket = keys_by_owner.get(owner, {})
        return {p: dict(bucket[p]) for p in providers if p in bucket}

    async def _one(
        user_id: str,
        provider: str,
        *,
        owner_user_id: str | None = None,
        conn: Any = None,
    ) -> dict[str, Any] | None:
        owner = owner_user_id if owner_user_id is not None else TEAM_CREDENTIAL_OWNER_ID
        row = keys_by_owner.get(owner, {}).get(provider)
        return dict(row) if row is not None else None

    batch_mock = create_autospec(api_keys_db.get_byok_configs_for_providers, side_effect=_batch)
    one_mock = create_autospec(api_keys_db.get_byok_config_for_provider, side_effect=_one)
    monkeypatch.setattr(api_keys_db, "get_byok_configs_for_providers", batch_mock)
    monkeypatch.setattr(api_keys_db, "get_byok_config_for_provider", one_mock)
    monkeypatch.setattr(pc_mod, "get_byok_configs_for_providers", batch_mock)


def _patch_llm_factories(monkeypatch: pytest.MonkeyPatch) -> None:
    def _create_llm(model: str, api_key: str | None = None, base_url: Any = None, **kwargs: Any) -> _StubClient:
        return _StubClient(
            model_name=model,
            api_key=api_key,
            base_url=None if base_url is llm_mod._UNSET else base_url,
            egress_transport=kwargs.get("egress_transport"),
        )

    def _create_custom(custom_entry: dict[str, Any], api_key: str | None = None, base_url: str | None = None, **kwargs: Any) -> _StubClient:
        return _StubClient(
            model_name=str(custom_entry.get("name") or custom_entry.get("model_id") or ""),
            api_key=api_key,
            base_url=base_url,
            egress_transport=kwargs.get("egress_transport"),
        )

    monkeypatch.setattr(llm_mod, "create_llm", create_autospec(llm_mod.create_llm, side_effect=_create_llm))
    monkeypatch.setattr(
        llm_mod,
        "create_llm_from_custom",
        create_autospec(llm_mod.create_llm_from_custom, side_effect=_create_custom),
    )


# ---------------------------------------------------------------------------
# 1. Shared workspace: Alice & Bob each get their own credentials + metadata
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shared_workspace_alice_and_bob_use_own_or_team_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_multi_user(monkeypatch, auth_mode="supabase")
    _patch_llm_factories(monkeypatch)
    _patch_byok_store(
        monkeypatch,
        {
            ALICE_ID: {"openai": {"api_key": "sk-alice-openai", "base_url": None}},
            BOB_ID: {},
            TEAM_CREDENTIAL_OWNER_ID: {"openai": {"api_key": "sk-team-openai", "base_url": None}},
        },
    )
    monkeypatch.setattr(
        clients_mod,
        "require_policy",
        create_autospec(account_svc.require_policy, return_value=Policy()),
    )
    monkeypatch.setattr(
        egress_policy_mod,
        "check_core_endpoint_refusal",
        create_autospec(egress_policy_mod.check_core_endpoint_refusal, return_value=(None, "public")),
    )

    alice_cache = await clients_mod._prefetch_byok_cache(
        ALICE_ID, SimpleNamespace(llm=SimpleNamespace(fallback=[])), "gpt-6.1-terra", {}, []
    )
    bob_cache = await clients_mod._prefetch_byok_cache(
        BOB_ID, SimpleNamespace(llm=SimpleNamespace(fallback=[])), "gpt-6.1-terra", {}, []
    )
    assert isinstance(alice_cache, dict)
    assert isinstance(bob_cache, dict)
    assert alice_cache["openai"]["api_key"] == "sk-alice-openai"
    assert bob_cache["openai"]["api_key"] == "sk-team-openai"

    alice_rc = await clients_mod.resolve_model_client(
        ALICE_ID, "gpt-6.1-terra", is_byok=True, _pref_cache={}, _byok_cache=alice_cache
    )
    bob_rc = await clients_mod.resolve_model_client(
        BOB_ID, "gpt-6.1-terra", is_byok=True, _pref_cache={}, _byok_cache=bob_cache
    )

    assert alice_rc.client.api_key == "sk-alice-openai"
    assert alice_rc.client.metadata["credential_scope"] == "personal"
    assert alice_rc.client.metadata["credential_owner_id"] == ALICE_ID

    assert bob_rc.client.api_key == "sk-team-openai"
    assert bob_rc.client.metadata["credential_scope"] == "team"
    assert bob_rc.client.metadata["credential_owner_id"] == TEAM_CREDENTIAL_OWNER_ID


# ---------------------------------------------------------------------------
# 2. Personal-first when valid, team-fallback on absence / needs_reauth + payers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oauth_personal_first_and_team_fallback_on_needs_reauth_and_payers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_multi_user(monkeypatch, auth_mode="supabase")
    _patch_llm_factories(monkeypatch)
    monkeypatch.setattr(
        clients_mod,
        "require_policy",
        create_autospec(account_svc.require_policy, return_value=Policy()),
    )

    now = datetime.now(timezone.utc)
    oauth_rows: dict[tuple[str, str], dict[str, Any]] = {
        (ALICE_ID, "codex-oauth"): {
            "account_id": "acct-alice",
            "email": "alice@example.com",
            "plan_type": "pro",
            "needs_reauth_at": None,
        },
        (TEAM_CREDENTIAL_OWNER_ID, "codex-oauth"): {
            "account_id": "acct-team",
            "email": "team@example.com",
            "plan_type": "pro",
            "needs_reauth_at": None,
        },
        (BOB_ID, "codex-oauth"): {
            "account_id": "acct-bob-expired",
            "email": "bob@example.com",
            "plan_type": "pro",
            "needs_reauth_at": now,
        },
    }

    async def _get_conn(
        uid: str,
        provider: str,
        *,
        owner_user_id: str | None = None,
        conn: Any = None,
    ) -> dict[str, Any] | None:
        owner = owner_user_id if owner_user_id is not None else TEAM_CREDENTIAL_OWNER_ID
        row = oauth_rows.get((owner, provider))
        return dict(row) if row is not None else None

    seen_valid_owners: list[tuple[str, str | None]] = []

    async def _valid_tok(user_id: str, provider: str, *, lasts: Any = None) -> TokenSet | None:
        override = pc_mod.active_oauth_owner_override()
        seen_valid_owners.append((user_id, override))
        owner = override or user_id
        row = oauth_rows.get((owner, provider))
        if not row or row.get("needs_reauth_at"):
            return None
        return TokenSet(
            access_token=f"tok-{owner}",
            refresh_token=f"ref-{owner}",
            expires_at=now + timedelta(hours=1),
            account_id=row["account_id"],
            email=row["email"],
            plan_type=row["plan_type"],
        )

    monkeypatch.setattr(
        pc_mod,
        "get_oauth_connection",
        create_autospec(oauth_tokens_db.get_oauth_connection, side_effect=_get_conn),
    )
    monkeypatch.setattr(
        muse_oauth_mod,
        "get_oauth_tokens",
        create_autospec(oauth_tokens_db.get_oauth_tokens, return_value=None),
    )
    monkeypatch.setattr(
        oauth_health_mod,
        "valid_token",
        create_autospec(oauth_health_mod.valid_token, side_effect=_valid_tok),
    )

    alice_rc = await clients_mod.resolve_model_client(
        ALICE_ID, "gpt-6.1-terra-oauth", is_byok=True, _pref_cache={}
    )
    bob_rc = await clients_mod.resolve_model_client(
        BOB_ID, "gpt-6.1-terra-oauth", is_byok=True, _pref_cache={}
    )

    assert alice_rc.client.api_key == f"tok-{ALICE_ID}"
    assert alice_rc.client.metadata["credential_scope"] == "personal"
    assert alice_rc.client.metadata["credential_owner_id"] == ALICE_ID
    assert oauth_refresh_mod.oauth_rebuild_spec(alice_rc.client).credential_owner_id == ALICE_ID

    # Bob's personal row is flagged needs_reauth -> falls back to team subscription
    assert bob_rc.client.api_key == f"tok-{TEAM_CREDENTIAL_OWNER_ID}"
    assert bob_rc.client.metadata["credential_scope"] == "team"
    assert bob_rc.client.metadata["credential_owner_id"] == TEAM_CREDENTIAL_OWNER_ID
    assert seen_valid_owners == [
        (ALICE_ID, ALICE_ID),
        (TEAM_CREDENTIAL_OWNER_ID, TEAM_CREDENTIAL_OWNER_ID),
    ]

    # Verify payers.model_payers attaches credential_scope matching personal vs team
    _patch_byok_store(
        monkeypatch,
        {
            ALICE_ID: {"openai": {"api_key": "sk-alice", "base_url": None}},
            TEAM_CREDENTIAL_OWNER_ID: {"anthropic": {"api_key": "sk-team-anth", "base_url": None}},
        },
    )
    monkeypatch.setattr(
        payers_mod.user_models,
        "get_model_preference",
        create_autospec(user_models_mod.get_model_preference, return_value={}),
    )
    monkeypatch.setattr(
        payers_mod,
        "own_access",
        create_autospec(
            payers_mod.own_access,
            return_value=SimpleNamespace(policy=Policy(), api_keys=True),
        ),
    )
    monkeypatch.setattr(
        payers_mod,
        "get_oauth_connection",
        create_autospec(oauth_tokens_db.get_oauth_connection, side_effect=_get_conn),
    )
    monkeypatch.setattr(
        payers_mod,
        "get_byok_configs_for_providers",
        api_keys_db.get_byok_configs_for_providers,
    )
    monkeypatch.setattr(
        payers_mod,
        "_claude_code",
        create_autospec(payers_mod._claude_code, return_value=(False, None)),
    )

    alice_payers = {row.name: row for row in await payers_mod.model_payers(ALICE_ID)}
    assert alice_payers["gpt-6.1-terra"].credential_scope == "personal"
    assert alice_payers["gpt-6.1-terra-oauth"].credential_scope == "personal"
    assert alice_payers["claude-sonnet-5-5"].credential_scope == "team"


# ---------------------------------------------------------------------------
# 3. Subagent, compaction, fetch, dynamic Task & fallback resolve independently
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_main_roles_fallbacks_and_dynamic_task_resolve_ownership_independently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_multi_user(monkeypatch, auth_mode="supabase")
    _patch_llm_factories(monkeypatch)
    _patch_byok_store(
        monkeypatch,
        {
            ALICE_ID: {"openai": {"api_key": "sk-alice-openai", "base_url": None}},
            TEAM_CREDENTIAL_OWNER_ID: {
                "openai": {"api_key": "sk-team-openai", "base_url": None},
                "anthropic": {"api_key": "sk-team-anth", "base_url": None},
            },
        },
    )
    monkeypatch.setattr(
        clients_mod,
        "require_policy",
        create_autospec(account_svc.require_policy, return_value=Policy()),
    )
    monkeypatch.setattr(
        egress_policy_mod,
        "check_core_endpoint_refusal",
        create_autospec(egress_policy_mod.check_core_endpoint_refusal, return_value=(None, "public")),
    )

    def _no_fallbacks(_model: str) -> list[str]:
        return []

    config = SimpleNamespace(
        llm=SimpleNamespace(
            compaction_name="claude-sonnet-5-5",
            fetch_name="claude-sonnet-5-5",
            fallback=["gpt-6.1-terra", "claude-sonnet-5-5"],
            fallbacks_for=create_autospec(_no_fallbacks, return_value=[]),
        ),
        compaction=SimpleNamespace(profile="default"),
        prompt_guidance=None,
        role_prompt_guidance={},
        subsidiary_llm_clients={},
        fallback_llm_clients=[],
        fallback_llm_names=[],
        credential_source=None,
        credential_payer=None,
        llm_client=None,
        cache_key=None,
        claude_code=None,
        claude_code_admitted=None,
        claude_code_pins={},
        turn_cli_available=False,
        subagents=SimpleNamespace(resolved=SimpleNamespace(definitions={})),
        role_base_client=lambda: None,
    )
    subagent_roles = [clients_mod.LLMRole("subagent:researcher", "claude-sonnet-5-5", own_client=True)]

    await clients_mod.resolve_clients(
        config,
        ALICE_ID,
        "gpt-6.1-terra",
        {},
        subagent_roles,
        is_byok=True,
        thread_id="thread-1",
        reasoning_effort=None,
        fast_mode=None,
        user_defined=False,
        policy=Policy(),
    )

    # Main model -> Alice's personal OpenAI key
    assert config.llm_client.api_key == "sk-alice-openai"
    assert config.llm_client.metadata["credential_scope"] == "personal"
    assert config.llm_client.metadata["credential_owner_id"] == ALICE_ID

    # Compaction, fetch, static subagent -> team's Anthropic key
    for role_key in ("compaction", "fetch", "subagent:researcher"):
        rc_client = config.subsidiary_llm_clients[role_key]
        assert rc_client.api_key == "sk-team-anth"
        assert rc_client.metadata["credential_scope"] == "team"
        assert rc_client.metadata["credential_owner_id"] == TEAM_CREDENTIAL_OWNER_ID

    # Fallback chain: fallback 0 personal OpenAI, fallback 1 team Anthropic
    assert config.fallback_llm_names == ["gpt-6.1-terra", "claude-sonnet-5-5"]
    assert config.fallback_llm_clients[0].metadata["credential_scope"] == "personal"
    assert config.fallback_llm_clients[0].api_key == "sk-alice-openai"
    assert config.fallback_llm_clients[1].metadata["credential_scope"] == "team"
    assert config.fallback_llm_clients[1].api_key == "sk-team-anth"

    # Dynamic TaskModelGate resolves each requested model independently
    gate = task_model_mod.TaskModelGate(
        user_id=ALICE_ID,
        workspace_id="ws-1",
        config=config,
        is_byok=True,
        thread_id="thread-1",
        model_pref={},
        permits=None,
        turn_model="gpt-6.1-terra",
        plan_exempt=frozenset(),
        policy=Policy(),
    )
    dyn_personal = await gate.resolve(SimpleNamespace(model="gpt-6.2-sol", effort=None), "researcher")
    dyn_team = await gate.resolve(SimpleNamespace(model="claude-sonnet-5-5", effort=None), "researcher")
    assert dyn_personal.client is not None
    assert dyn_personal.client.metadata["credential_scope"] == "personal"
    assert dyn_personal.client.metadata["credential_owner_id"] == ALICE_ID
    assert dyn_team.client is not None
    assert dyn_team.client.metadata["credential_scope"] == "team"
    assert dyn_team.client.metadata["credential_owner_id"] == TEAM_CREDENTIAL_OWNER_ID


# ---------------------------------------------------------------------------
# 4. Egress scope isolation: personal private endpoint refused 400 / endpoint_refused;
#    team allowlisted / saved private endpoint still works
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_personal_private_endpoint_refused_on_call_and_model_list_while_team_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_multi_user(monkeypatch, auth_mode="local")
    private_url = "http://127.0.0.1:8099/v1"
    monkeypatch.setenv("DALTON_OPERATOR_LLM_ENDPOINTS", private_url)
    _patch_llm_factories(monkeypatch)
    monkeypatch.setattr(
        clients_mod,
        "require_policy",
        create_autospec(account_svc.require_policy, return_value=Policy()),
    )
    saved_team_map = {egress_policy_mod.canonical_url_key(private_url): "private"}
    monkeypatch.setattr(
        egress_policy_mod,
        "get_saved_team_endpoints",
        create_autospec(egress_policy_mod.get_saved_team_endpoints, return_value=saved_team_map),
    )

    # Personal custom provider vs team key pointing at the exact same private URL
    alice_pref = {
        "custom_providers": [{"name": "alice-priv", "parent_provider": "openai"}],
        "custom_models": [{"name": "alice-local-m", "model_id": "m1", "provider": "alice-priv"}],
    }
    _patch_byok_store(
        monkeypatch,
        {
            ALICE_ID: {
                "alice-priv": {"api_key": "sk-alice-priv", "base_url": private_url},
                "openai": {"api_key": "sk-alice-priv-oai", "base_url": private_url},
            },
            BOB_ID: {},
            TEAM_CREDENTIAL_OWNER_ID: {
                "openai": {"api_key": "sk-team-priv-oai", "base_url": private_url},
            },
        },
    )

    # (a) Formal call on Alice's personal custom provider with private URL -> HTTP 400
    with pytest.raises(HTTPException) as exc_call:
        await clients_mod.resolve_byok_llm_client(
            ALICE_ID,
            "alice-local-m",
            is_byok=True,
            _pref_cache=alice_pref,
        )
    assert exc_call.value.status_code == 400

    # (b) Formal call on Bob (falls back to TEAM saved private URL) -> SUCCEEDS
    bob_client = await clients_mod.resolve_byok_llm_client(
        BOB_ID,
        "gpt-6.1-terra",
        is_byok=True,
        _pref_cache={},
    )
    assert bob_client is not None
    assert bob_client.api_key == "sk-team-priv-oai"
    assert bob_client.metadata["credential_scope"] == "team"

    # (c) Saved-key available_models for Alice's personal key with private URL -> HTTP 400 (no fetch, no 200 fallback)
    fake_redis = _FakeRedis()
    monkeypatch.setattr(pm_service, "_redis", create_autospec(pm_service._redis, return_value=fake_redis))
    mock_fetch_list = create_autospec(pm_service.fetch_list, return_value={"data": [{"id": "gpt-6.1-terra"}]})
    monkeypatch.setattr(pm_service, "fetch_list", mock_fetch_list)

    with pytest.raises(HTTPException) as exc_list:
        await pm_service.available_models(ALICE_ID, "openai", refresh=True)
    assert exc_list.value.status_code == 400
    assert exc_list.value.detail["code"] == pm_service.ENDPOINT_REFUSED
    mock_fetch_list.assert_not_awaited()

    # (d) Saved-key available_models for Bob (team credential with saved private URL) -> SUCCEEDS & caches under team owner
    bob_models = await pm_service.available_models(BOB_ID, "openai", refresh=True)
    assert bob_models["status"] == "ok"
    mock_fetch_list.assert_awaited_once()
    assert pm_service.available_models_key(TEAM_CREDENTIAL_OWNER_ID) in fake_redis.hashes
    assert pm_service.available_models_key(ALICE_ID) != pm_service.available_models_key(TEAM_CREDENTIAL_OWNER_ID)

    # (e) custom_catalog.refuse_custom_model_endpoints blocks private URL on Alice's personal custom provider with 400
    with pytest.raises(HTTPException) as exc_save:
        await custom_catalog_mod.refuse_custom_model_endpoints(
            [
                {
                    "name": "alice-param-priv",
                    "model_id": "m1",
                    "provider": "alice-priv",
                    "parameters": {"base_url": private_url},
                }
            ],
            user_id=ALICE_ID,
            custom_providers=alice_pref["custom_providers"],
        )
    assert exc_save.value.status_code == 400


@pytest.mark.asyncio
async def test_personal_policy_transport_stays_public_after_egress_context_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Connect-time IP policy on a built personal transport stays 'public' even outside egress_scope_context."""
    _set_multi_user(monkeypatch, auth_mode="local")
    private_url = "http://127.0.0.1:8099/v1"
    monkeypatch.setenv("DALTON_OPERATOR_LLM_ENDPOINTS", private_url)

    with pc_mod.egress_scope_context("personal"):
        factory = egress_mod.core_sdk_transport_factory(
            {egress_policy_mod.canonical_url_key(private_url): "private"},
        )
    transport = factory("openai")

    # Outside egress_scope_context (default would be "team"), transport must still pick "public".
    assert pc_mod.resolve_egress_scope() == "team"
    assert transport._credential_scope == "personal"
    assert (
        egress_policy_mod.ip_policy_for_request_url(
            private_url,
            saved_team_endpoints=transport._saved_team_endpoints,
            credential_scope=transport._credential_scope,
        )
        == "public"
    )


# ---------------------------------------------------------------------------
# 5. OAuth refresh lock, 401 rebuild expiry & provider cache keys isolated per owner
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oauth_refresh_lock_rebuild_and_provider_caches_isolated_by_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.config import encryption as encryption_mod
    from src.dalton.database import muse_tokens as muse_tokens_db
    from src.server.database import pool as db_pool
    from src.utils.cache import redis_cache as redis_cache_mod

    _set_multi_user(monkeypatch, auth_mode="supabase")
    fake_redis = _FakeRedis()
    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=fake_redis),
    )

    # (a) Refresh lock key & DB row isolation in oauth_health.valid_token
    now = datetime.now(timezone.utc)
    stored_rows: dict[tuple[str, str], dict[str, Any]] = {
        (ALICE_ID, "codex-oauth"): {
            "access_token": "old-alice",
            "refresh_token": "ref-alice",
            "account_id": "acct-alice",
            "email": "alice@example.com",
            "plan_type": "pro",
            "expires_at": now - timedelta(minutes=1),
            "needs_reauth_at": None,
            "last_error_code": None,
        },
        (TEAM_CREDENTIAL_OWNER_ID, "codex-oauth"): {
            "access_token": "old-team",
            "refresh_token": "ref-team",
            "account_id": "acct-team",
            "email": "team@example.com",
            "plan_type": "pro",
            "expires_at": now - timedelta(minutes=1),
            "needs_reauth_at": None,
            "last_error_code": None,
        },
    }
    replaced_owners: list[str] = []

    async def _get_tokens(
        uid: str,
        provider: str,
        *,
        conn: Any = None,
        owner_user_id: str | None = None,
    ) -> dict[str, Any] | None:
        owner = oauth_tokens_db._oauth_owner_id(uid, owner_user_id)
        row = stored_rows.get((owner, provider))
        return dict(row) if row is not None else None

    async def _replace_tokens(
        uid: str,
        provider: str,
        *,
        spent_refresh_token: str,
        access_token: str,
        refresh_token: str,
        account_id: str,
        email: str | None,
        plan_type: str | None,
        expires_at: datetime | None,
        owner_user_id: str | None = None,
    ) -> bool:
        owner = oauth_tokens_db._oauth_owner_id(uid, owner_user_id)
        replaced_owners.append(owner)
        stored_rows[(owner, provider)]["access_token"] = access_token
        stored_rows[(owner, provider)]["refresh_token"] = refresh_token
        stored_rows[(owner, provider)]["expires_at"] = expires_at
        return True

    async def _fake_refresh(refresh_token: str) -> TokenSet:
        return TokenSet(
            access_token=f"fresh-for-{refresh_token}",
            refresh_token=f"new-{refresh_token}",
            expires_at=now + timedelta(hours=2),
            account_id="",
        )

    monkeypatch.setattr(
        oauth_health_mod,
        "get_oauth_tokens",
        create_autospec(oauth_tokens_db.get_oauth_tokens, side_effect=_get_tokens),
    )
    monkeypatch.setattr(
        oauth_health_mod,
        "replace_refreshed_tokens",
        create_autospec(oauth_tokens_db.replace_refreshed_tokens, side_effect=_replace_tokens),
    )
    orig_codex = oauth_health_mod.SUBSCRIPTIONS["codex-oauth"]
    monkeypatch.setattr(
        oauth_health_mod,
        "SUBSCRIPTIONS",
        {
            **oauth_health_mod.SUBSCRIPTIONS,
            "codex-oauth": replace(
                orig_codex,
                refresh=create_autospec(orig_codex.refresh, side_effect=_fake_refresh),
            ),
        },
    )

    with pc_mod.oauth_owner_context(ALICE_ID):
        alice_tok = await oauth_health_mod.valid_token(ALICE_ID, "codex-oauth")
    with pc_mod.oauth_owner_context(TEAM_CREDENTIAL_OWNER_ID):
        team_tok = await oauth_health_mod.valid_token(TEAM_CREDENTIAL_OWNER_ID, "codex-oauth")

    assert alice_tok.access_token == "fresh-for-ref-alice"
    assert team_tok.access_token == "fresh-for-ref-team"
    assert fake_redis.locks_acquired == [
        f"oauth:refresh:{ALICE_ID}:codex-oauth",
        f"oauth:refresh:{TEAM_CREDENTIAL_OWNER_ID}:codex-oauth",
    ]
    assert replaced_owners == [ALICE_ID, TEAM_CREDENTIAL_OWNER_ID]

    # (b) 401 rebuild _expire_stored_token targets spec.credential_owner_id, not team owner
    executed_params: list[tuple[Any, ...]] = []

    class _FakeConn:
        async def execute(self, sql: str, params: tuple[Any, ...]) -> None:
            executed_params.append(params)

    @asynccontextmanager
    async def _fake_db_conn(*_args: Any, **_kwargs: Any):
        yield _FakeConn()

    monkeypatch.setattr(
        db_pool,
        "get_db_connection",
        create_autospec(db_pool.get_db_connection, side_effect=_fake_db_conn),
    )
    monkeypatch.setattr(
        encryption_mod,
        "get_encryption_key",
        create_autospec(encryption_mod.get_encryption_key, return_value="test-key"),
    )
    await oauth_refresh_mod._expire_stored_token(
        oauth_refresh_mod.OAuthRebuildSpec(
            user_id=ALICE_ID,
            model_name="gpt-6.1-terra-oauth",
            provider="codex-oauth",
            token_digest="abcd1234",
            credential_owner_id=ALICE_ID,
        )
    )
    assert executed_params[-1][0] == ALICE_ID

    # (c) Muse cache & invalidation isolated per owner
    await muse_oauth_mod.cache_muse_meta(ALICE_ID, {"base_url": "https://alice.muse.example/v1"}, owner_user_id=ALICE_ID)
    await muse_oauth_mod.cache_muse_meta(
        ALICE_ID, {"base_url": "https://team.muse.example/v1"}, owner_user_id=TEAM_CREDENTIAL_OWNER_ID
    )
    assert (await muse_oauth_mod.get_muse_cached_meta(ALICE_ID, owner_user_id=ALICE_ID))["base_url"] == "https://alice.muse.example/v1"
    assert (await muse_oauth_mod.get_muse_cached_meta(ALICE_ID, owner_user_id=TEAM_CREDENTIAL_OWNER_ID))["base_url"] == "https://team.muse.example/v1"

    invalidated_owners: list[str] = []

    async def _mark_invalid(cred_uid: str, key: str) -> bool:
        invalidated_owners.append(cred_uid)
        return True

    monkeypatch.setattr(
        muse_tokens_db,
        "mark_muse_key_invalid_if_current",
        create_autospec(muse_tokens_db.mark_muse_key_invalid_if_current, side_effect=_mark_invalid),
    )
    monkeypatch.setattr(
        muse_oauth_mod,
        "invalidate_oauth_active_cache",
        create_autospec(muse_oauth_mod.invalidate_oauth_active_cache, return_value=None),
    )
    muse_oauth_mod.set_active_muse_context(
        user_id=ALICE_ID,
        cred_user_id=ALICE_ID,
        base_url="https://alice.muse.example/v1",
    )
    assert await muse_oauth_mod.mark_muse_token_invalid(ALICE_ID, "sk-alice-muse") is True
    assert invalidated_owners == [ALICE_ID]

    # (d) xAI discovery cache key & Antigravity flow keys isolated under oauth_owner_context
    with pc_mod.oauth_owner_context(ALICE_ID):
        alice_xai_key = xai_oauth_mod._discovery_cache_key(ALICE_ID)
        alice_agy_keys = agy_oauth_mod._flow_keys(ALICE_ID)
        alice_agy_cur = agy_oauth_mod._current_flow_key(ALICE_ID)
    with pc_mod.oauth_owner_context(TEAM_CREDENTIAL_OWNER_ID):
        team_xai_key = xai_oauth_mod._discovery_cache_key(ALICE_ID)
        team_agy_keys = agy_oauth_mod._flow_keys(ALICE_ID)
        team_agy_cur = agy_oauth_mod._current_flow_key(ALICE_ID)

    assert alice_xai_key == f"oauth:xai:discovery:{ALICE_ID}"
    assert team_xai_key == f"oauth:xai:discovery:{TEAM_CREDENTIAL_OWNER_ID}"
    assert alice_agy_keys[0] == f"oauth:antigravity:{ALICE_ID}"
    assert team_agy_keys[0] == f"oauth:antigravity:{TEAM_CREDENTIAL_OWNER_ID}"
    assert alice_agy_cur != team_agy_cur


# ---------------------------------------------------------------------------
# 6. Round 2 regression coverage (Items 1-13)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r2_personal_egress_reuses_fake_ip_doh_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 1: Personal public-IP checks reuse src.dalton.network fake-IP DoH rules."""
    import ipaddress

    from src.dalton import network as dalton_network
    from src.utils import egress_guard

    _set_multi_user(monkeypatch, auth_mode="supabase")
    monkeypatch.setattr(
        dalton_network,
        "get_fake_ip_networks",
        create_autospec(
            dalton_network.get_fake_ip_networks,
            return_value=(ipaddress.ip_network("198.18.0.0/15"),),
        ),
    )
    monkeypatch.setattr(
        egress_guard,
        "resolve_public_ips",
        create_autospec(egress_guard.resolve_public_ips, return_value=["198.18.0.55"]),
    )

    # Fake-IP whose real DoH answer is public -> ALLOWED under personal scope
    mock_doh = create_autospec(
        dalton_network.fake_ip_block_reason,
        return_value=(None, ["93.184.216.34"]),
    )
    monkeypatch.setattr(dalton_network, "fake_ip_block_reason", mock_doh)
    with pc_mod.egress_scope_context("personal"):
        reason_ok, addr_cls = await egress_policy_mod.check_core_endpoint_refusal(
            "https://api.public-gateway.example/v1"
        )
    assert reason_ok is None
    assert addr_cls == "public"
    mock_doh.assert_awaited_once()

    # Fake-IP whose real DoH answer is private -> REFUSED under personal scope
    mock_doh.return_value = ("Blocked private real address 10.0.0.5", None)
    with pc_mod.egress_scope_context("personal"):
        reason_bad, _ = await egress_policy_mod.check_core_endpoint_refusal(
            "https://internal.corp.example/v1"
        )
    assert reason_bad == egress_mod.PRIVATE_ADDRESS


@pytest.mark.asyncio
async def test_r2_personal_model_list_checks_req_url_without_override_and_refuses_stale_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 2: Personal available_models checks req.url even with base_url=None and returns 400 (never stale 200)."""
    import json

    from src.utils import egress_guard

    _set_multi_user(monkeypatch, auth_mode="supabase")
    _patch_byok_store(
        monkeypatch,
        {
            ALICE_ID: {"openai": {"api_key": "sk-alice-default-url", "base_url": None}},
            TEAM_CREDENTIAL_OWNER_ID: {},
        },
    )
    fake_redis = _FakeRedis()
    monkeypatch.setattr(pm_service, "_redis", create_autospec(pm_service._redis, return_value=fake_redis))
    mock_fetch_list = create_autospec(pm_service.fetch_list, return_value={"data": [{"id": "gpt-6.1-terra"}]})
    monkeypatch.setattr(pm_service, "fetch_list", mock_fetch_list)

    # Seed a stale cached list under Alice's key, then make req.url resolve to a private IP.
    mc = llm_mod.LLM.get_model_config()
    cred = await pc_mod.resolve_provider_models_credential(ALICE_ID, "openai", mc)
    extra = [f"catalog_rev:{mc.catalog_revision}"] if getattr(mc, "catalog_revision", 0) > 0 else []
    fp = cred.fingerprint("openai", extra)
    fake_redis.hashes.setdefault(pm_service.available_models_key(ALICE_ID), {})["openai"] = json.dumps(
        {
            "schema": pm_service._CACHE_SCHEMA,
            "fingerprint": fp,
            "shape": "openai",
            "models": [{"id": "gpt-6.1-terra", "name": "GPT"}],
            "fetched_at": "2026-01-01T00:00:00Z",
            "stored": 1.0,
        }
    )

    monkeypatch.setattr(
        egress_guard,
        "resolve_public_ips",
        create_autospec(egress_guard.resolve_public_ips, return_value=["10.0.0.1"]),
    )
    with pytest.raises(HTTPException) as exc_info:
        await pm_service.available_models(ALICE_ID, "openai", refresh=True)
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["code"] == pm_service.ENDPOINT_REFUSED
    mock_fetch_list.assert_not_awaited()


def test_r2_antigravity_client_carries_personal_egress_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 3: build_antigravity_client attaches egress_transport and ChatAntigravity uses it."""
    from src.dalton.llm.providers.antigravity import build_antigravity_client

    _set_multi_user(monkeypatch, auth_mode="supabase")
    with pc_mod.egress_scope_context("personal"):
        factory = egress_mod.core_sdk_transport_factory({})

    fake_llm = create_autospec(llm_mod.LLM, instance=True)
    fake_llm.model = "gemini-4-neon-medium"
    fake_llm._resolve_api_key.return_value = "tok-ag"
    fake_llm._resolve_base_url.return_value = {}
    fake_llm.default_headers = {}
    fake_llm.parameters = {}
    fake_llm.egress_transport = factory
    client = build_antigravity_client(fake_llm)
    assert client.http_transport is not None
    assert client.http_transport._credential_scope == "personal"

    sync_http = client._make_http_client()
    async_http = client._make_async_http_client()
    assert sync_http._transport is client.http_transport
    assert async_http._transport is client.http_transport
    assert sync_http.follow_redirects is False
    assert async_http.follow_redirects is False

    # Default team path (no egress_transport) preserves HTTPX's own follow_redirects=False default.
    fake_llm_default = create_autospec(llm_mod.LLM, instance=True)
    fake_llm_default.model = "gemini-4-neon-medium"
    fake_llm_default._resolve_api_key.return_value = "tok-ag"
    fake_llm_default._resolve_base_url.return_value = {}
    fake_llm_default.default_headers = {}
    fake_llm_default.parameters = {}
    fake_llm_default.egress_transport = None
    default_client = build_antigravity_client(fake_llm_default)
    assert default_client.http_transport is None
    assert default_client._make_http_client().follow_redirects is False
    assert default_client._make_async_http_client().follow_redirects is False


@pytest.mark.asyncio
async def test_r2_cash_fallback_checks_personal_owner_and_direct_builds_stamp_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 5: has_cash_model_credentials checks actor's personal BYOK; LLM.get_llm stamps default metadata."""
    from src.dalton.llm import unattended_cash_fallback as ucf_mod
    from src.llms.llm import LLM as LLMClass

    _set_multi_user(monkeypatch, auth_mode="supabase")
    _patch_byok_store(
        monkeypatch,
        {
            ALICE_ID: {"openai": {"api_key": "sk-alice-only", "base_url": None}},
            BOB_ID: {},
            TEAM_CREDENTIAL_OWNER_ID: {},
        },
    )
    monkeypatch.setattr(
        ucf_mod,
        "_has_deployment_cash_model_credentials",
        create_autospec(ucf_mod._has_deployment_cash_model_credentials, return_value=False),
    )

    assert await ucf_mod.has_cash_model_credentials(ALICE_ID, "gpt-6.1-terra") is True
    assert await ucf_mod.has_cash_model_credentials(BOB_ID, "gpt-6.1-terra") is False

    # Direct LLM.get_llm() (used by lazy AgentConfig.get_llm_client, compact._at_summary_level, fetch.py)
    # automatically stamps credential_scope & credential_owner_id.
    stub = _StubClient(model_name="gpt-6.1-terra")
    monkeypatch.setattr(
        LLMClass,
        "_get_openai_llm",
        create_autospec(LLMClass._get_openai_llm, return_value=stub),
    )
    direct_client = LLMClass("gpt-6.1-terra", api_key="sk-platform").get_llm()
    assert direct_client.metadata["credential_scope"] == "team"
    assert direct_client.metadata["credential_owner_id"] == TEAM_CREDENTIAL_OWNER_ID


@pytest.mark.asyncio
async def test_r2_401_rebuild_pins_original_owner_and_muse_401_uses_cred_user_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 6: 401 rebuild preserves spec.credential_owner_id; Muse 401 invalidates muse_cred_user_id."""
    from src.config import encryption as encryption_mod
    from src.dalton.database import muse_tokens as muse_tokens_db
    from src.dalton.llm.providers.muse.client import ChatMuseOpenAI, MuseAuthExpiredError
    from src.server.database import pool as db_pool

    _set_multi_user(monkeypatch, auth_mode="supabase")
    _patch_llm_factories(monkeypatch)
    now = datetime.now(timezone.utc)

    # Alice later connects a personal Codex subscription, but her existing client was built on TEAM.
    tokens_by_owner: dict[str, TokenSet] = {
        ALICE_ID: TokenSet(
            access_token="alice-personal-tok",
            refresh_token="ref-alice",
            expires_at=now + timedelta(hours=1),
            account_id="acct-alice",
            plan_type="pro",
        ),
        TEAM_CREDENTIAL_OWNER_ID: TokenSet(
            access_token="team-refreshed-tok",
            refresh_token="ref-team",
            expires_at=now + timedelta(hours=1),
            account_id="acct-team",
            plan_type="pro",
        ),
    }
    valid_calls: list[tuple[str, str | None]] = []

    async def _valid_tok(user_id: str, provider: str, *, lasts: Any = None) -> TokenSet | None:
        valid_calls.append((user_id, pc_mod.active_oauth_owner_override()))
        return tokens_by_owner.get(pc_mod.active_oauth_owner_override() or user_id)

    monkeypatch.setattr(
        oauth_health_mod,
        "valid_token",
        create_autospec(oauth_health_mod.valid_token, side_effect=_valid_tok),
    )

    class _FakeConn:
        async def execute(self, sql: str, params: tuple[Any, ...]) -> None:
            pass

    @asynccontextmanager
    async def _fake_db_conn(*_args: Any, **_kwargs: Any):
        yield _FakeConn()

    monkeypatch.setattr(
        db_pool,
        "get_db_connection",
        create_autospec(db_pool.get_db_connection, side_effect=_fake_db_conn),
    )
    monkeypatch.setattr(
        encryption_mod,
        "get_encryption_key",
        create_autospec(encryption_mod.get_encryption_key, return_value="test-key"),
    )

    original_team_client = _StubClient(model_name="gpt-6.1-terra-oauth", api_key="team-old-tok")
    oauth_refresh_mod.tag_oauth_client(
        original_team_client,
        oauth_refresh_mod.OAuthRebuildSpec(
            user_id=ALICE_ID,
            model_name="gpt-6.1-terra-oauth",
            provider="codex-oauth",
            token_digest=oauth_refresh_mod.token_digest("team-old-tok"),
            credential_owner_id=TEAM_CREDENTIAL_OWNER_ID,
        ),
    )
    rebuilt = await oauth_refresh_mod.rebuild_oauth_client(original_team_client)
    assert rebuilt is not None
    assert rebuilt.api_key == "team-refreshed-tok"
    assert rebuilt.metadata["credential_scope"] == "team"
    assert rebuilt.metadata["credential_owner_id"] == TEAM_CREDENTIAL_OWNER_ID
    assert valid_calls == [(TEAM_CREDENTIAL_OWNER_ID, TEAM_CREDENTIAL_OWNER_ID)]

    # Muse 401 invalidation uses client's saved muse_cred_user_id even when active context points to team.
    invalidated: list[tuple[str, str]] = []

    async def _mark_muse(cred_uid: str, key: str) -> bool:
        invalidated.append((cred_uid, key))
        return True

    monkeypatch.setattr(
        muse_tokens_db,
        "mark_muse_key_invalid_if_current",
        create_autospec(muse_tokens_db.mark_muse_key_invalid_if_current, side_effect=_mark_muse),
    )
    monkeypatch.setattr(
        muse_oauth_mod,
        "invalidate_oauth_active_cache",
        create_autospec(muse_oauth_mod.invalidate_oauth_active_cache, return_value=None),
    )
    monkeypatch.setattr(
        muse_oauth_mod,
        "_record_provider_event_safe",
        create_autospec(muse_oauth_mod._record_provider_event_safe, return_value=None),
    )
    muse_oauth_mod.set_active_muse_context(
        user_id=BOB_ID,
        cred_user_id=TEAM_CREDENTIAL_OWNER_ID,
        base_url="https://team.muse.example/v1",
    )
    muse_client = ChatMuseOpenAI(
        model="muse-test",
        openai_api_key="sk-alice-muse-401",
        muse_is_oauth=True,
        muse_user_id=ALICE_ID,
        muse_cred_user_id=ALICE_ID,
    )

    class _Fake401(Exception):
        status_code = 401

    with pytest.raises(MuseAuthExpiredError):
        await muse_client._handle_muse_401(_Fake401("401 invalid_api_key"))
    assert invalidated == [(ALICE_ID, "sk-alice-muse-401")]


@pytest.mark.asyncio
async def test_r2_xai_device_flow_and_refresh_pass_owner_user_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 7: xAI device initiate and refresh adapter propagate actual owner_user_id to discovery."""
    from src.dalton.app import oauth_native as oauth_native_app
    from src.dalton.llm import subscriptions as subs_mod
    from src.utils.cache import redis_cache as redis_cache_mod

    _set_multi_user(monkeypatch, auth_mode="supabase")
    fake_redis = _FakeRedis()
    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=fake_redis),
    )

    seen_initiate: list[tuple[str | None, str | None]] = []

    async def _fake_req_device(
        *,
        device_authorization_endpoint: str | None = None,
        token_endpoint: str | None = None,
        user_id: str | None = None,
        owner_user_id: str | None = None,
        client: Any = None,
    ) -> dict[str, Any]:
        seen_initiate.append((user_id, owner_user_id))
        return {
            "device_code": "dc-1",
            "user_code": "UC-1",
            "verification_url": "https://auth.x.ai/device",
            "token_endpoint": "https://auth.x.ai/token",
            "interval": 5,
            "expires_in": 300,
        }

    monkeypatch.setattr(
        oauth_native_app,
        "xai_request_device_code",
        create_autospec(xai_oauth_mod.request_device_code, side_effect=_fake_req_device),
    )
    await oauth_native_app._xai_device_initiate_impl(
        ALICE_ID, owner_user_id=TEAM_CREDENTIAL_OWNER_ID, scope="team"
    )
    await oauth_native_app._xai_device_initiate_impl(
        ALICE_ID, owner_user_id=ALICE_ID, scope="personal"
    )
    assert seen_initiate == [
        (ALICE_ID, TEAM_CREDENTIAL_OWNER_ID),
        (ALICE_ID, ALICE_ID),
    ]

    # Refresh adapter passes active oauth_owner_context into xai_grok.oauth.refresh_tokens
    seen_refresh: list[tuple[str | None, str | None]] = []

    async def _fake_xai_refresh(
        refresh_token: str,
        *,
        token_endpoint: str | None = None,
        user_id: str | None = None,
        owner_user_id: str | None = None,
        client: Any = None,
    ) -> dict[str, Any]:
        seen_refresh.append((user_id, owner_user_id))
        return {"access_token": "xai-fresh", "refresh_token": refresh_token, "expires_in": 3600}

    monkeypatch.setattr(
        xai_oauth_mod,
        "refresh_tokens",
        create_autospec(xai_oauth_mod.refresh_tokens, side_effect=_fake_xai_refresh),
    )
    with pc_mod.oauth_owner_context(ALICE_ID):
        await subs_mod._xai_refresh("ref-alice")
    with pc_mod.oauth_owner_context(TEAM_CREDENTIAL_OWNER_ID):
        await subs_mod._xai_refresh("ref-team")
    assert seen_refresh == [
        (ALICE_ID, ALICE_ID),
        (TEAM_CREDENTIAL_OWNER_ID, TEAM_CREDENTIAL_OWNER_ID),
    ]


@pytest.mark.asyncio
async def test_r2_payers_per_model_plan_fallback_and_plain_dict_cache_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Items 8, 9, 10: payers falls back per model on plan mismatch; plain dict cache returns None."""
    _set_multi_user(monkeypatch, auth_mode="supabase")

    # Item 10: extract_dual_byok_cache never guesses on plain dicts
    assert pc_mod.extract_dual_byok_cache({"openai": {"api_key": "sk-x"}}) is None

    # Item 8: Alice has personal Codex 'plus'; team has Codex 'pro'.
    # For a 'pro'-only model, payers falls back to team instead of returning needs='plan'.
    now = datetime.now(timezone.utc)
    oauth_rows = {
        (ALICE_ID, "codex-oauth"): {
            "account_id": "acct-alice",
            "email": "alice@example.com",
            "plan_type": "plus",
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
    }

    async def _get_conn(
        uid: str, provider: str, *, owner_user_id: str | None = None, conn: Any = None
    ) -> dict[str, Any] | None:
        return oauth_rows.get((owner_user_id or uid, provider))

    monkeypatch.setattr(
        pc_mod,
        "get_oauth_connection",
        create_autospec(oauth_tokens_db.get_oauth_connection, side_effect=_get_conn),
    )
    monkeypatch.setattr(
        muse_oauth_mod,
        "get_oauth_tokens",
        create_autospec(oauth_tokens_db.get_oauth_tokens, return_value=None),
    )

    sign_ins = await pc_mod.load_payer_sign_ins(ALICE_ID, ["codex-oauth"])
    # Upstream dict[str, dict | None] shape preserved
    assert isinstance(sign_ins["codex-oauth"], dict)
    pro_only = {"provider": "codex-oauth", "oauth_plans": ["pro"]}
    any_plan = {"provider": "codex-oauth", "oauth_plans": ["plus", "pro"]}
    pro_conn = pc_mod.resolve_payer_subscription_connection(sign_ins, pro_only)
    plus_conn = pc_mod.resolve_payer_subscription_connection(sign_ins, any_plan)
    assert pro_conn is not None and pro_conn["source"] == "team" and pro_conn["plan_type"] == "pro"
    assert plus_conn is not None and plus_conn["source"] == "personal" and plus_conn["plan_type"] == "plus"

    # Item 9: personal custom provider with no personal key never falls back to team
    _patch_byok_store(
        monkeypatch,
        {
            ALICE_ID: {},
            TEAM_CREDENTIAL_OWNER_ID: {"my-personal-gw": {"api_key": "sk-team-orphan", "base_url": None}},
        },
    )
    alice_pref = {
        "custom_providers": [{"name": "my-personal-gw", "parent_provider": "openai"}],
        "custom_models": [{"name": "m-personal", "model_id": "gpt-4o", "provider": "my-personal-gw"}],
    }
    route = await pc_mod.resolve_byok_route_for_client(
        ALICE_ID,
        "m-personal",
        user_models_mod.ModelSource.CUSTOM,
        alice_pref["custom_models"][0],
        llm_mod.LLM.get_model_config(),
        _pref_cache=alice_pref,
    )
    assert route is None


@pytest.mark.asyncio
async def test_r2_custom_catalog_merged_providers_display_only_no_dns_and_active_owner_catalog_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 11: Uses merged custom_providers, zero DNS on display-only edit, single check, active owner URL only."""
    _set_multi_user(monkeypatch, auth_mode="local")
    mock_check = create_autospec(
        egress_policy_mod.check_core_endpoint_refusal,
        return_value=(None, "public"),
    )
    monkeypatch.setattr(egress_policy_mod, "check_core_endpoint_refusal", mock_check)
    mock_prefs = create_autospec(pc_mod.get_user_preferences, side_effect=AssertionError("must not re-read DB"))
    monkeypatch.setattr(pc_mod, "get_user_preferences", mock_prefs)

    merged_cps = [{"name": "alice-gw", "parent_provider": "openai"}]
    model_v1 = {
        "name": "alice-m1",
        "model_id": "m1",
        "provider": "alice-gw",
        "display_name": "Old Name",
        "parameters": {"base_url": "https://api.alice-gw.example/v1"},
    }
    # Adding a new personal custom model checks DNS exactly ONCE (not duplicated by upstream loop)
    await custom_catalog_mod.refuse_custom_model_endpoints(
        [model_v1],
        stored=[],
        user_id=ALICE_ID,
        custom_providers=merged_cps,
    )
    assert mock_check.await_count == 1
    mock_prefs.assert_not_awaited()

    # Editing display-only field triggers ZERO DNS calls
    mock_check.reset_mock()
    model_v2 = {**model_v1, "display_name": "New Display Name"}
    await custom_catalog_mod.refuse_custom_model_endpoints(
        [model_v2],
        stored=[model_v1],
        user_id=ALICE_ID,
        custom_providers=merged_cps,
    )
    mock_check.assert_not_awaited()

    # Team catalog variant check reuses live routing: Alice has active personal openai key
    # with NO custom base_url while team has openai key pointing at corp-gw's bound_base_url ->
    # Alice is NOT blocked; Bob (no personal key -> routes to team) IS blocked!
    from src.dalton.services.team_model_catalog import transport as catalog_transport

    monkeypatch.setattr(
        catalog_transport,
        "get_catalog_variant_bound_urls",
        create_autospec(
            catalog_transport.get_catalog_variant_bound_urls,
            return_value={"corp-gw": "https://corp-llm.example.com/v1"},
        ),
    )
    _patch_byok_store(
        monkeypatch,
        {
            ALICE_ID: {"openai": {"api_key": "sk-alice", "base_url": None}},
            BOB_ID: {},
            TEAM_CREDENTIAL_OWNER_ID: {
                "openai": {"api_key": "sk-team", "base_url": "https://corp-llm.example.com/v1"},
            },
        },
    )
    await custom_catalog_mod.refuse_custom_model_endpoints(
        [{"name": "alice-oai", "model_id": "gpt-4o", "provider": "openai"}],
        stored=[],
        user_id=ALICE_ID,
        custom_providers=[],
    )
    with pytest.raises(HTTPException) as bob_exc:
        await custom_catalog_mod.refuse_custom_model_endpoints(
            [{"name": "bob-oai", "model_id": "gpt-4o", "provider": "openai"}],
            stored=[],
            user_id=BOB_ID,
            custom_providers=[],
        )
    assert bob_exc.value.status_code == 400
    assert bob_exc.value.detail["code"] == "catalog_variant_custom_model_forbidden"


@pytest.mark.asyncio
async def test_r3_run_finalization_expires_failing_calls_credential_owner_not_team(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 3 Item 1: _note_credential_refusal expires Alice's personal token on 401 without touching team."""
    from src.server.services.runs.executor import LocalRunExecutor

    _set_multi_user(monkeypatch, auth_mode="supabase")

    expired_calls: list[tuple[str, str, str | None]] = []

    async def _fake_expire(
        user_id: str, provider: str, *, owner_user_id: str | None = None
    ) -> bool:
        expired_calls.append((user_id, provider, owner_user_id))
        return True

    monkeypatch.setattr(
        oauth_health_mod,
        "expire_oauth_access_token",
        create_autospec(oauth_tokens_db.expire_oauth_access_token, side_effect=_fake_expire),
    )

    alice_primary = _StubClient(model_name="gpt-6.1-terra-oauth")
    alice_primary.metadata = {
        "manifest_model": "gpt-6.1-terra-oauth",
        "pricing_provider": "codex-oauth",
        "credential_scope": "personal",
        "credential_owner_id": ALICE_ID,
    }
    team_fallback = _StubClient(model_name="claude-sonnet-5-5-oauth")
    team_fallback.metadata = {
        "manifest_model": "claude-sonnet-5-5-oauth",
        "pricing_provider": "claude-oauth",
        "credential_scope": "team",
        "credential_owner_id": TEAM_CREDENTIAL_OWNER_ID,
    }

    def _record() -> SimpleNamespace:
        return SimpleNamespace(
            model_fallbacks=[
                {
                    "props": {
                        "from_model": "gpt-6.1-terra-oauth",
                        "status_code": 401,
                        "error": "Unauthorized",
                    }
                },
                {
                    "props": {
                        "from_model": "claude-sonnet-5-5-oauth",
                        "status_code": 401,
                        "error": "Unauthorized",
                    }
                },
            ]
        )

    handler = SimpleNamespace(
        agent_config=SimpleNamespace(
            llm_client=alice_primary,
            fallback_llm_clients=[team_fallback],
            subsidiary_llm_clients={},
        ),
        record=_record,
    )
    await LocalRunExecutor._note_credential_refusal(handler, ALICE_ID, None)
    assert expired_calls == [
        (ALICE_ID, "codex-oauth", ALICE_ID),
        (ALICE_ID, "claude-oauth", TEAM_CREDENTIAL_OWNER_ID),
    ]


@pytest.mark.asyncio
async def test_r4_fake_ip_cidr_checked_before_is_public_and_mixed_private_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 4 Item 2: configured fake_ip_cidrs always run DoH even if stdlib treats them as public; mixed fake-IP + private IP refused before DoH."""
    import ipaddress

    from src.dalton import network as dalton_network
    from src.utils import egress_guard
    from src.utils.egress_guard import EgressBlockedError

    # 28.0.0.0/8 is globally routable in stdlib (is_public_address=True) yet configured as fake-IP:
    # verify it STILL goes through DoH rather than passing directly.
    assert egress_guard.is_public_address(ipaddress.ip_address("28.1.2.3"))
    monkeypatch.setattr(
        dalton_network,
        "get_fake_ip_networks",
        create_autospec(
            dalton_network.get_fake_ip_networks,
            return_value=(ipaddress.ip_network("28.0.0.0/8"), ipaddress.ip_network("198.18.0.0/15")),
        ),
    )
    monkeypatch.setattr(
        egress_guard,
        "resolve_public_ips",
        create_autospec(egress_guard.resolve_public_ips, return_value=["28.1.2.3"]),
    )
    mock_doh = create_autospec(dalton_network.fake_ip_block_reason, return_value=(None, ["93.184.216.34"]))
    monkeypatch.setattr(dalton_network, "fake_ip_block_reason", mock_doh)

    used_fake, ips = await dalton_network.resolve_verified_public_ips_async("api.example.com")
    assert used_fake is True
    assert ips == ["93.184.216.34"]
    mock_doh.assert_awaited_once()

    # System DNS returning fake-IP + non-fake-IP private IP must be refused BEFORE DoH
    mock_doh.reset_mock()
    with pytest.raises(EgressBlockedError):
        await dalton_network.verify_resolved_public_ips_async(
            "mixed.example.com", ["198.18.0.5", "10.0.0.1"]
        )
    mock_doh.assert_not_awaited()


@pytest.mark.asyncio
async def test_r4_load_payer_sign_ins_strips_oauth_tokens_from_muse_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 4 Item 1: load_payer_sign_ins strips access_token/refresh_token from top-level & _dalton_candidates."""
    _set_multi_user(monkeypatch, auth_mode="supabase")
    now = datetime.now(timezone.utc)
    muse_rows = {
        ALICE_ID: {
            "access_token": "muse-secret-alice-token",
            "refresh_token": "",
            "account_id": "muse-api-key:v1",
            "email": "alice@example.com",
            "plan_type": "pro",
            "expires_at": now + timedelta(days=30),
            "needs_reauth_at": None,
            "last_error_code": None,
        },
        TEAM_CREDENTIAL_OWNER_ID: {
            "access_token": "muse-secret-team-token",
            "refresh_token": "",
            "account_id": "muse-api-key:v1",
            "email": "team@example.com",
            "plan_type": "team",
            "expires_at": now + timedelta(days=30),
            "needs_reauth_at": None,
            "last_error_code": None,
        },
    }

    async def _get_tokens(
        uid: str, provider: str, *, conn: Any = None, owner_user_id: str | None = None
    ) -> dict[str, Any] | None:
        return dict(muse_rows[owner_user_id or uid]) if (owner_user_id or uid) in muse_rows else None

    monkeypatch.setattr(
        muse_oauth_mod,
        "get_oauth_tokens",
        create_autospec(oauth_tokens_db.get_oauth_tokens, side_effect=_get_tokens),
    )

    sign_ins = await pc_mod.load_payer_sign_ins(ALICE_ID, ["muse-oauth"])
    entry = sign_ins["muse-oauth"]
    assert isinstance(entry, dict)
    assert "access_token" not in entry
    assert "refresh_token" not in entry
    assert entry["account_id"] == "muse-api-key:v1"
    assert entry["email"] == "alice@example.com"
    assert entry["source"] == "personal"

    candidates = entry[pc_mod._DALTON_PAYER_CANDIDATES_KEY]
    assert len(candidates) == 2
    for _scope, _owner_uid, cand_row, _usable in candidates:
        assert isinstance(cand_row, dict)
        assert "access_token" not in cand_row
        assert "refresh_token" not in cand_row
