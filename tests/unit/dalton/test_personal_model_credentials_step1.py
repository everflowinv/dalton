"""Unit tests for Step 1 of personal model credentials (schema & read/write preparation).

All test doubles use ``unittest.mock.create_autospec`` to preserve function and
method signatures (checklist item #17).
"""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import create_autospec

import pytest
from fastapi import HTTPException
from psycopg import AsyncConnection, AsyncCursor

import src.dalton.credentials as cred_mod
import src.dalton.database.budget as budget_db
import src.dalton.database.llm_journal as journal_db
import src.dalton.database.members as members_db
import src.dalton.llm.providers.muse.oauth as muse_oauth_mod
import src.dalton.personal_credentials as pc_mod
import src.dalton.settings as settings_mod
import src.server.database.api_keys as api_keys_db
import src.server.database.oauth_tokens as oauth_tokens_db
import src.server.services.llm.byok as byok_mod
from src.dalton.capabilities import CapabilityId
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.llms.llm import ModelConfig

ALICE_ID = "11111111-1111-4111-8111-111111111111"
BOB_ID = "22222222-2222-4222-8222-222222222222"


@pytest.fixture(autouse=True)
def _reset_config_cache(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-personal-creds-encryption-key")
    settings_mod.get_dalton_config.cache_clear()
    yield
    settings_mod.get_dalton_config.cache_clear()


def _make_autospec_conn(
    *,
    fetchone_queue: list[Any] | None = None,
    fetchall_queue: list[list[Any]] | None = None,
    rowcount: int = 1,
    execute_side_effect: Any = None,
) -> tuple[Any, list[tuple[str, Any]]]:
    """Create an autospecced ``(AsyncConnection, executed_queries)`` pair."""
    executed: list[tuple[str, Any]] = []
    one_q = list(fetchone_queue) if fetchone_queue is not None else []
    many_q = list(fetchall_queue) if fetchall_queue is not None else []

    cur = create_autospec(AsyncCursor, instance=True)
    cur.rowcount = rowcount

    async def _execute(
        query: Any,
        params: Any = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> Any:
        executed.append((str(query), params))
        if execute_side_effect is not None:
            return await execute_side_effect(query, params)
        return cur

    async def _fetchone() -> Any:
        return one_q.pop(0) if one_q else None

    async def _fetchall() -> list[Any]:
        return many_q.pop(0) if many_q else []

    cur.execute.side_effect = _execute
    cur.fetchone.side_effect = _fetchone
    cur.fetchall.side_effect = _fetchall
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = None

    conn = create_autospec(AsyncConnection, instance=True)
    conn.cursor.return_value = cur
    conn.execute.side_effect = _execute

    @asynccontextmanager
    async def _tx():
        yield None

    conn.transaction.side_effect = _tx
    return conn, executed


def _make_autospec_mc(
    *,
    provider_info: dict[str, dict[str, Any]] | None = None,
    parent_map: dict[str, str | None] | None = None,
    children_map: dict[str, list[str]] | None = None,
    shares_map: dict[tuple[str, str], bool] | None = None,
) -> Any:
    mc = create_autospec(ModelConfig, instance=True)
    p_info = provider_info or {}
    p_map = parent_map or {}
    c_map = children_map or {}
    s_map = shares_map or {}
    mc.get_provider_info.side_effect = lambda p: dict(p_info.get(p, {}))
    mc.get_parent_provider.side_effect = lambda p: p_map.get(p)
    mc.get_child_variants.side_effect = lambda p: list(c_map.get(p, []))
    mc.shares_api_key.side_effect = lambda a, b: s_map.get((a, b), a == b)
    return mc


# ==================== resolve_credential_owner ====================


@pytest.mark.asyncio
async def test_resolve_owner_company_system_user_always_team_never_reads_personal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    byok_mock = create_autospec(
        api_keys_db.get_byok_configs_for_providers,
        return_value={"openai": {"api_key": "team-k", "base_url": None}},
    )
    monkeypatch.setattr(api_keys_db, "get_byok_configs_for_providers", byok_mock)
    custom_mock = create_autospec(pc_mod.is_user_custom_provider, return_value=False)
    monkeypatch.setattr(pc_mod, "is_user_custom_provider", custom_mock)
    mc = _make_autospec_mc(provider_info={"openai": {}})

    res = await pc_mod.resolve_credential_owner(
        COMPANY_SYSTEM_USER_ID,
        "openai",
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
    )
    assert res == pc_mod.CredentialOwner(
        owner_kind="team",
        owner_user_id=COMPANY_SYSTEM_USER_ID,
        billing_type="byok",
        holding_provider="openai",
        byok_config={"api_key": "team-k", "base_url": None},
    )
    custom_mock.assert_not_called()
    byok_mock.assert_awaited_once_with(
        COMPANY_SYSTEM_USER_ID,
        ["openai"],
        owner_user_id=COMPANY_SYSTEM_USER_ID,
        conn=None,
    )


@pytest.mark.asyncio
async def test_resolve_owner_single_user_mode_stays_team_under_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    byok_mock = create_autospec(
        api_keys_db.get_byok_configs_for_providers,
        return_value={"openai": {"api_key": "local-k", "base_url": None}},
    )
    monkeypatch.setattr(api_keys_db, "get_byok_configs_for_providers", byok_mock)
    mc = _make_autospec_mc(provider_info={"openai": {}})

    res = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        "openai",
        model_config=mc,
        team_owner_id=None,
    )
    assert res == pc_mod.CredentialOwner(
        owner_kind="team",
        owner_user_id=ALICE_ID,
        billing_type="byok",
        holding_provider="openai",
        byok_config={"api_key": "local-k", "base_url": None},
    )


@pytest.mark.asyncio
async def test_resolve_owner_catalog_defined_variant_always_team(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    byok_mock = create_autospec(api_keys_db.get_byok_configs_for_providers, return_value={})
    monkeypatch.setattr(api_keys_db, "get_byok_configs_for_providers", byok_mock)
    mc = _make_autospec_mc(provider_info={"team-azure": {"catalog_defined": True}})

    res = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        "team-azure",
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        actor_custom_providers={"team-azure"},
    )
    assert res == pc_mod.CredentialOwner(
        owner_kind="team",
        owner_user_id=COMPANY_SYSTEM_USER_ID,
        billing_type="byok",
        holding_provider="team-azure",
    )
    byok_mock.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_owner_personal_custom_provider_never_falls_back_to_team(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called_owners: list[str | None] = []

    async def _fetch(
        user_id: str,
        provider: str,
        *,
        owner_user_id: str | None = None,
        conn: Any = None,
    ) -> dict[str, Any] | None:
        called_owners.append(owner_user_id)
        return None

    single_mock = create_autospec(api_keys_db.get_byok_config_for_provider, side_effect=_fetch)
    monkeypatch.setattr(api_keys_db, "get_byok_config_for_provider", single_mock)
    mc = _make_autospec_mc()

    res = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        "my-personal-proxy",
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        actor_custom_providers={"my-personal-proxy"},
    )
    assert res == pc_mod.CredentialOwner(
        owner_kind="personal",
        owner_user_id=ALICE_ID,
        billing_type="byok",
        holding_provider=None,
        is_custom_provider=True,
        byok_config=None,
    )
    assert called_owners == [ALICE_ID]


@pytest.mark.asyncio
async def test_resolve_owner_claude_code_never_falls_back_to_team() -> None:
    mc = _make_autospec_mc()
    res = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        "claude-code",
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        actor_custom_providers=frozenset(),
    )
    assert res == pc_mod.CredentialOwner(
        owner_kind="personal",
        owner_user_id=ALICE_ID,
        billing_type="oauth",
        holding_provider="claude-code",
    )


@pytest.mark.asyncio
async def test_resolve_owner_oauth_personal_first_plan_and_reauth_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap_mock = create_autospec(pc_mod.has_capability, return_value=True)
    monkeypatch.setattr(pc_mod, "has_capability", cap_mock)
    mc = _make_autospec_mc()

    # 1. Active personal OAuth satisfying oauth_plans -> personal
    async def _oauth_active(
        user_id: str,
        provider: str,
        *,
        conn: Any = None,
        owner_user_id: str | None = None,
    ) -> dict[str, Any] | None:
        if owner_user_id == ALICE_ID:
            return {"plan_type": "pro", "needs_reauth_at": None}
        return {"plan_type": "team", "needs_reauth_at": None}

    oauth_mock = create_autospec(oauth_tokens_db.get_oauth_connection, side_effect=_oauth_active)
    monkeypatch.setattr(pc_mod, "get_oauth_connection", oauth_mock)
    res_personal = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        "codex-oauth",
        model_entry={"oauth_plans": ["pro", "team"]},
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        actor_custom_providers=frozenset(),
    )
    assert res_personal == pc_mod.CredentialOwner(
        owner_kind="personal",
        owner_user_id=ALICE_ID,
        billing_type="oauth",
        holding_provider="codex-oauth",
    )
    cap_mock.assert_called_with(CapabilityId.NATIVE_OAUTH_SYNC)

    # 2. Personal OAuth plan excluded by oauth_plans -> falls back to team
    res_plan_fallback = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        "codex-oauth",
        model_entry={"oauth_plans": ["team"]},
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        actor_custom_providers=frozenset(),
    )
    assert res_plan_fallback == pc_mod.CredentialOwner(
        owner_kind="team",
        owner_user_id=COMPANY_SYSTEM_USER_ID,
        billing_type="oauth",
        holding_provider="codex-oauth",
    )

    # 3. Personal OAuth flagged needs_reauth -> falls back to team
    async def _oauth_reauth(
        user_id: str,
        provider: str,
        *,
        conn: Any = None,
        owner_user_id: str | None = None,
    ) -> dict[str, Any] | None:
        if owner_user_id == ALICE_ID:
            return {"plan_type": "pro", "needs_reauth_at": datetime.now(timezone.utc)}
        return {"plan_type": "pro", "needs_reauth_at": None}

    oauth_mock.side_effect = _oauth_reauth
    res_reauth = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        "codex-oauth",
        model_entry={"oauth_plans": ["pro"]},
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        actor_custom_providers=frozenset(),
    )
    assert res_reauth.owner_kind == "team"
    assert res_reauth.owner_user_id == COMPANY_SYSTEM_USER_ID

    # 4. NATIVE_OAUTH_SYNC disabled -> skips personal OAuth and checks team only
    cap_mock.return_value = False
    checked_owners: list[str | None] = []

    async def _oauth_track(
        user_id: str,
        provider: str,
        *,
        conn: Any = None,
        owner_user_id: str | None = None,
    ) -> dict[str, Any] | None:
        checked_owners.append(owner_user_id)
        return {"plan_type": "pro", "needs_reauth_at": None}

    oauth_mock.side_effect = _oauth_track
    res_cap_off = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        "codex-oauth",
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        actor_custom_providers=frozenset(),
    )
    assert res_cap_off.owner_kind == "team"
    assert checked_owners == [COMPANY_SYSTEM_USER_ID]


@pytest.mark.asyncio
async def test_resolve_owner_muse_expired_personal_falls_back_to_team_via_muse_validity_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repro #2: expired personal muse-oauth (with needs_reauth_at=None) must be rejected
    by Muse's existing get_valid_token validity check and fall back to team."""
    cap_mock = create_autospec(pc_mod.has_capability, return_value=True)
    monkeypatch.setattr(pc_mod, "has_capability", cap_mock)
    now = datetime.now(timezone.utc)

    rows = {
        ALICE_ID: {
            "access_token": "muse-alice-expired",
            "refresh_token": "",
            "account_id": muse_oauth_mod.MUSE_API_KEY_ACCOUNT_ID,
            "email": "alice@example.com",
            "plan_type": "muse",
            "expires_at": now - timedelta(hours=1),
            "updated_at": now - timedelta(days=30),
            "needs_reauth_at": None,
            "last_error_code": None,
        },
        COMPANY_SYSTEM_USER_ID: {
            "access_token": "muse-team-live",
            "refresh_token": "",
            "account_id": muse_oauth_mod.MUSE_API_KEY_ACCOUNT_ID,
            "email": "team@example.com",
            "plan_type": "muse",
            "expires_at": now + timedelta(days=30),
            "updated_at": now,
            "needs_reauth_at": None,
            "last_error_code": None,
        },
    }

    async def _fake_get_oauth_tokens(
        user_id: str,
        provider: str,
        *,
        conn: Any = None,
        owner_user_id: str | None = None,
    ) -> dict[str, Any] | None:
        assert provider == muse_oauth_mod.MUSE_PROVIDER
        assert owner_user_id is not None
        return rows.get(owner_user_id)

    monkeypatch.setattr(
        muse_oauth_mod,
        "get_oauth_tokens",
        create_autospec(oauth_tokens_db.get_oauth_tokens, side_effect=_fake_get_oauth_tokens),
    )
    monkeypatch.setattr(
        muse_oauth_mod,
        "get_muse_cached_meta",
        create_autospec(muse_oauth_mod.get_muse_cached_meta, return_value=None),
    )

    mc = _make_autospec_mc()
    res = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        muse_oauth_mod.MUSE_PROVIDER,
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        actor_custom_providers=frozenset(),
    )
    assert res == pc_mod.CredentialOwner(
        owner_kind="team",
        owner_user_id=COMPANY_SYSTEM_USER_ID,
        billing_type="oauth",
        holding_provider=muse_oauth_mod.MUSE_PROVIDER,
    )

    # Once Alice renews her personal Muse key, personal wins.
    rows[ALICE_ID] = {**rows[ALICE_ID], "expires_at": now + timedelta(days=10)}
    res_valid = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        muse_oauth_mod.MUSE_PROVIDER,
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        actor_custom_providers=frozenset(),
    )
    assert res_valid == pc_mod.CredentialOwner(
        owner_kind="personal",
        owner_user_id=ALICE_ID,
        billing_type="oauth",
        holding_provider=muse_oauth_mod.MUSE_PROVIDER,
    )


@pytest.mark.asyncio
async def test_muse_team_get_valid_token_preserves_check_order_and_token_getter_contract(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Repro #3: Muse team get_valid_token keeps its original invalidation diagnostic
    and needs_reauth_at behavior, and SubscriptionProvider.token_getter keeps its 1-arg signature."""
    from src.server.services.oauth_providers import SUBSCRIPTIONS

    muse_sub = SUBSCRIPTIONS[muse_oauth_mod.MUSE_PROVIDER]
    assert muse_sub.token_getter is not None
    assert list(inspect.signature(muse_sub.token_getter).parameters) == ["user_id"]

    now = datetime.now(timezone.utc)
    monkeypatch.setattr(
        cred_mod,
        "credential_user_id",
        create_autospec(cred_mod.credential_user_id, side_effect=lambda uid: COMPANY_SYSTEM_USER_ID),
    )
    monkeypatch.setattr(
        muse_oauth_mod,
        "get_muse_cached_meta",
        create_autospec(muse_oauth_mod.get_muse_cached_meta, return_value=None),
    )

    # 1. client_attestation_denied row sets BOTH account_id=invalid AND needs_reauth_at:
    #    team get_valid_token must still hit is_invalidated_muse_token and log the diagnostic.
    banned_row = {
        "access_token": "muse-banned",
        "refresh_token": "",
        "account_id": muse_oauth_mod.MUSE_INVALID_ACCOUNT_ID,
        "email": "team@example.com",
        "plan_type": "muse",
        "expires_at": now + timedelta(days=30),
        "updated_at": now,
        "needs_reauth_at": now,
        "last_error_code": "client_attestation_denied",
    }
    monkeypatch.setattr(
        muse_oauth_mod,
        "get_oauth_tokens",
        create_autospec(oauth_tokens_db.get_oauth_tokens, return_value=banned_row),
    )
    with caplog.at_level("WARNING"):
        assert await muse_oauth_mod.get_valid_token(ALICE_ID) is None
    assert "marked invalid" in caplog.text

    # 2. Minted, non-expired row with only needs_reauth_at keeps pre-change team behavior.
    flagged_minted_row = {
        **banned_row,
        "account_id": muse_oauth_mod.MUSE_API_KEY_ACCOUNT_ID,
        "access_token": "muse-live-token",
    }
    monkeypatch.setattr(
        muse_oauth_mod,
        "get_oauth_tokens",
        create_autospec(oauth_tokens_db.get_oauth_tokens, return_value=flagged_minted_row),
    )
    tok = await muse_oauth_mod.get_valid_token(ALICE_ID)
    assert tok is not None
    assert tok["access_token"] == "muse-live-token"


@pytest.mark.asyncio
async def test_resolve_owner_byok_reuses_walk_byok_candidates_and_matches_selected_key_repro(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repro #1: team has `z-ai`, member only has `z-ai-cn` with `base_url`; requesting `z-ai`
    must attribute to personal (`z-ai-cn`) AND select Alice's `z-ai-cn` key (never team's `z-ai`)."""
    assert not hasattr(pc_mod, "_match_byok_candidate")
    assert not hasattr(pc_mod.DualKeyByokCache, "to_single_key_view")

    mc = _make_autospec_mc(
        provider_info={"z-ai": {}, "z-ai-cn": {"own_api_key": True}},
        parent_map={"z-ai-cn": "z-ai"},
        children_map={"z-ai": ["z-ai-cn"]},
        shares_map={
            ("z-ai", "z-ai"): True,
            ("z-ai", "z-ai-cn"): False,
            ("z-ai-cn", "z-ai-cn"): True,
            ("z-ai-cn", "z-ai"): False,
        },
    )

    alice_cn_key = {"api_key": "alice-cn-k", "base_url": "https://alice.example/v1"}
    team_zai_key = {"api_key": "team-zai-k", "base_url": None}

    async def _fetch(
        user_id: str,
        providers: list[str],
        *,
        owner_user_id: str | None = None,
        conn: Any = None,
    ) -> dict[str, dict[str, Any]]:
        if owner_user_id == ALICE_ID:
            return {"z-ai-cn": alice_cn_key} if "z-ai-cn" in providers else {}
        if owner_user_id == COMPANY_SYSTEM_USER_ID:
            return {"z-ai": team_zai_key} if "z-ai" in providers else {}
        return {}

    real_get_byok_configs = api_keys_db.get_byok_configs_for_providers
    fetch_mock = create_autospec(real_get_byok_configs, side_effect=_fetch)
    monkeypatch.setattr(api_keys_db, "get_byok_configs_for_providers", fetch_mock)
    monkeypatch.setattr(pc_mod, "get_byok_configs_for_providers", fetch_mock)

    cache = await pc_mod.prefetch_dual_key_byok_cache(
        ALICE_ID,
        ["z-ai", "z-ai-cn"],
        team_owner_id=COMPANY_SYSTEM_USER_ID,
    )

    # Zero DB calls during resolve_credential_owner and downstream walk_byok_candidates.
    no_db_spy = create_autospec(real_get_byok_configs)
    monkeypatch.setattr(api_keys_db, "get_byok_configs_for_providers", no_db_spy)

    owner = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        "z-ai",
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        actor_custom_providers=frozenset(),
        byok_cache=cache,
    )
    assert owner == pc_mod.CredentialOwner(
        owner_kind="personal",
        owner_user_id=ALICE_ID,
        billing_type="byok",
        holding_provider="z-ai-cn",
        byok_config=alice_cn_key,
    )
    # Downstream selection via walk_byok_candidates on the resolved owner's cache
    # produces the exact same key and holding_provider.
    selected_cfg, selected_holding = await byok_mod.walk_byok_candidates(
        owner.owner_user_id,
        "z-ai",
        mc,
        _byok_cache=cache.for_owner(owner.owner_user_id),
        owner_user_id=owner.owner_user_id,
    )
    assert selected_cfg == alice_cn_key == owner.byok_config
    assert selected_holding == "z-ai-cn" == owner.holding_provider
    no_db_spy.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_owner_byok_key_fits_rejects_incompatible_personal_and_falls_back_to_team(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mc = _make_autospec_mc(
        provider_info={"z-ai": {}, "z-ai-cn": {"own_api_key": True}},
        parent_map={"z-ai-cn": "z-ai"},
        children_map={"z-ai": ["z-ai-cn"]},
        shares_map={("z-ai-cn", "z-ai-cn"): True, ("z-ai-cn", "z-ai"): False},
    )

    async def _fetch(
        user_id: str,
        providers: list[str],
        *,
        owner_user_id: str | None = None,
        conn: Any = None,
    ) -> dict[str, dict[str, Any]]:
        if owner_user_id == ALICE_ID:
            return {"z-ai": {"api_key": "alice-k", "base_url": None}}
        if owner_user_id == COMPANY_SYSTEM_USER_ID:
            return {"z-ai-cn": {"api_key": "team-cn-k", "base_url": None}}
        return {}

    monkeypatch.setattr(
        api_keys_db,
        "get_byok_configs_for_providers",
        create_autospec(api_keys_db.get_byok_configs_for_providers, side_effect=_fetch),
    )
    res = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        "z-ai-cn",
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        actor_custom_providers=frozenset(),
    )
    assert res == pc_mod.CredentialOwner(
        owner_kind="team",
        owner_user_id=COMPANY_SYSTEM_USER_ID,
        billing_type="byok",
        holding_provider="z-ai-cn",
        byok_config={"api_key": "team-cn-k", "base_url": None},
    )


@pytest.mark.asyncio
async def test_resolve_owner_byok_isolated_coding_plan_and_platform_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mc = _make_autospec_mc(
        provider_info={
            "z-ai": {},
            "z-ai-coding": {"access_type": "coding_plan"},
        },
        parent_map={"z-ai-coding": "z-ai"},
        children_map={"z-ai": ["z-ai-coding"]},
        shares_map={("z-ai-coding", "z-ai-coding"): True, ("z-ai-coding", "z-ai"): True},
    )

    seen_candidates: list[tuple[str | None, list[str]]] = []

    async def _fetch(
        user_id: str,
        providers: list[str],
        *,
        owner_user_id: str | None = None,
        conn: Any = None,
    ) -> dict[str, dict[str, Any]]:
        seen_candidates.append((owner_user_id, list(providers)))
        return {}

    monkeypatch.setattr(
        api_keys_db,
        "get_byok_configs_for_providers",
        create_autospec(api_keys_db.get_byok_configs_for_providers, side_effect=_fetch),
    )
    res = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        "z-ai-coding",
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        actor_custom_providers=frozenset(),
    )
    assert res == pc_mod.CredentialOwner(
        owner_kind="team",
        owner_user_id=COMPANY_SYSTEM_USER_ID,
        billing_type="platform",
        holding_provider=None,
    )
    assert seen_candidates == [
        (ALICE_ID, ["z-ai-coding"]),
        (COMPANY_SYSTEM_USER_ID, ["z-ai-coding"]),
    ]


# ==================== DualKeyByokCache & Egress Scope ====================


@pytest.mark.asyncio
async def test_dual_key_byok_cache_isolates_per_owner_caches_with_zero_extra_db_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, executed = _make_autospec_conn(
        fetchall_queue=[
            [{"provider": "openai", "api_key": "sk-alice", "base_url": None}],
            [
                {"provider": "openai", "api_key": "sk-team", "base_url": "https://team.example"},
                {"provider": "anthropic", "api_key": "ak-team", "base_url": None},
            ],
        ]
    )
    cache = await pc_mod.prefetch_dual_key_byok_cache(
        ALICE_ID,
        ["openai", "anthropic", "deepseek"],
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        conn=conn,
    )
    assert len(executed) == 2
    assert cache.get_for_owner(ALICE_ID, "openai") == (True, {"api_key": "sk-alice", "base_url": None})
    assert cache.get_for_owner(COMPANY_SYSTEM_USER_ID, "openai") == (
        True,
        {"api_key": "sk-team", "base_url": "https://team.example"},
    )
    assert cache.get_for_owner(ALICE_ID, "anthropic") == (True, None)
    assert cache.get_for_owner(ALICE_ID, "unprefetched") == (False, None)
    assert cache.for_owner(ALICE_ID) == {
        "openai": {"api_key": "sk-alice", "base_url": None},
        "anthropic": None,
        "deepseek": None,
    }
    assert cache.for_owner(COMPANY_SYSTEM_USER_ID) == {
        "openai": {"api_key": "sk-team", "base_url": "https://team.example"},
        "anthropic": {"api_key": "ak-team", "base_url": None},
        "deepseek": None,
    }

    mc = _make_autospec_mc(provider_info={"openai": {}, "anthropic": {}})
    byok_spy = create_autospec(api_keys_db.get_byok_configs_for_providers)
    monkeypatch.setattr(api_keys_db, "get_byok_configs_for_providers", byok_spy)

    r_personal = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        "openai",
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        actor_custom_providers=frozenset(),
        byok_cache=cache,
    )
    r_team = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        "anthropic",
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        actor_custom_providers=frozenset(),
        byok_cache=cache,
    )
    assert r_personal.owner_kind == "personal"
    assert r_personal.owner_user_id == ALICE_ID
    assert r_personal.byok_config == {"api_key": "sk-alice", "base_url": None}
    assert r_team.owner_kind == "team"
    assert r_team.owner_user_id == COMPANY_SYSTEM_USER_ID
    assert r_team.byok_config == {"api_key": "ak-team", "base_url": None}
    byok_spy.assert_not_called()


def test_egress_scope_context_nesting_and_validation() -> None:
    assert pc_mod.resolve_egress_scope() == "team"
    with pc_mod.egress_scope_context("personal") as outer:
        assert outer == "personal"
        assert pc_mod.resolve_egress_scope() == "personal"
        with pc_mod.egress_scope_context("team") as inner:
            assert inner == "team"
            assert pc_mod.resolve_egress_scope() == "team"
        assert pc_mod.resolve_egress_scope() == "personal"
    assert pc_mod.resolve_egress_scope() == "team"

    with pytest.raises(ValueError, match="Invalid credential_scope"):
        with pc_mod.egress_scope_context("invalid"):  # type: ignore[arg-type]
            pass


# ==================== Personal Credential CRUD (Reusing Existing Storage) ====================


@pytest.mark.asyncio
async def test_personal_api_key_crud_reuses_existing_api_keys_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ensure team credential holder folding is never invoked for direct owner_user_id writes/reads.
    holder_spy = create_autospec(api_keys_db.credential_user_id)
    monkeypatch.setattr(api_keys_db, "credential_user_id", holder_spy)
    resolve_holder_spy = create_autospec(
        api_keys_db.resolve_credential_write_holder,
        wraps=api_keys_db.resolve_credential_write_holder,
    )
    monkeypatch.setattr(api_keys_db, "resolve_credential_write_holder", resolve_holder_spy)

    conn, executed = _make_autospec_conn(fetchone_queue=[{"byok_enabled": True}])
    await api_keys_db.upsert_api_key(
        ALICE_ID,
        "openai",
        "sk-personal-123",
        base_url="https://api.openai.com/v1",
        conn=conn,
        owner_user_id=ALICE_ID,
    )
    await api_keys_db.set_byok_enabled(
        ALICE_ID, True, conn=conn, owner_user_id=ALICE_ID
    )
    assert len(executed) == 2
    insert_sql, insert_params = executed[0]
    assert "INSERT INTO user_api_keys" in insert_sql
    assert insert_params[0] == ALICE_ID
    assert insert_params[1] == "openai"
    update_sql, update_params = executed[1]
    assert "UPDATE users SET byok_enabled = %s" in update_sql
    assert update_params == (True, ALICE_ID)

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.server.app import api_keys as api_keys_router
    from src.server.utils import api as api_utils

    svc_tok = "svc-tok-step1-test-0123456789abcdef"
    monkeypatch.setattr(api_utils, "_SERVICE_TOKEN", svc_tok)
    upsert_spy = create_autospec(api_keys_router.upsert_api_key)
    monkeypatch.setattr(api_keys_router, "upsert_api_key", upsert_spy)
    test_app = FastAPI()
    test_app.include_router(api_keys_router.router)
    with TestClient(test_app) as client:
        resp = client.put(
            "/api/v1/users/me/api-keys",
            headers={
                "X-Service-Token": svc_tok,
                "X-User-Id": COMPANY_SYSTEM_USER_ID,
            },
            json={"api_keys": {"openai": "sk-bad"}, "byok_enabled": True},
        )
    assert resp.status_code == 401
    upsert_spy.assert_not_called()

    updated = await api_keys_db.update_base_url(
        ALICE_ID,
        "openai",
        "https://custom.example/v1",
        conn=conn,
        owner_user_id=ALICE_ID,
    )
    assert updated is True
    assert executed[2][1] == ("https://custom.example/v1", ALICE_ID, "openai")

    await api_keys_db.delete_api_key(
        ALICE_ID, "openai", conn=conn, owner_user_id=ALICE_ID
    )
    assert executed[3][1] == (ALICE_ID, "openai")

    holder_spy.assert_not_called()
    assert not any("dalton_user_roles" in sql for sql, _ in executed)


@pytest.mark.asyncio
async def test_personal_oauth_crud_reuses_connection_change_lock_and_existing_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holder_spy = create_autospec(oauth_tokens_db.credential_user_id)
    monkeypatch.setattr(oauth_tokens_db, "credential_user_id", holder_spy)
    resolve_holder_spy = create_autospec(
        oauth_tokens_db.resolve_credential_write_holder,
        wraps=oauth_tokens_db.resolve_credential_write_holder,
    )
    monkeypatch.setattr(oauth_tokens_db, "resolve_credential_write_holder", resolve_holder_spy)
    inv_cache_spy = create_autospec(oauth_tokens_db.invalidate_oauth_active_cache, return_value=None)
    monkeypatch.setattr(oauth_tokens_db, "invalidate_oauth_active_cache", inv_cache_spy)

    conn, executed = _make_autospec_conn(
        fetchone_queue=[
            {
                "access_token": "acc-1",
                "refresh_token": "ref-1",
                "account_id": "acct-1",
                "email": "alice@example.com",
                "plan_type": "pro",
                "expires_at": None,
                "updated_at": datetime.now(timezone.utc),
                "needs_reauth_at": None,
                "last_error_code": None,
            }
        ]
    )

    @asynccontextmanager
    async def _fake_get_db(conn: Any = None):
        yield conn if conn is not None else db_conn

    db_conn = conn
    monkeypatch.setattr(
        oauth_tokens_db,
        "get_db_connection",
        create_autospec(oauth_tokens_db.get_db_connection, side_effect=_fake_get_db),
    )

    # Without external conn: acquires pg_advisory_xact_lock via upstream connection_change
    # on ALICE_ID (not holder) and invalidates cache for ALICE_ID.
    async with pc_mod.personal_oauth_connection_change(ALICE_ID, "codex-oauth") as tx_conn:
        await oauth_tokens_db.upsert_oauth_tokens(
            ALICE_ID,
            "codex-oauth",
            "acc-1",
            "ref-1",
            "acct-1",
            email="alice@example.com",
            plan_type="pro",
            conn=tx_conn,
            owner_user_id=ALICE_ID,
        )
    assert "pg_advisory_xact_lock" in executed[0][0]
    assert "INSERT INTO user_oauth_tokens" in executed[1][0]
    assert executed[1][1][0] == ALICE_ID
    assert executed[1][1][1] == "codex-oauth"
    inv_cache_spy.assert_awaited_once_with(ALICE_ID, owner_user_id=ALICE_ID)

    # Reading via upstream get_oauth_tokens(..., owner_user_id=ALICE_ID) bypasses holder folding.
    row = await oauth_tokens_db.get_oauth_tokens(
        ALICE_ID, "codex-oauth", owner_user_id=ALICE_ID, conn=conn
    )
    assert row is not None
    assert row["access_token"] == "acc-1"
    assert executed[2][1][-2:] == (ALICE_ID, "codex-oauth")

    # Disconnect acquires the exact same connection_change advisory lock.
    async with pc_mod.personal_oauth_connection_change(ALICE_ID, "codex-oauth") as tx_conn:
        await oauth_tokens_db.delete_oauth_tokens(
            ALICE_ID, "codex-oauth", conn=tx_conn, owner_user_id=ALICE_ID
        )
    assert "pg_advisory_xact_lock" in executed[3][0]
    assert executed[3][1] == executed[0][1]  # same advisory_key("OAUTH", ALICE_ID, "codex-oauth")
    assert "DELETE FROM user_oauth_tokens" in executed[4][0]
    assert executed[4][1] == (ALICE_ID, "codex-oauth")

    with pytest.raises(ValueError, match="company system"):
        async with pc_mod.personal_oauth_connection_change(COMPANY_SYSTEM_USER_ID, "codex-oauth"):
            pass

    holder_spy.assert_not_called()
    assert not any("dalton_user_roles" in sql for sql, _ in executed)


@pytest.mark.asyncio
async def test_is_user_custom_provider_reuses_upstream_custom_provider_and_ignores_preferred_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repro #4: a member who only saved preferred_model (no custom_providers) must NOT
    be classified as owning a personal custom provider."""
    conn, _ = _make_autospec_conn()
    prefs_mock = create_autospec(
        pc_mod.get_user_preferences,
        return_value={"model_preference": {"preferred_model": "gpt-4o"}},
    )
    monkeypatch.setattr(pc_mod, "get_user_preferences", prefs_mock)

    assert await pc_mod.is_user_custom_provider(ALICE_ID, "preferred_model", conn=conn) is False
    prefs_mock.assert_awaited_once_with(ALICE_ID, cached=False, conn=conn)

    # Full resolve_credential_owner must not treat 'preferred_model' as a personal custom endpoint.
    monkeypatch.setattr(
        api_keys_db,
        "get_byok_configs_for_providers",
        create_autospec(api_keys_db.get_byok_configs_for_providers, return_value={}),
    )
    mc = _make_autospec_mc(provider_info={"preferred_model": {}})
    owner = await pc_mod.resolve_credential_owner(
        ALICE_ID,
        "preferred_model",
        model_config=mc,
        team_owner_id=COMPANY_SYSTEM_USER_ID,
        conn=conn,
    )
    assert owner.is_custom_provider is False
    assert owner.owner_kind == "team"

    # When custom_providers actually defines 'my-proxy', upstream custom_provider matches it.
    prefs_mock.return_value = {
        "model_preference": {
            "preferred_model": "gpt-4o",
            "custom_providers": [{"name": "my-proxy"}, {"name": "local-vllm"}],
        }
    }
    assert await pc_mod.is_user_custom_provider(ALICE_ID, "my-proxy", conn=conn) is True
    assert await pc_mod.is_user_custom_provider(ALICE_ID, "preferred_model", conn=conn) is False


# ==================== credentials.py Step 1 Prep ====================


def test_credentials_team_owner_and_single_scope_validator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not hasattr(cred_mod, "resolve_team_credential_write_owner")
    assert not hasattr(pc_mod, "normalize_credential_scope")
    assert pc_mod.validate_credential_scope is cred_mod.validate_credential_scope

    auth_mock = create_autospec(cred_mod.is_dalton_auth_enabled, return_value=True)
    monkeypatch.setattr(cred_mod, "is_dalton_auth_enabled", auth_mock)
    assert cred_mod.get_team_credential_owner_id() == COMPANY_SYSTEM_USER_ID
    assert cred_mod.credential_check_user_ids(ALICE_ID) == [ALICE_ID, COMPANY_SYSTEM_USER_ID]
    assert cred_mod.credential_check_user_ids(COMPANY_SYSTEM_USER_ID) == [COMPANY_SYSTEM_USER_ID]

    auth_mock.return_value = False
    assert cred_mod.get_team_credential_owner_id() is None
    assert cred_mod.credential_check_user_ids(ALICE_ID) == [ALICE_ID]


def test_enforce_shared_byok_endpoint_policy_validates_credential_scope_strictly() -> None:
    # Personal scope is always a no-op even with custom endpoint overrides.
    cred_mod.enforce_shared_byok_endpoint_policy(
        user_id=BOB_ID,
        model_name="gpt-4o",
        byok_config={"api_key": "k", "base_url": "https://personal.example"},
        base_url="https://other.example",
        manifest_base_url="https://api.openai.com/v1",
        credential_scope="personal",
    )

    # Team scope enforces endpoint pinning even without holder lookup.
    with pytest.raises(HTTPException) as exc_info:
        cred_mod.enforce_shared_byok_endpoint_policy(
            user_id=BOB_ID,
            model_name="gpt-4o",
            byok_config={"api_key": "k", "base_url": None},
            base_url="https://evil.example/v1",
            manifest_base_url="https://api.openai.com/v1",
            credential_scope="team",
        )
    assert exc_info.value.status_code == 400

    # Repro #4: invalid credential_scope must raise ValueError (same validator as ledger/budget).
    with pytest.raises(ValueError, match="Invalid credential_scope"):
        cred_mod.enforce_shared_byok_endpoint_policy(
            user_id=BOB_ID,
            model_name="gpt-4o",
            byok_config={"api_key": "k", "base_url": None},
            base_url="https://evil.example/v1",
            manifest_base_url="https://api.openai.com/v1",
            credential_scope="bogus",
        )


# ==================== database/budget.py Step 1 Prep ====================


@pytest.mark.asyncio
async def test_budget_config_personal_api_daily_cap_read_write() -> None:
    now = datetime.now(timezone.utc)
    conn, executed = _make_autospec_conn(
        fetchone_queue=[
            {
                "user_id": ALICE_ID,
                "daily_cap_usd": Decimal("10"),
                "notional_daily_cap_usd": None,
                "default_task_cap_usd": None,
                "unattended_cash_daily_cap_usd": None,
                "personal_api_daily_cap_usd": Decimal("5.500000"),
                "updated_at": now,
            },
            {
                "user_id": ALICE_ID,
                "daily_cap_usd": Decimal("10"),
                "notional_daily_cap_usd": None,
                "default_task_cap_usd": None,
                "unattended_cash_daily_cap_usd": None,
                "personal_api_daily_cap_usd": Decimal("5.500000"),
                "updated_at": now,
            },
        ]
    )
    saved = await budget_db.upsert_budget_config(
        ALICE_ID,
        Decimal("10"),
        None,
        personal_api_daily_cap_usd=Decimal("5.500000"),
        conn=conn,
    )
    assert saved["personal_api_daily_cap_usd"] == Decimal("5.500000")
    assert "personal_api_daily_cap_usd = EXCLUDED.personal_api_daily_cap_usd" in executed[0][0]

    fetched = await budget_db.fetch_budget_config(conn, ALICE_ID)
    assert fetched is not None
    assert fetched["personal_api_daily_cap_usd"] == Decimal("5.500000")
    assert "personal_api_daily_cap_usd" in executed[1][0]


@pytest.mark.asyncio
async def test_budget_personal_api_spend_and_journal_scope_queries() -> None:
    day_start = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)
    day_end = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)

    conn, executed = _make_autospec_conn(
        fetchone_queue=[
            {"personal_api_usd": Decimal("1.250000")},
            {"personal_journal_cash_usd": Decimal("0.350000")},
            {"has_unpriced": True},
        ]
    )
    summary = await budget_db.fetch_personal_api_spend_today(
        conn, ALICE_ID, day_start, day_end
    )
    assert summary == {
        "conversation_usd": Decimal("1.250000"),
        "journal_usd": Decimal("0.350000"),
        "total_usd": Decimal("1.600000"),
        "has_unpriced": True,
    }
    assert "dalton_personal_api_usd" in executed[0][0]
    assert "a.billing_type = 'byok'" in executed[1][0]
    assert "a.credential_scope = 'personal'" in executed[1][0]
    assert "unpriced" in executed[1][0]
    assert "pricing_failed" in executed[1][0]

    # fetch_journal_cash_today defaults to team scope and validates invalid scopes.
    conn_team, exec_team = _make_autospec_conn(fetchone_queue=[{"journal_cash_usd": Decimal("2.0")}])
    team_cash = await budget_db.fetch_journal_cash_today(conn_team, day_start, day_end, user_id=ALICE_ID)
    assert team_cash == Decimal("2.0")
    assert "COALESCE(a.credential_scope, 'team') = 'team'" in exec_team[0][0]

    with pytest.raises(ValueError, match="Invalid credential_scope"):
        await budget_db.fetch_journal_cash_today(
            conn_team, day_start, day_end, user_id=ALICE_ID, credential_scope="bogus"
        )


# ==================== database/llm_journal.py Step 1 Prep ====================


def test_llm_journal_cold_import_has_no_circular_import() -> None:
    """Repro #1: cold process importing src.dalton.database.llm_journal must succeed
    without hitting a personal_credentials -> subscriptions -> oauth_providers cycle."""
    proc = subprocess.run(
        [sys.executable, "-c", "import src.dalton.database.llm_journal"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.asyncio
async def test_llm_journal_claim_complete_and_window_write_and_filter_credential_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        journal_db,
        "is_team_credential_sharing_enabled",
        create_autospec(journal_db.is_team_credential_sharing_enabled, return_value=False),
    )
    conn_claim, exec_claim = _make_autospec_conn(
        fetchone_queue=[{"invocation_id": "inv-1", "credential_scope": "personal", "state": "pending", "attempt": 1}]
    )
    action, row = await journal_db.claim_journal_invocation(
        invocation_id="inv-1",
        user_id=ALICE_ID,
        scope_ref="thread:t1",
        purpose="summary",
        model_key="gpt-4o",
        provider="openai",
        billing_type="byok",
        request_hash="h1",
        credential_scope="personal",
        conn=conn_claim,
    )
    assert action == "claimed"
    assert row["credential_scope"] == "personal"
    assert "credential_scope" in exec_claim[0][0]
    assert "personal" in exec_claim[0][1]

    conn_done, exec_done = _make_autospec_conn(
        fetchone_queue=[
            {"state": "pending", "attempt": 1, "credential_scope": "personal"},
            {"invocation_id": "inv-1", "state": "done", "credential_scope": "personal"},
        ],
        fetchall_queue=[[]],
    )
    await journal_db.complete_journal_done(
        "inv-1",
        attempt=1,
        response={"ok": True},
        cash_usd=Decimal("0.12"),
        provider="openai",
        billing_type="byok",
        credential_scope="personal",
        conn=conn_done,
    )
    done_sql, done_params = exec_done[2]
    assert "credential_scope = COALESCE(%s, credential_scope)" in done_sql
    assert "CASE WHEN j.attempt" not in done_sql
    assert "COALESCE(r.credential_scope, j.credential_scope, 'team')" not in done_sql
    records = json.loads(done_params[-3])
    assert records[0]["credential_scope"] == "personal"

    conn_fail, exec_fail = _make_autospec_conn(
        fetchone_queue=[
            {"state": "pending", "attempt": 1, "credential_scope": "personal"},
            {"invocation_id": "inv-2", "state": "failed", "credential_scope": "personal"},
        ],
        fetchall_queue=[[]],
    )
    await journal_db.complete_journal_failed(
        "inv-2",
        attempt=1,
        error_kind="parse_error",
        error_text="bad json",
        cash_usd=Decimal("0.04"),
        provider="openai",
        billing_type="byok",
        credential_scope="personal",
        conn=conn_fail,
    )
    fail_sql, fail_params = exec_fail[2]
    assert "CASE WHEN j.attempt" not in fail_sql
    assert "COALESCE(r.credential_scope, j.credential_scope, 'team')" not in fail_sql
    fail_records = json.loads(fail_params[-3])
    assert fail_records[0]["credential_scope"] == "personal"

    day_start = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)
    day_end = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)
    conn_win, exec_win = _make_autospec_conn(
        fetchall_queue=[[{"invocation_id": "inv-1", "credential_scope": "personal"}]]
    )
    rows = await journal_db.fetch_journal_rows_in_window(
        day_start, day_end, user_id=ALICE_ID, credential_scope="personal", conn=conn_win
    )
    assert rows == [{"invocation_id": "inv-1", "credential_scope": "personal"}]
    assert "COALESCE(a.credential_scope, 'team') = 'personal'" in exec_win[0][0]


@pytest.mark.asyncio
async def test_llm_journal_late_settlement_after_team_takeover_preserves_attempt_personal_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repro #5: attempt 1 claimed under personal, times out and is taken over as attempt 2
    under team; settling attempt 1 late (done OR failed) without passing credential_scope
    must keep attempt 1's own recorded 'personal' scope instead of taking parent's 'team'."""
    monkeypatch.setattr(
        journal_db,
        "is_team_credential_sharing_enabled",
        create_autospec(journal_db.is_team_credential_sharing_enabled, return_value=False),
    )

    # Step 1: Attempt 1 claimed with personal scope.
    stale_claimed_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    conn_claim1, exec_claim1 = _make_autospec_conn(
        fetchone_queue=[
            {
                "invocation_id": "inv-takeover",
                "state": "pending",
                "attempt": 1,
                "credential_scope": "personal",
                "claimed_at": stale_claimed_at,
                "request_hash": "h-takeover",
            }
        ]
    )
    action1, row1 = await journal_db.claim_journal_invocation(
        invocation_id="inv-takeover",
        user_id=ALICE_ID,
        scope_ref="thread:t1",
        purpose="summary",
        model_key="gpt-4o",
        provider="openai",
        billing_type="byok",
        request_hash="h-takeover",
        credential_scope="personal",
        conn=conn_claim1,
    )
    assert action1 == "claimed"
    assert row1["credential_scope"] == "personal"

    # Step 2: Stale timeout -> attempt 2 reclaims with DEFAULT credential_scope (omitted)
    # and must explicitly write credential_scope = 'team' (never inherit attempt 1's 'personal').
    conn_claim2, exec_claim2 = _make_autospec_conn(
        fetchone_queue=[
            None,  # INSERT ON CONFLICT DO NOTHING -> conflict
            {
                "invocation_id": "inv-takeover",
                "state": "pending",
                "attempt": 1,
                "credential_scope": "personal",
                "claimed_at": stale_claimed_at,
                "request_hash": "h-takeover",
            },
            {
                "invocation_id": "inv-takeover",
                "state": "pending",
                "attempt": 2,
                "credential_scope": "team",
                "request_hash": "h-takeover",
            },
        ]
    )
    action2, row2 = await journal_db.claim_journal_invocation(
        invocation_id="inv-takeover",
        user_id=ALICE_ID,
        scope_ref="thread:t1",
        purpose="summary",
        model_key="gpt-4o",
        provider="openai",
        billing_type="byok",
        request_hash="h-takeover",
        stale_after_s=60,
        resend_indeterminate=True,
        conn=conn_claim2,
    )
    assert action2 == "claimed"
    assert row2["attempt"] == 2
    assert row2["credential_scope"] == "team"
    # Takeover CTE wrote attempt 1 placeholder carrying p.credential_scope ('personal')
    # and explicitly reset parent dalton_llm_journal.credential_scope = 'team'.
    assert "COALESCE(p.credential_scope, 'team')" in exec_claim2[2][0]
    assert "credential_scope = 'team'" in exec_claim2[2][0]

    # Existing placeholder row written by takeover for attempt 1 (while parent is now attempt=2, 'team').
    attempt1_placeholder = {
        "attempt": 1,
        "call_seq": 1,
        "cash_usd": Decimal("0"),
        "notional_usd": Decimal("0"),
        "usage_known": False,
        "unknown_usage_calls": 1,
        "usage": {"usage_known": False, "unknown_usage_calls": 1},
        "credential_scope": "personal",
    }

    # Step 3a: Late complete_journal_done for attempt 1 WITHOUT credential_scope -> stays personal
    # (including a second call_seq=2 belonging to the same attempt 1), resolved solely by
    # _plan_attempt_settlement with no CASE / subquery scope fallback in SQL.
    conn_late_done, exec_late_done = _make_autospec_conn(
        fetchone_queue=[{"state": "pending", "attempt": 2, "credential_scope": "team"}, None],
        fetchall_queue=[[attempt1_placeholder]],
    )
    late_done_res = await journal_db.complete_journal_done(
        "inv-takeover",
        attempt=1,
        response={"ok": True},
        cash_usd=Decimal("0.30"),
        provider="openai",
        billing_type="byok",
        call_records=[
            {"call_seq": 1, "cash_usd": Decimal("0.20"), "usage": {"input_tokens": 100}},
            {"call_seq": 2, "cash_usd": Decimal("0.10"), "usage": {"input_tokens": 50}},
        ],
        conn=conn_late_done,
    )
    assert late_done_res is None  # parent belongs to attempt 2
    assert "credential_scope" in exec_late_done[1][0]
    done_sql, done_params = exec_late_done[2]
    assert "FROM dalton_llm_journal_attempts a0" not in done_sql
    assert "CASE WHEN j.attempt" not in done_sql
    done_records = json.loads(done_params[-3])
    assert [r["credential_scope"] for r in done_records] == ["personal", "personal"]

    # Step 3b: Late complete_journal_failed for attempt 1 WITHOUT credential_scope -> stays personal.
    conn_late_fail, exec_late_fail = _make_autospec_conn(
        fetchone_queue=[{"state": "pending", "attempt": 2, "credential_scope": "team"}, None],
        fetchall_queue=[[attempt1_placeholder]],
    )
    late_fail_res = await journal_db.complete_journal_failed(
        "inv-takeover",
        attempt=1,
        error_kind="parse_error",
        error_text="bad json",
        cash_usd=Decimal("0.15"),
        provider="openai",
        billing_type="byok",
        conn=conn_late_fail,
    )
    assert late_fail_res is None
    fail_sql, fail_params = exec_late_fail[2]
    assert "FROM dalton_llm_journal_attempts a0" not in fail_sql
    assert "CASE WHEN j.attempt" not in fail_sql
    fail_records = json.loads(fail_params[-3])
    assert fail_records[0]["credential_scope"] == "personal"

    # Step 4: Attempt 2 (reclaimed with default scope -> parent credential_scope='team')
    # settling without credential_scope resolves directly to 'team' in _plan_attempt_settlement
    # and does NOT inherit attempt 1's 'personal'.
    conn_att2_done, exec_att2_done = _make_autospec_conn(
        fetchone_queue=[
            {"state": "pending", "attempt": 2, "credential_scope": "team"},
            {"invocation_id": "inv-takeover", "state": "done", "credential_scope": "team"},
        ],
        fetchall_queue=[[attempt1_placeholder]],
    )
    att2_row = await journal_db.complete_journal_done(
        "inv-takeover",
        attempt=2,
        response={"ok": True},
        cash_usd=Decimal("0.22"),
        provider="openai",
        billing_type="byok",
        conn=conn_att2_done,
    )
    assert att2_row is not None
    assert att2_row["credential_scope"] == "team"
    att2_records = json.loads(exec_att2_done[2][1][-3])
    assert att2_records[0]["credential_scope"] == "team"

    # Step 5: Initial settlement of attempt 1 (personal parent, no prior attempt rows,
    # omitted credential_scope) resolves directly to 'personal' in _plan_attempt_settlement.
    conn_init_done, exec_init_done = _make_autospec_conn(
        fetchone_queue=[
            {"state": "pending", "attempt": 1, "credential_scope": "personal"},
            {"invocation_id": "inv-init", "state": "done", "credential_scope": "personal"},
        ],
        fetchall_queue=[[]],
    )
    await journal_db.complete_journal_done(
        "inv-init",
        attempt=1,
        response={"ok": True},
        cash_usd=Decimal("0.08"),
        provider="openai",
        billing_type="byok",
        conn=conn_init_done,
    )
    init_records = json.loads(exec_init_done[2][1][-3])
    assert init_records[0]["credential_scope"] == "personal"


# ==================== database/members.py Step 1 Prep ====================


@pytest.mark.asyncio
async def test_members_personal_credentials_summary_zero_decrypt_and_excludes_system() -> None:
    conn, executed = _make_autospec_conn(
        fetchall_queue=[
            [
                {"user_id": ALICE_ID, "provider": "claude-oauth", "kind": "oauth"},
                {"user_id": ALICE_ID, "provider": "openai", "kind": "api_key"},
                {"user_id": ALICE_ID, "provider": "openai", "kind": "api_key"},  # deduped
                {"user_id": BOB_ID, "provider": "anthropic", "kind": "api_key"},
            ]
        ]
    )
    summary = await members_db.list_member_personal_credentials_summary(
        [ALICE_ID, BOB_ID, COMPANY_SYSTEM_USER_ID], conn=conn
    )
    assert summary == {
        ALICE_ID: [
            {"provider": "claude-oauth", "kind": "oauth"},
            {"provider": "openai", "kind": "api_key"},
        ],
        BOB_ID: [
            {"provider": "anthropic", "kind": "api_key"},
        ],
    }
    sql_text, sql_params = executed[0]
    assert "pgp_sym_decrypt" not in sql_text.lower()
    assert "api_key," not in sql_text.lower()
    assert "access_token" not in sql_text.lower()
    assert sql_params[0] == COMPANY_SYSTEM_USER_ID
    assert sql_params[1] == [ALICE_ID, BOB_ID]
    assert "claude-code" in sql_params

    # Empty / system-only user_ids short-circuit without touching DB.
    conn_empty, exec_empty = _make_autospec_conn()
    assert await members_db.list_member_personal_credentials_summary(
        [COMPANY_SYSTEM_USER_ID, ""], conn=conn_empty
    ) == {}
    assert exec_empty == []
