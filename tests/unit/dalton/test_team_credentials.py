"""Unit tests for team-shared model credentials (`DALTON-HOOK(team-credentials)`).

All test doubles use `unittest.mock.create_autospec` to preserve function and method signatures.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import create_autospec

import pytest
import redis.asyncio as aioredis
import redis.asyncio as redis_asyncio
from fastapi import HTTPException
from psycopg import AsyncConnection, AsyncCursor

import src.dalton.app.oauth_native as oauth_native_app
import src.dalton.credentials as cred_mod
import src.dalton.database.llm_journal as journal_db
import src.dalton.llm.complete as complete_mod
import src.dalton.llm.providers.antigravity.oauth as agy_oauth_mod
import src.dalton.llm.providers.muse.oauth as muse_oauth_mod
import src.dalton.settings as settings_mod
import src.server.app.api_keys as api_keys_app
import src.server.app.oauth as oauth_app
import src.server.database.api_keys as api_keys_db
import src.server.database.oauth_tokens as oauth_tokens_db
import src.server.database.user as user_db
import src.dalton.app.oauth_native as oauth_native_mod
import src.dalton.llm.providers.claude_oauth.oauth as claude_oauth_mod
import src.server.services.codex_oauth as codex_oauth_mod
import src.server.services.onboarding as onboarding_svc
from src.server.app.api_keys import UpdateApiKeysRequest
from src.server.database.sql_fences import advisory_key
from src.utils.cache.redis_cache import RedisCacheClient

HOLDER_ID = "991a99ad-8ff2-4bd8-bf08-e5963a248798"
TEAM_OWNER_ID = cred_mod.TEAM_CREDENTIAL_OWNER_ID
SECOND_PM_ID = "22222222-2222-4222-8222-222222222222"
MEMBER_ID = "33333333-3333-4333-8333-333333333333"

_ORIG_LOAD_BASE_CONFIG = settings_mod._load_base_dalton_config
_ORIG_GET_DB_CONNECTION = oauth_tokens_db.get_db_connection


@asynccontextmanager
async def _no_key_transaction(_user_id: str, *, owner_user_id: str | None = None):
    """Upstream #646 wraps `update_api_keys` writes in `key_writes`, whose
    transaction needs a live pool; the write functions themselves are mocked
    one by one in these tests (same shape as upstream's `test_api_keys.py`)."""
    del owner_user_id
    yield None


@pytest.fixture(autouse=True)
def _clear_dalton_config_cache():
    settings_mod.get_dalton_config.cache_clear()
    yield
    settings_mod.get_dalton_config.cache_clear()


def _enable_team_sharing(
    monkeypatch: pytest.MonkeyPatch,
    *,
    sharing: str = "team",
    auth_mode: str = "supabase",
    pm_ids: str | None = f"{HOLDER_ID},{SECOND_PM_ID}",
) -> None:
    """Configure environment and DaltonConfig via real env parsing for team credential sharing tests."""
    effective_auth_mode = "oss" if sharing != "team" else auth_mode
    monkeypatch.setenv("HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", effective_auth_mode)
    if pm_ids is None:
        parsed_pms: list[str] = []
    else:
        parsed_pms = [u.strip() for u in pm_ids.split(",") if u.strip()]
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-byok-encryption-key-for-unit-tests")
    settings_mod.get_dalton_config.cache_clear()
    from tests.unit.dalton.conftest import wire_db_roster_doubles

    wire_db_roster_doubles(
        monkeypatch,
        roles_by_id={uid: "admin" for uid in parsed_pms},
        holder_user_id=(parsed_pms[0] if parsed_pms else None) if sharing == "team" else None,
        patch_members_db=False,
    )
    monkeypatch.setattr(settings_mod, "_load_base_dalton_config", _ORIG_LOAD_BASE_CONFIG)
    settings_mod.get_dalton_config.cache_clear()


def _make_autospec_db(
    *,
    fetchone_row: dict[str, Any] | None = None,
    fetchall_rows: list[dict[str, Any]] | None = None,
    rowcount: int = 1,
) -> tuple[Any, Any, list[tuple[str, Any]]]:
    """Build an autospecced `(get_db_connection, cursor, executed_queries)` triple."""
    executed: list[tuple[str, Any]] = []
    cur = create_autospec(AsyncCursor, instance=True)
    next_override: list[Any] = []

    async def _execute(
        query: Any,
        params: Any = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> Any:
        q_str = str(query)
        q_norm = " ".join(q_str.split())
        if "FROM dalton_user_roles" in q_norm and "FOR SHARE" in q_norm:
            uid = str(params[0]) if params else ""
            is_adm = cred_mod._fetch_local_is_admin_sync(uid)
            next_override.clear()
            next_override.append({"tier": "admin"} if is_adm else {"tier": "external"})
            return cur
        next_override.clear()
        executed.append((q_str, params))
        return cur

    async def _fetchone() -> Any:
        if next_override:
            return next_override.pop(0)
        return fetchone_row

    cur.execute.side_effect = _execute
    cur.fetchone.side_effect = _fetchone
    cur.fetchall.return_value = fetchall_rows if fetchall_rows is not None else []
    cur.rowcount = rowcount

    @asynccontextmanager
    async def _cursor_cm(*args: Any, **kwargs: Any):
        yield cur

    @asynccontextmanager
    async def _tx_cm(*args: Any, **kwargs: Any):
        yield None

    conn = create_autospec(AsyncConnection, instance=True)
    conn.cursor.side_effect = _cursor_cm
    conn.transaction.side_effect = _tx_cm

    @asynccontextmanager
    async def _get_db_conn(conn_arg: Any = None):
        yield conn

    autospecced_get_db_conn = create_autospec(
        _ORIG_GET_DB_CONNECTION,
        side_effect=_get_db_conn,
    )
    return autospecced_get_db_conn, cur, executed


# ---------------------------------------------------------------------------
# 1. credential_user_id: 3 cases (off [including unset/empty DALTON_PM_USER_IDS], holder, member)
# ---------------------------------------------------------------------------


def test_credential_user_id_three_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`credential_user_id` covers (1) off (auth=oss), (2) team owner self, and (3) human member/admin in multi-user mode."""
    # Case 1: Single-user oss mode -> sharing off, every user is own owner
    _enable_team_sharing(monkeypatch, sharing="team", auth_mode="oss")
    assert cred_mod.is_team_credential_sharing_enabled() is False
    assert cred_mod.get_team_credential_owner_id() is None
    assert cred_mod.credential_user_id(MEMBER_ID) == MEMBER_ID

    # Case 2 & 3: Multi-user auth (supabase / local) -> team owner is fixed to TEAM_CREDENTIAL_OWNER_ID
    for mode in ("supabase", "local"):
        _enable_team_sharing(monkeypatch, sharing="team", auth_mode=mode)
        assert cred_mod.is_team_credential_sharing_enabled() is True
        assert cred_mod.get_team_credential_owner_id() == TEAM_OWNER_ID
        assert cred_mod.get_team_credential_owner_id() == TEAM_OWNER_ID
        assert cred_mod.credential_user_id(TEAM_OWNER_ID) == TEAM_OWNER_ID
        assert cred_mod.credential_user_id(HOLDER_ID) == TEAM_OWNER_ID
        assert cred_mod.credential_user_id(MEMBER_ID) == TEAM_OWNER_ID
        assert cred_mod.credential_user_id(SECOND_PM_ID) == TEAM_OWNER_ID
        assert cred_mod.credential_check_user_ids(MEMBER_ID) == [MEMBER_ID, TEAM_OWNER_ID]
        assert cred_mod.credential_check_user_ids(TEAM_OWNER_ID) == [TEAM_OWNER_ID]


# ---------------------------------------------------------------------------
# 2. OAuth connection & get_oauth_tokens return holder's tokens for team member
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oauth_connection_and_get_tokens_return_holder_for_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Member calling `get_oauth_connection` and `get_oauth_tokens` reads the holder's row and cache key."""
    _enable_team_sharing(monkeypatch)
    expires = datetime.now(timezone.utc) + timedelta(hours=2)
    fake_row = {
        "provider": "codex-oauth",
        "access_token": "holder-access-tok",
        "refresh_token": "holder-refresh-tok",
        "account_id": "acct-holder",
        "email": "owner@everflow.ai",
        "plan_type": "pro",
        "expires_at": expires,
        "created_at": expires,
        "updated_at": expires,
    }
    get_db_conn, _, executed = _make_autospec_db(fetchone_row=fake_row)
    monkeypatch.setattr(oauth_tokens_db, "get_db_connection", get_db_conn)

    fake_redis_client = create_autospec(aioredis.Redis, instance=True)

    async def _redis_get(name: Any) -> Any:
        return None

    async def _redis_set(name: Any, value: Any, ex: Any = None, **kwargs: Any) -> Any:
        return True

    async def _redis_delete(*names: Any) -> Any:
        return 1

    fake_redis_client.get.side_effect = _redis_get
    fake_redis_client.set.side_effect = _redis_set
    fake_redis_client.delete.side_effect = _redis_delete

    fake_cache = create_autospec(RedisCacheClient(), instance=True)
    fake_cache.enabled = True
    fake_cache.client = fake_redis_client
    monkeypatch.setattr(
        "src.utils.cache.redis_cache.get_cache_client",
        create_autospec(lambda: fake_cache, return_value=fake_cache),
    )

    from src.server.services.oauth_health import connection_state

    status = await oauth_tokens_db.get_oauth_connection(MEMBER_ID, "codex-oauth")
    assert connection_state(status) == "connected"
    assert status["email"] == "owner@everflow.ai"
    assert executed[0][1] == (TEAM_OWNER_ID, "codex-oauth")

    tokens = await oauth_tokens_db.get_oauth_tokens(MEMBER_ID, "codex-oauth")
    assert tokens is not None
    assert tokens["access_token"] == "holder-access-tok"
    assert executed[1][1][-2:] == (TEAM_OWNER_ID, "codex-oauth")

    # has_any_oauth_token checks personal first, then team; explicit owner_user_id checks that owner only.
    has_tok = await oauth_tokens_db.has_any_oauth_token(MEMBER_ID, ["codex-oauth"])
    assert has_tok is True
    fake_redis_client.get.assert_called_once_with(f"oauth_active:v3:{MEMBER_ID}")
    fake_redis_client.set.assert_called_once_with(
        f"oauth_active:v3:{MEMBER_ID}", b"1", ex=oauth_tokens_db._OAUTH_ACTIVE_TTL
    )

    fake_redis_client.get.reset_mock()
    fake_redis_client.set.reset_mock()
    has_team_tok = await oauth_tokens_db.has_any_oauth_token(MEMBER_ID, ["codex-oauth"], owner_user_id=TEAM_OWNER_ID)
    assert has_team_tok is True
    fake_redis_client.get.assert_called_once_with(f"oauth_active:v3:{TEAM_OWNER_ID}")
    fake_redis_client.set.assert_called_once_with(
        f"oauth_active:v3:{TEAM_OWNER_ID}", b"1", ex=oauth_tokens_db._OAUTH_ACTIVE_TTL
    )

    await oauth_tokens_db.invalidate_oauth_active_cache(MEMBER_ID)
    fake_redis_client.delete.assert_called_once_with(
        f"oauth_active:v3:{TEAM_OWNER_ID}", f"oauth_active:v2:{TEAM_OWNER_ID}"
    )


# ---------------------------------------------------------------------------
# 3. OAuth refresh lock key uses holder ID, while provider events record actor
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oauth_refresh_lock_key_uses_holder_id_and_events_record_actor(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Concurrent refreshes lock on `oauth:refresh:{holder_id}:{provider}`, while `dalton_provider_events` and DB upsert logs record the actual caller (`MEMBER_ID`) as actor and `HOLDER_ID` as credential."""
    import logging

    _enable_team_sharing(monkeypatch)
    caplog.set_level(logging.DEBUG)
    expired_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    refreshed_at = datetime.now(timezone.utc) + timedelta(hours=1)

    expired_row = {
        "provider": "codex-oauth",
        "access_token": "stale-token",
        "refresh_token": "refresh-token-1",
        "account_id": "acct-1",
        "email": "owner@everflow.ai",
        "plan_type": "pro",
        "expires_at": expired_at,
    }
    fresh_row = {
        **expired_row,
        "access_token": "fresh-holder-token",
        "expires_at": refreshed_at,
    }

    lock_keys: list[str] = []

    fake_cache = create_autospec(RedisCacheClient(), instance=True)

    async def _acquire_lock_wait(key: str, token: str, ttl_ms: int) -> bool | None:
        lock_keys.append(key)
        return False

    fake_cache.acquire_lock.side_effect = _acquire_lock_wait
    monkeypatch.setattr(
        "src.utils.cache.redis_cache.get_cache_client",
        create_autospec(lambda: fake_cache, return_value=fake_cache),
    )

    import src.server.services.oauth_health as oauth_health_mod
    import src.server.services.oauth_refresh_wait as oauth_refresh_wait_mod

    def _patch_token_reads(first: dict[str, Any], second: dict[str, Any]) -> None:
        # The unified protocol holds its own bindings of get_oauth_tokens
        # (oauth_health for the first read, oauth_refresh_wait for the
        # contended wait), so both are patched.
        real_get_tokens = oauth_tokens_db.get_oauth_tokens
        monkeypatch.setattr(
            oauth_health_mod,
            "get_oauth_tokens",
            create_autospec(real_get_tokens, return_value=first),
        )
        monkeypatch.setattr(
            oauth_refresh_wait_mod,
            "get_oauth_tokens",
            create_autospec(real_get_tokens, return_value=second),
        )

    # 3a. Codex OAuth via the unified refresh protocol (lock contended ->
    # waits for the other holder of the HOLDER-keyed lock; the awaited read
    # maps the member onto the holder's row inside get_oauth_tokens)
    _patch_token_reads(expired_row, fresh_row)
    tok_res = await oauth_health_mod.valid_token(MEMBER_ID, "codex-oauth")
    assert tok_res is not None
    assert tok_res.access_token == "fresh-holder-token"
    assert lock_keys[-1] == f"oauth:refresh:{TEAM_OWNER_ID}:codex-oauth"

    # 3b. Claude OAuth (lock contended -> same TEAM_OWNER-keyed lock)
    _patch_token_reads(expired_row, fresh_row)
    claude_tok = await oauth_health_mod.valid_token(MEMBER_ID, "claude-oauth")
    assert claude_tok is not None
    assert claude_tok.access_token == "fresh-holder-token"
    assert lock_keys[-1] == f"oauth:refresh:{TEAM_OWNER_ID}:claude-oauth"

    # 3c. Antigravity serves through the unified protocol too (its own
    #     refresher is gone): member's turn refreshes under the HOLDER-keyed
    #     lock, and the conditional save writes the HOLDER's row.
    async def _acquire_lock_win(key: str, token: str, ttl_ms: int) -> bool | None:
        lock_keys.append(key)
        return True

    async def _release_lock(key: str, token: str) -> None:
        return None

    fake_cache.acquire_lock.side_effect = _acquire_lock_win
    fake_cache.release_lock.side_effect = _release_lock

    get_db_conn_refresh, _, executed_refresh = _make_autospec_db()
    monkeypatch.setattr(oauth_tokens_db, "get_db_connection", get_db_conn_refresh)

    from dataclasses import replace as _dc_replace

    import src.server.services.oauth_providers as oauth_providers_mod
    from src.server.services.oauth_protocol import TokenSet

    real_get_tokens_3c = oauth_tokens_db.get_oauth_tokens
    monkeypatch.setattr(
        oauth_health_mod,
        "get_oauth_tokens",
        create_autospec(real_get_tokens_3c, return_value=expired_row),
    )
    fake_agy_refresh = create_autospec(
        agy_oauth_mod.refresh_tokens,
        return_value=TokenSet(
            access_token="agy-new-tok",
            refresh_token="agy-new-ref",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        ),
    )
    monkeypatch.setattr(
        oauth_health_mod,
        "SUBSCRIPTIONS",
        {
            **oauth_providers_mod.SUBSCRIPTIONS,
            "antigravity-oauth": _dc_replace(
                oauth_providers_mod.SUBSCRIPTIONS["antigravity-oauth"],
                refresh=fake_agy_refresh,
            ),
        },
    )

    caplog.clear()
    agy_tok = await oauth_health_mod.valid_token(MEMBER_ID, "antigravity-oauth")
    assert agy_tok is not None
    assert agy_tok.access_token == "agy-new-tok"
    assert lock_keys[-1] == f"oauth:refresh:{TEAM_OWNER_ID}:antigravity-oauth"
    fake_agy_refresh.assert_awaited_once_with(expired_row["refresh_token"])
    # The conditional replace writes the TEAM_OWNER's row (mapping inside).
    replace_sql, replace_params = executed_refresh[-1]
    assert "UPDATE user_oauth_tokens" in replace_sql
    assert replace_params[-4] == TEAM_OWNER_ID
    assert replace_params[-3] == "antigravity-oauth"

    # 3d. Muse OAuth minted key storage & retrieval: DB write targets HOLDER_ID, DB log & event record MEMBER_ID as actor
    muse_events: list[tuple[str, str]] = []

    async def _muse_record_event(user_id: str, kind: str, detail: dict[str, Any] | None = None) -> None:
        muse_events.append((user_id, kind))

    minted_holder_row = {
        **fresh_row,
        "access_token": "muse-minted-api-key",
        "refresh_token": "",
        "account_id": muse_oauth_mod.MUSE_API_KEY_ACCOUNT_ID,
        "plan_type": "Pro",
    }
    monkeypatch.setattr(
        muse_oauth_mod,
        "get_oauth_tokens",
        create_autospec(muse_oauth_mod.get_oauth_tokens, return_value=minted_holder_row),
    )
    monkeypatch.setattr(
        muse_oauth_mod,
        "invalidate_oauth_active_cache",
        create_autospec(muse_oauth_mod.invalidate_oauth_active_cache, return_value=None),
    )
    monkeypatch.setattr(
        muse_oauth_mod,
        "_record_provider_event_safe",
        create_autospec(muse_oauth_mod._record_provider_event_safe, side_effect=_muse_record_event),
    )

    caplog.clear()
    await muse_oauth_mod.save_minted_credentials(
        SECOND_PM_ID,
        {
            "api_key": "muse-minted-api-key",
            "base_url": "https://api.meta.ai/v1",
            "subs_tier_name": "Pro",
            "user_email": "pm@dalton.test",
            "is_subs_active": True,
        },
    )
    muse_tok = await muse_oauth_mod.get_valid_token(MEMBER_ID)
    assert muse_tok is not None
    assert muse_tok["access_token"] == "muse-minted-api-key"
    assert executed_refresh[-1][1][0] == TEAM_OWNER_ID
    assert f"upsert user_id={SECOND_PM_ID} credential_user_id={TEAM_OWNER_ID} provider=muse-oauth" in caplog.text
    assert muse_events == [(SECOND_PM_ID, "refresh_ok")]

    # 3e. Claude OAuth when lock is acquired: the unified protocol refreshes on
    # the holder's stored refresh token and saves over the holder's row.
    from src.server.services.oauth_protocol import TokenSet

    import src.server.services.oauth_providers as oauth_providers_mod
    from dataclasses import replace as _dc_replace

    fake_claude_refresh = create_autospec(
        claude_oauth_mod.refresh_tokens,
        return_value=TokenSet(
            access_token="claude-new-tok",
            refresh_token="claude-new-ref",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        ),
    )
    # The registry holds the refresh callable by reference, so the patched
    # entry replaces the whole subscription record oauth_health reads.
    monkeypatch.setattr(
        oauth_health_mod,
        "SUBSCRIPTIONS",
        {
            **oauth_providers_mod.SUBSCRIPTIONS,
            "claude-oauth": _dc_replace(
                oauth_providers_mod.SUBSCRIPTIONS["claude-oauth"],
                refresh=fake_claude_refresh,
            ),
        },
    )
    monkeypatch.setattr(
        oauth_tokens_db,
        "get_db_connection",
        get_db_conn_refresh,
    )
    _real_get_tokens_3e = oauth_tokens_db.get_oauth_tokens
    monkeypatch.setattr(
        oauth_tokens_db,
        "get_oauth_tokens",
        create_autospec(_real_get_tokens_3e, return_value=expired_row),
    )
    monkeypatch.setattr(
        oauth_health_mod,
        "get_oauth_tokens",
        create_autospec(_real_get_tokens_3e, return_value=expired_row),
    )
    caplog.clear()
    claude_refreshed = await oauth_health_mod.valid_token(MEMBER_ID, "claude-oauth")
    assert claude_refreshed is not None
    assert claude_refreshed.access_token == "claude-new-tok"
    assert lock_keys[-1] == f"oauth:refresh:{TEAM_OWNER_ID}:claude-oauth"
    # replace_refreshed_tokens writes the TEAM_OWNER's row (mapping inside).
    replace_sql, replace_params = executed_refresh[-1]
    assert "UPDATE user_oauth_tokens" in replace_sql
    assert replace_params[-4] == TEAM_OWNER_ID
    assert replace_params[-3] == "claude-oauth"


# ---------------------------------------------------------------------------
# 3f. A refresh failure a non-holder triggers flags the HOLDER's row
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_member_triggered_refresh_failure_flags_holder_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a member's turn triggers a refresh that fails for good, the
    needs-reauth flag lands on the credential holder's row, not the member's."""
    import src.server.services.oauth_health as oauth_health_mod

    _enable_team_sharing(monkeypatch)
    expires = datetime.now(timezone.utc) - timedelta(minutes=5)
    expired_row = {
        "access_token": "holder-access-tok",
        "refresh_token": "holder-refresh-tok",
        "account_id": "acct-holder",
        "email": "owner@everflow.ai",
        "plan_type": "pro",
        "expires_at": expires,
    }

    fake_cache = create_autospec(RedisCacheClient(), instance=True)
    fake_cache.acquire_lock.side_effect = None
    fake_cache.acquire_lock.return_value = True
    fake_cache.release_lock.return_value = None
    fake_cache.enabled = True
    fake_cache.client = create_autospec(aioredis.Redis, instance=True)
    fake_cache.client.delete.return_value = 1
    monkeypatch.setattr(
        "src.utils.cache.redis_cache.get_cache_client",
        create_autospec(lambda: fake_cache, return_value=fake_cache),
    )

    monkeypatch.setattr(
        oauth_health_mod,
        "get_oauth_tokens",
        create_autospec(oauth_health_mod.get_oauth_tokens, return_value=expired_row),
    )

    import httpx

    refused = httpx.Response(
        401, request=httpx.Request("POST", "https://token.example"), json={"error": "invalid_grant"}
    )
    import src.server.services.oauth_providers as oauth_providers_mod
    from dataclasses import replace as _dc_replace

    fake_codex_refresh = create_autospec(
        codex_oauth_mod.refresh_tokens,
        side_effect=httpx.HTTPStatusError("401", request=refused.request, response=refused),
    )
    monkeypatch.setattr(
        oauth_health_mod,
        "SUBSCRIPTIONS",
        {
            **oauth_providers_mod.SUBSCRIPTIONS,
            "codex-oauth": _dc_replace(
                oauth_providers_mod.SUBSCRIPTIONS["codex-oauth"],
                refresh=fake_codex_refresh,
            ),
        },
    )

    get_db_conn, _, executed = _make_autospec_db()
    monkeypatch.setattr(oauth_tokens_db, "get_db_connection", get_db_conn)

    with pytest.raises(oauth_health_mod.OAuthReauthRequired):
        await oauth_health_mod.valid_token(MEMBER_ID, "codex-oauth")

    flag_sql, flag_params = executed[-1]
    assert "needs_reauth_at" in flag_sql
    assert flag_params[1] == TEAM_OWNER_ID
    assert flag_params[2] == "codex-oauth"


# ---------------------------------------------------------------------------
# 4. Member writes land on holder & user status queries check holder only
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_member_writes_land_on_holder_and_user_status_checks_holder_only(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When a non-holder member connects OAuth or saves an API key, writes target `HOLDER_ID`, logs record both actor and `credential_user_id`, and user status queries check `HOLDER_ID` only."""
    import logging

    _enable_team_sharing(monkeypatch)
    expires = datetime.now(timezone.utc) + timedelta(hours=1)
    caplog.set_level(logging.DEBUG)

    fake_cache = create_autospec(RedisCacheClient(), instance=True)
    monkeypatch.setattr(
        "src.utils.cache.redis_cache.get_cache_client",
        create_autospec(lambda: fake_cache, return_value=fake_cache),
    )

    # 4a. Admin OAuth token upsert & delete -> writes TEAM_OWNER_ID and logs both actor and credential_user_id
    get_db_conn_oauth, _, executed_oauth = _make_autospec_db(
        fetchone_row={"user_id": TEAM_OWNER_ID, "provider": "antigravity-oauth"}
    )
    monkeypatch.setattr(oauth_tokens_db, "get_db_connection", get_db_conn_oauth)
    await oauth_tokens_db.upsert_oauth_tokens(
        user_id=SECOND_PM_ID,
        provider="antigravity-oauth",
        access_token="member-connected-tok",
        refresh_token="member-refresh-tok",
        account_id="proj-1",
        email="pm2@everflow.ai",
        plan_type="standard-tier",
        expires_at=expires,
    )
    assert executed_oauth[0][1][0] == TEAM_OWNER_ID
    assert f"upsert user_id={SECOND_PM_ID} credential_user_id={TEAM_OWNER_ID}" in caplog.text

    await oauth_tokens_db.delete_oauth_tokens(SECOND_PM_ID, "antigravity-oauth")
    assert executed_oauth[1][1] == (TEAM_OWNER_ID, "antigravity-oauth")
    assert f"deleted user_id={SECOND_PM_ID} credential_user_id={TEAM_OWNER_ID}" in caplog.text

    # 4b. BYOK API key upsert, set_byok_enabled, update_base_url, delete_api_key -> writes TEAM_OWNER_ID and logs both actor and credential_user_id
    get_db_conn_upsert, _, executed_upsert = _make_autospec_db(fetchone_row=None)
    monkeypatch.setattr(api_keys_db, "get_db_connection", get_db_conn_upsert)
    await api_keys_db.upsert_api_key(
        user_id=SECOND_PM_ID,
        provider="openai",
        api_key="sk-team",
        base_url="https://api.openai.com/v1",
    )
    assert executed_upsert[-1][1][0] == TEAM_OWNER_ID
    assert f"upsert_key user_id={SECOND_PM_ID} credential_user_id={TEAM_OWNER_ID}" in caplog.text

    get_db_conn_key, _, executed_key = _make_autospec_db(
        fetchone_row={"byok_enabled": True}
    )
    monkeypatch.setattr(api_keys_db, "get_db_connection", get_db_conn_key)
    await api_keys_db.set_byok_enabled(SECOND_PM_ID, True)
    assert executed_key[0][1] == (True, TEAM_OWNER_ID)
    assert f"set_byok_enabled user_id={SECOND_PM_ID} credential_user_id={TEAM_OWNER_ID}" in caplog.text

    # Non-admin cannot modify team key's base_url; any admin can update TEAM_OWNER_ID's base_url.
    with pytest.raises(HTTPException) as exc_base_url_403:
        await api_keys_db.update_base_url(MEMBER_ID, "openai", "https://pm-proxy.example/v1")
    assert exc_base_url_403.value.status_code == 403
    assert exc_base_url_403.value.detail == cred_mod.TEAM_CREDENTIAL_WRITE_FORBIDDEN_DETAIL

    await api_keys_db.update_base_url(HOLDER_ID, "openai", "https://holder-proxy.example/v1")
    assert executed_key[1][1] == ("https://holder-proxy.example/v1", TEAM_OWNER_ID, "openai")
    assert f"update_base_url user_id={HOLDER_ID} credential_user_id={TEAM_OWNER_ID}" in caplog.text

    await api_keys_db.delete_api_key(SECOND_PM_ID, "openai")
    assert executed_key[2][1] == (TEAM_OWNER_ID, "openai")
    assert f"delete_key user_id={SECOND_PM_ID} credential_user_id={TEAM_OWNER_ID}" in caplog.text

    # 4c. `user_db.get_user`, `update_user`, `create_user_from_auth` check [user_id, TEAM_OWNER_ID] for has_api_key / has_oauth_token
    now_dt = datetime.now(timezone.utc)
    fake_user_row = {
        "user_id": MEMBER_ID,
        "email": "member@everflow.ai",
        "name": "Member",
        "avatar_url": None,
        "timezone": "Asia/Shanghai",
        "locale": "zh-CN",
        "onboarding_completed": True,
        "personalization_completed": True,
        "auth_provider": "email",
        "created_at": now_dt,
        "updated_at": now_dt,
        "last_login_at": now_dt,
        "has_api_key": True,
        "has_oauth_token": True,
    }
    get_db_conn_user, _, executed_user = _make_autospec_db(fetchone_row=fake_user_row)
    monkeypatch.setattr(user_db, "get_db_connection", get_db_conn_user)
    expected_owners = [MEMBER_ID, TEAM_OWNER_ID]

    got_user = await user_db.get_user(MEMBER_ID)
    assert got_user is not None
    assert got_user["user_id"] == MEMBER_ID
    assert "ANY(%s::text[])" in executed_user[0][0]
    assert executed_user[0][1] == (expected_owners, expected_owners, MEMBER_ID)

    updated_user = await user_db.update_user(MEMBER_ID, name="Member Updated")
    assert updated_user is not None
    assert executed_user[1][1] == ("Member Updated", MEMBER_ID, expected_owners, expected_owners)

    created_auth = await user_db.create_user_from_auth(MEMBER_ID, email="member@everflow.ai")
    assert created_auth["user_id"] == MEMBER_ID
    assert executed_user[2][1][-2:] == (expected_owners, expected_owners)
    assert executed_user[2][1][0] == MEMBER_ID


# ---------------------------------------------------------------------------
# 5. Non-PM delete/disconnect/empty-key/disable-BYOK returns 403; PM succeeds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_pm_delete_and_disconnect_forbidden_while_pm_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In Step 2a, personal routes write strictly to the caller's own personal row,
    while DB-level team writes without explicit ``owner_user_id`` reject non-admins
    with HTTP 403 and team routes write strictly to ``TEAM_OWNER_ID``."""
    from src.dalton.app import team_credentials_router as team_router_mod

    _enable_team_sharing(monkeypatch)

    # DB-level team writes (owner_user_id=None) reject non-admin with 403 before SQL write.
    get_db_conn_deny, _, executed_deny = _make_autospec_db()
    monkeypatch.setattr(api_keys_db, "get_db_connection", get_db_conn_deny)
    monkeypatch.setattr(oauth_tokens_db, "get_db_connection", get_db_conn_deny)
    for db_call, expected_detail in [
        (lambda: api_keys_db.delete_api_key(MEMBER_ID, "openai"), cred_mod.TEAM_CREDENTIAL_DISCONNECT_FORBIDDEN_DETAIL),
        (lambda: oauth_tokens_db.delete_oauth_tokens(MEMBER_ID, "codex-oauth"), cred_mod.TEAM_CREDENTIAL_DISCONNECT_FORBIDDEN_DETAIL),
        (lambda: api_keys_db.set_byok_enabled(MEMBER_ID, False), cred_mod.TEAM_CREDENTIAL_WRITE_FORBIDDEN_DETAIL),
        (lambda: api_keys_db.upsert_api_key(MEMBER_ID, "openai", "sk-unauth"), cred_mod.TEAM_CREDENTIAL_WRITE_FORBIDDEN_DETAIL),
        (lambda: api_keys_db.update_base_url(MEMBER_ID, "openai", "https://evil.example/v1"), cred_mod.TEAM_CREDENTIAL_WRITE_FORBIDDEN_DETAIL),
    ]:
        with pytest.raises(HTTPException) as exc_info:
            await db_call()
        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == expected_detail
    assert executed_deny == []

    # Admin checks
    assert cred_mod.is_credential_admin(HOLDER_ID) is True
    assert cred_mod.is_credential_admin(SECOND_PM_ID) is True
    assert cred_mod.is_credential_admin(MEMBER_ID) is False

    from src.dalton.auth import roles as roles_db

    # Already an autospec double (wire_db_roster_doubles); only its answer changes.
    roles_db.get_owner_tier_row.side_effect = lambda uid, *, conn=None: ("internal", "member@example.com", True)
    # Personal routes write strictly to caller's own row (owner_user_id=MEMBER_ID);
    # team routes write strictly to TEAM_OWNER_ID.
    monkeypatch.setattr(
        api_keys_app,
        "_get_custom_providers",
        create_autospec(api_keys_app._get_custom_providers, return_value=[]),
    )
    fake_set_byok_enabled = create_autospec(api_keys_app.set_byok_enabled, return_value=True)
    fake_upsert_api_key = create_autospec(api_keys_app.upsert_api_key, return_value=None)
    fake_delete_api_key = create_autospec(api_keys_app.delete_api_key, return_value=None)
    fake_update_base_url = create_autospec(api_keys_app.update_base_url, return_value=True)
    fake_invalidate_byok_cache = create_autospec(api_keys_app.invalidate_byok_cache, return_value=None)
    fake_invalidate_models = create_autospec(api_keys_app.invalidate_available_models, return_value=None)
    fake_get_user_api_keys = create_autospec(
        api_keys_app.get_user_api_keys,
        return_value={"byok_enabled": True, "keys": {}, "base_urls": {}},
    )
    fake_maybe_complete = create_autospec(
        onboarding_svc.maybe_complete_personalization,
        return_value=None,
    )
    monkeypatch.setattr(api_keys_app, "set_byok_enabled", fake_set_byok_enabled)
    monkeypatch.setattr(api_keys_app, "upsert_api_key", fake_upsert_api_key)
    monkeypatch.setattr(api_keys_app, "delete_api_key", fake_delete_api_key)
    monkeypatch.setattr(api_keys_app, "update_base_url", fake_update_base_url)
    monkeypatch.setattr(api_keys_app, "invalidate_byok_cache", fake_invalidate_byok_cache)
    monkeypatch.setattr(api_keys_app, "invalidate_available_models", fake_invalidate_models)
    monkeypatch.setattr(api_keys_app, "get_user_api_keys", fake_get_user_api_keys)
    monkeypatch.setattr(onboarding_svc, "maybe_complete_personalization", fake_maybe_complete)
    monkeypatch.setattr(api_keys_app, "key_writes", _no_key_transaction)

    # Personal PUT writes owner_user_id=MEMBER_ID (never TEAM_OWNER_ID)
    res_personal = await api_keys_app.update_api_keys(
        body=UpdateApiKeysRequest(byok_enabled=True, api_keys={"openai": "sk-member-own"}),
        user_id=MEMBER_ID,
    )
    assert res_personal["byok_enabled"] is True
    fake_upsert_api_key.assert_awaited_once_with(
        MEMBER_ID, "openai", "sk-member-own", base_url=None, conn=None, owner_user_id=MEMBER_ID,
    )

    # Team PUT writes owner_user_id=TEAM_OWNER_ID
    fake_set_byok_enabled.reset_mock()
    fake_upsert_api_key.reset_mock()
    fake_invalidate_byok_cache.reset_mock()
    res_team = await team_router_mod.update_team_api_keys_endpoint(
        body=UpdateApiKeysRequest(
            byok_enabled=True,
            api_keys={"openai": "sk-team-new"},
            base_urls={"openai": "https://team-proxy.example/v1"},
        ),
        admin_user_id=SECOND_PM_ID,
    )
    assert res_team["byok_enabled"] is True
    fake_set_byok_enabled.assert_awaited_once_with(
        SECOND_PM_ID, True, conn=None, owner_user_id=TEAM_OWNER_ID
    )
    fake_upsert_api_key.assert_awaited_once_with(
        SECOND_PM_ID,
        "openai",
        "sk-team-new",
        base_url="https://team-proxy.example/v1",
        conn=None,
        owner_user_id=TEAM_OWNER_ID,
    )
    fake_invalidate_byok_cache.assert_awaited_once_with(SECOND_PM_ID, owner_user_id=TEAM_OWNER_ID)

    # Team DELETE removes from TEAM_OWNER_ID
    await team_router_mod.remove_team_api_key_endpoint(
        provider="openai",
        admin_user_id=SECOND_PM_ID,
    )
    fake_delete_api_key.assert_awaited_once_with(
        SECOND_PM_ID, "openai", owner_user_id=TEAM_OWNER_ID
    )

    # Team OAuth disconnect targets TEAM_OWNER_ID (and runs FOR SHARE admin check inside connection_change)
    fake_del_oauth = create_autospec(oauth_app.delete_oauth_tokens, return_value=None)
    monkeypatch.setattr(oauth_app, "delete_oauth_tokens", fake_del_oauth)
    get_db_conn_ok, _, _ = _make_autospec_db()
    admin_conn_holder: list[Any] = []

    @asynccontextmanager
    async def _admin_connection_change(user_id: str, provider: str, *, owner_user_id: str | None = None):
        async with get_db_conn_ok() as conn:
            admin_conn_holder.append(conn)
            yield conn

    monkeypatch.setattr(oauth_app, "connection_change", _admin_connection_change)
    monkeypatch.setattr(
        oauth_app,
        "connection_changed",
        create_autospec(oauth_app.connection_changed, return_value=None),
    )
    pm_disconnect = await team_router_mod.team_oauth_disconnect_endpoint(
        key="codex", admin_user_id=SECOND_PM_ID
    )
    assert pm_disconnect == {"success": True}
    fake_del_oauth.assert_awaited_once_with(
        SECOND_PM_ID, "codex-oauth", conn=admin_conn_holder[-1], owner_user_id=TEAM_OWNER_ID
    )


@pytest.mark.asyncio
async def test_key_writes_takes_advisory_lock_on_team_credential_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`key_writes` locks on the team credential holder, not the acting user:
    the rows its transaction serializes are the holder's, so two team admins
    saving the shared credentials at once take turns; with sharing off every
    user is their own holder and locks under their own id."""
    _enable_team_sharing(monkeypatch)

    # A faithful AsyncConnection double: `key_writes` locks through
    # `conn.execute` directly (no cursor), so that call is what records.
    conn = create_autospec(AsyncConnection, instance=True)
    lock_calls: list[tuple[str, tuple[Any, ...]]] = []

    async def _record_lock_execute(query: Any, params: Any = None, **_kwargs: Any) -> None:
        lock_calls.append((str(query), tuple(params)))

    conn.execute.side_effect = _record_lock_execute

    @asynccontextmanager
    async def _tx_cm(*args: Any, **kwargs: Any):
        yield None

    conn.transaction.side_effect = _tx_cm

    @asynccontextmanager
    async def _get_db_conn(conn_arg: Any = None):
        yield conn

    monkeypatch.setattr(api_keys_db, "get_db_connection", _get_db_conn)

    # Two different actors — a plain member and the second PM — both take the
    # team owner's lock when owner_user_id is omitted; explicit owner_user_id locks that owner.
    assert advisory_key("API_KEYS", TEAM_OWNER_ID) != advisory_key("API_KEYS", MEMBER_ID)
    for actor in (MEMBER_ID, SECOND_PM_ID):
        lock_calls.clear()
        async with api_keys_db.key_writes(actor) as locked_conn:
            assert locked_conn is conn
        assert len(lock_calls) == 1
        assert "pg_advisory_xact_lock" in lock_calls[0][0]
        assert lock_calls[0][1] == (advisory_key("API_KEYS", TEAM_OWNER_ID),)

    lock_calls.clear()
    async with api_keys_db.key_writes(MEMBER_ID, owner_user_id=MEMBER_ID):
        pass
    assert lock_calls[0][1] == (advisory_key("API_KEYS", MEMBER_ID),)

    # Sharing off: the actor is their own credential holder.
    _enable_team_sharing(monkeypatch, sharing="off")
    lock_calls.clear()
    async with api_keys_db.key_writes(MEMBER_ID):
        pass
    assert len(lock_calls) == 1
    assert lock_calls[0][1] == (advisory_key("API_KEYS", MEMBER_ID),)


# ---------------------------------------------------------------------------
# 6. Journal & billing still record the actual caller (`user_id`), with
#    `credential_user_id` recorded in `usage` JSONB
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_journal_records_caller_user_id_and_stamps_credential_user_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`dalton_llm_journal.user_id` stays the actual caller (`MEMBER_ID`), while `usage.credential_user_id` records `HOLDER_ID`."""
    _enable_team_sharing(monkeypatch)

    # 6a. `claim_journal_invocation` SQL parameters keep `user_id = MEMBER_ID` and stamp `credential_user_id = HOLDER_ID` in `usage`
    get_db_conn, _, executed = _make_autospec_db(
        fetchone_row={
            "invocation_id": "inv-member-1",
            "user_id": MEMBER_ID,
            "usage": {"credential_user_id": TEAM_OWNER_ID},
            "state": "pending",
            "attempt": 1,
        }
    )
    monkeypatch.setattr(journal_db, "get_db_connection", get_db_conn)
    action, row = await journal_db.claim_journal_invocation(
        invocation_id="inv-member-1",
        user_id=MEMBER_ID,
        scope_ref="turn:1",
        purpose="unit.test",
        model_key="codex-mini-oauth",
        provider="codex-oauth",
        billing_type="oauth",
        request_hash="hash-1",
    )
    assert action == "claimed"
    assert row["user_id"] == MEMBER_ID
    insert_params = executed[0][1]
    assert insert_params[0] == "inv-member-1"
    assert insert_params[1] == MEMBER_ID  # caller user_id, NOT team owner!
    assert f'"credential_user_id": "{TEAM_OWNER_ID}"' in insert_params[8]

    # 6b. `dalton_complete` passes caller `user_id = MEMBER_ID` to `claim_journal_invocation` and stamps `credential_user_id = HOLDER_ID` into `complete_journal_done` usage
    from src.server.services.llm.service import LLMService

    fake_llm_service = create_autospec(LLMService, instance=True)
    fake_llm_service.complete.return_value = (
        "ok-reply",
        {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    )

    fake_inspect = create_autospec(
        complete_mod.inspect_journal_state,
        return_value=("missing", None),
    )
    fake_claim = create_autospec(
        complete_mod.claim_journal_invocation,
        return_value=("claimed", {"attempt": 1, "user_id": MEMBER_ID}),
    )
    fake_done = create_autospec(
        complete_mod.complete_journal_done,
        return_value={"invocation_id": "inv-2", "state": "done"},
    )
    monkeypatch.setattr(complete_mod, "inspect_journal_state", fake_inspect)
    monkeypatch.setattr(complete_mod, "claim_journal_invocation", fake_claim)
    monkeypatch.setattr(complete_mod, "complete_journal_done", fake_done)
    monkeypatch.setattr(
        complete_mod,
        "record_provider_event",
        create_autospec(complete_mod.record_provider_event, return_value=None),
    )

    result = await complete_mod.dalton_complete(
        llm_service=fake_llm_service,
        user_id=MEMBER_ID,
        system_prompt="sys",
        user_prompt="hello",
        scope_ref="turn:member-1",
        purpose="unit.test",
        request_model="gemini-3-flash-oauth",
    )
    assert result.ok is True
    fake_claim.assert_awaited_once()
    assert fake_claim.call_args.kwargs["user_id"] == MEMBER_ID
    fake_done.assert_awaited_once()
    done_usage = fake_done.call_args.kwargs["usage"]
    assert done_usage["credential_user_id"] == TEAM_OWNER_ID
    assert done_usage["total_tokens"] == 15

    # 6c. When sharing is off, `claim_journal_invocation`, `complete_journal_done`, and `dalton_complete` match upstream (no `credential_user_id`, full column replacement `usage = %s::jsonb`)
    _enable_team_sharing(monkeypatch, sharing="off")
    get_db_conn_off, _, executed_off = _make_autospec_db(
        fetchone_row={
            "invocation_id": "inv-off-1",
            "user_id": MEMBER_ID,
            "usage": {},
            "state": "pending",
            "attempt": 1,
        }
    )
    monkeypatch.setattr(journal_db, "get_db_connection", get_db_conn_off)
    await journal_db.claim_journal_invocation(
        invocation_id="inv-off-1",
        user_id=MEMBER_ID,
        scope_ref="turn:off",
        purpose="unit.test",
        model_key="codex-mini-oauth",
        provider="codex-oauth",
        billing_type="oauth",
        request_hash="hash-off",
    )
    assert len(executed_off[0][1]) == 8  # no initial_usage_json parameter
    assert "usage" not in executed_off[0][0]

    await journal_db.complete_journal_done(
        "inv-off-1",
        attempt=1,
        response={"text": "ok"},
        usage={"total_tokens": 15},
    )
    assert "usage = %s::jsonb" in executed_off[-1][0]
    assert "||" not in executed_off[-1][0]

    fake_done.reset_mock()
    res_off = await complete_mod.dalton_complete(
        llm_service=fake_llm_service,
        user_id=MEMBER_ID,
        system_prompt="sys",
        user_prompt="hello",
        scope_ref="turn:off",
        purpose="unit.test",
        request_model="gemini-3-flash-oauth",
    )
    assert res_off.ok is True
    assert "credential_user_id" not in fake_done.call_args.kwargs["usage"]


# ---------------------------------------------------------------------------
# 7. A disconnect cancels every member's pending sign-in, and a late approval
#    cannot revive the connection
# ---------------------------------------------------------------------------


class _FakeRedisStore:
    """A tiny Redis: get/set/delete plus the compare-and-delete ``eval`` the
    cache's claim runs, over one dict."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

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

    async def ttl(self, key: str) -> int:
        return 60 if str(key) in self.store else -2

    async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> int:
        if numkeys == 2:  # Antigravity's publish-if-current (DALTON-HOOK(team-credentials))
            current_key, done_key, flow_id = (str(x) for x in keys_and_args[:3])
            if self.store.get(current_key) == flow_id:
                self.store[done_key] = flow_id
                return 1
            return 0
        key = str(keys_and_args[0])
        value = str(keys_and_args[1])
        if "del" in script:
            if self.store.get(key) == value:
                del self.store[key]
                return 1
            return 0
        return 1


def _fake_cache_with_store(store: _FakeRedisStore):
    cache = create_autospec(RedisCacheClient(), instance=True)
    cache.enabled = True
    fake_redis = create_autospec(redis_asyncio.Redis, instance=True)
    fake_redis.get.side_effect = store.get
    fake_redis.set.side_effect = store.set
    fake_redis.delete.side_effect = store.delete
    fake_redis.ttl.side_effect = store.ttl
    fake_redis.eval.side_effect = store.eval
    cache.client = fake_redis

    async def _claim(key: str, value: str) -> bool:
        cur = store.store.get(key)
        return cur == value and bool(await store.eval("del", 1, key, value))

    async def _swap(key: str, old_value: str, new_value: str) -> bool:
        if store.store.get(key) == old_value:
            store.store[key] = new_value
            return True
        return False

    cache.claim.side_effect = _claim
    cache.swap.side_effect = _swap
    return cache


@pytest.mark.asyncio
async def test_member_signin_cancelled_by_admin_disconnect_does_not_revive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Member A initiates Muse and xAI sign-ins; admin B disconnects the shared
    connection; A's approvals arriving after that cannot save — the holder-keyed
    pending flows are gone, so both polls refuse instead of reviving."""
    _enable_team_sharing(monkeypatch)
    store = _FakeRedisStore()
    cache = _fake_cache_with_store(store)
    monkeypatch.setattr(
        "src.utils.cache.redis_cache.get_cache_client",
        create_autospec(lambda: cache, return_value=cache),
    )
    get_db_conn, _, executed = _make_autospec_db()
    monkeypatch.setattr(oauth_tokens_db, "get_db_connection", get_db_conn)

    fake_minted = {"api_key": "late-muse-key", "base_url": "https://api.meta.ai/v1", "plan_type": "Pro"}
    monkeypatch.setattr(
        oauth_native_app,
        "muse_request_device_code",
        create_autospec(oauth_native_app.muse_request_device_code, return_value={
            "device_code": "dc-muse", "user_code": "UC-MUSE", "verification_url": "https://auth.meta.com/device", "interval": 5, "expires_in": 600,
        }),
    )
    monkeypatch.setattr(
        oauth_native_app,
        "muse_poll_device_authorization",
        create_autospec(oauth_native_app.muse_poll_device_authorization, return_value=fake_minted),
    )
    fake_muse_save = create_autospec(muse_oauth_mod.save_minted_credentials)
    monkeypatch.setattr(oauth_native_app, "muse_save_minted_credentials", fake_muse_save)

    # Admin initiates team Muse flow; pending flow lives under team:{TEAM_OWNER_ID}.
    team_muse_key = f"oauth:muse:device:team:{TEAM_OWNER_ID}"
    await oauth_native_app.team_muse_device_initiate(admin_user_id=SECOND_PM_ID)
    assert team_muse_key in store.store
    assert f"oauth:muse:device:{SECOND_PM_ID}" not in store.store

    # Admin disconnects the team connection.
    await oauth_native_app.team_muse_disconnect(admin_user_id=HOLDER_ID)
    delete_params = [p for sql, p in executed if "DELETE FROM user_oauth_tokens" in str(sql)]
    assert any(p == (TEAM_OWNER_ID, "muse-oauth") for p in delete_params)
    assert team_muse_key not in store.store

    # The late approval lands: the flow is gone, the save is refused.
    with pytest.raises(HTTPException) as late:
        await oauth_native_app.team_muse_device_poll(admin_user_id=SECOND_PM_ID)
    assert late.value.status_code == 400
    fake_muse_save.assert_not_awaited()

    # Same race on the xAI line.
    monkeypatch.setattr(
        oauth_native_app,
        "xai_request_device_code",
        create_autospec(oauth_native_app.xai_request_device_code, return_value={
            "device_code": "dc-xai", "user_code": "UC-XAI", "verification_url": "https://auth.x.ai/device", "interval": 5, "expires_in": 600,
        }),
    )
    monkeypatch.setattr(
        oauth_native_app,
        "xai_poll_device_authorization",
        create_autospec(oauth_native_app.xai_poll_device_authorization, return_value={
            "access_token": "late-xai-tok", "refresh_token": "late-xai-ref", "account_id": "xai-sub", "expires_in": 3600,
        }),
    )
    import src.dalton.llm.providers.xai_grok.oauth as xai_oauth_mod

    fake_xai_save = create_autospec(xai_oauth_mod.save_xai_tokens)
    monkeypatch.setattr(oauth_native_app, "save_xai_tokens", fake_xai_save)

    team_xai_key = f"oauth:xai:device:team:{TEAM_OWNER_ID}"
    await oauth_native_app.team_xai_device_initiate(admin_user_id=SECOND_PM_ID)
    assert team_xai_key in store.store
    await oauth_native_app.team_xai_disconnect(admin_user_id=SECOND_PM_ID)
    assert any(
        p == (TEAM_OWNER_ID, "xai-oauth") for sql, p in executed if "DELETE FROM user_oauth_tokens" in str(sql)
    )
    with pytest.raises(HTTPException) as late_xai:
        await oauth_native_app.team_xai_device_poll(admin_user_id=SECOND_PM_ID)
    assert late_xai.value.status_code == 400
    fake_xai_save.assert_not_awaited()


@pytest.mark.asyncio
async def test_antigravity_signin_cancelled_by_disconnect_does_not_revive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Antigravity's save claims its flow key inside the connection lock: a
    disconnect that landed while Google was answering leaves the key gone and
    the save aborts."""
    _enable_team_sharing(monkeypatch)
    store = _FakeRedisStore()
    cache = _fake_cache_with_store(store)
    monkeypatch.setattr(
        "src.utils.cache.redis_cache.get_cache_client",
        create_autospec(lambda: cache, return_value=cache),
    )
    get_db_conn, _, executed = _make_autospec_db()
    monkeypatch.setattr(oauth_tokens_db, "get_db_connection", get_db_conn)

    # A pending team flow exists for TEAM_OWNER_ID.
    team_agy_key = f"oauth:antigravity:team:{TEAM_OWNER_ID}"
    team_agy_done_key = f"oauth:antigravity:done:team:{TEAM_OWNER_ID}"
    team_agy_cur_key = f"oauth:antigravity:current:team:{TEAM_OWNER_ID}"
    late_flow_raw = json.dumps(
        {"verifier": "v", "state": "s", "port": 51121, "redirect_uri": "http://localhost:51121/callback"}
    )
    store.store[team_agy_key] = late_flow_raw
    store.store[team_agy_cur_key] = agy_oauth_mod._flow_id(late_flow_raw)

    # The admin disconnects before the callback lands.
    await oauth_native_app.team_antigravity_disconnect(admin_user_id=SECOND_PM_ID)
    assert team_agy_key not in store.store
    assert team_agy_done_key not in store.store

    fake_upsert = create_autospec(agy_oauth_mod.upsert_oauth_tokens, return_value=None)
    monkeypatch.setattr(agy_oauth_mod, "upsert_oauth_tokens", fake_upsert)
    # The late callback carries the flow it acted on; the disconnect cleared it.
    with pytest.raises(ValueError):
        await agy_oauth_mod._finalize_token_save(
            SECOND_PM_ID,
            {"access_token": "late-agy", "refresh_token": "late-ref", "id_token": "", "expires_in": 3600},
            expected_flow_raw=late_flow_raw,
            owner_user_id=TEAM_OWNER_ID,
            scope="team",
        )
    fake_upsert.assert_not_awaited()

    # And the reverse order: a save that already claimed the flow is not
    # clobbered by the disconnect — the disconnect deletes the row after.
    fake_upsert.reset_mock()
    live_flow_raw = json.dumps({"verifier": "v2"})
    store.store[team_agy_key] = live_flow_raw
    store.store[team_agy_cur_key] = agy_oauth_mod._flow_marker(
        live_flow_raw, actor_user_id=SECOND_PM_ID, scope="team"
    )
    await agy_oauth_mod._finalize_token_save(
        SECOND_PM_ID,
        {"access_token": "ok-agy", "refresh_token": "ok-ref", "id_token": "", "expires_in": 3600},
        expected_flow_raw=live_flow_raw,
        owner_user_id=TEAM_OWNER_ID,
        scope="team",
    )
    fake_upsert.assert_awaited_once()
    assert fake_upsert.call_args.kwargs["provider"] == "antigravity-oauth"
    assert fake_upsert.call_args.kwargs["owner_user_id"] == TEAM_OWNER_ID
    assert team_agy_done_key in store.store
    await oauth_native_app.team_antigravity_disconnect(admin_user_id=SECOND_PM_ID)
    delete_params = [p for sql, p in executed if "DELETE FROM user_oauth_tokens" in str(sql)]
    assert any(p == (TEAM_OWNER_ID, "antigravity-oauth") for p in delete_params)


@pytest.mark.asyncio
async def test_upstream_pending_flows_keyed_by_holder(monkeypatch: pytest.MonkeyPatch) -> None:
    """Built-in device and Claude team flows keep pending state under ``team:{TEAM_OWNER_ID}``,
    while personal flows keep pending state under the actor's own ``user_id``."""
    _enable_team_sharing(monkeypatch)
    store = _FakeRedisStore()
    cache = _fake_cache_with_store(store)
    from src.dalton.personal_credentials import credential_route_context
    from src.server.app import oauth as oauth_app_mod
    from src.server.services import codex_oauth
    from src.utils.cache import redis_cache as redis_cache_mod

    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=cache),
    )

    codex_flow = codex_oauth.DEVICE_FLOW
    team_codex_key = f"{codex_flow.redis_key}:team:{TEAM_OWNER_ID}"
    with credential_route_context(owner_user_id=TEAM_OWNER_ID, scope="team"):
        assert oauth_app_mod._pending_flow_key("codex", HOLDER_ID) == team_codex_key
    with credential_route_context(owner_user_id=MEMBER_ID, scope="personal"):
        assert (
            oauth_app_mod._pending_flow_key("codex", MEMBER_ID)
            == f"{codex_flow.redis_key}:{MEMBER_ID}"
        )
    store.store[team_codex_key] = json.dumps(
        {"device_code": "dc", "expires_at": "", "interval": 5, "next_poll_at": 0, "flow_id": "f1"}
    )

    # Admin disconnect clears team flow key.
    with credential_route_context(owner_user_id=TEAM_OWNER_ID, scope="team"):
        flow_key = oauth_app_mod._pending_flow_key("codex", SECOND_PM_ID)
    await store.delete(flow_key)
    assert team_codex_key not in store.store

    # Late team poll reads no pending flow before asking the provider.
    fake_poll = create_autospec(codex_flow.poll)
    with credential_route_context(owner_user_id=TEAM_OWNER_ID, scope="team"):
        result = await oauth_app_mod._poll_once(cache, codex_flow, HOLDER_ID)
    assert result["status"] == "expired"
    assert result["code"] == "no_pending_flow"
    fake_poll.assert_not_awaited()

    # Claude's team flow key is scoped under team:{TEAM_OWNER_ID}; personal under user_id.
    with credential_route_context(owner_user_id=TEAM_OWNER_ID, scope="team"):
        assert oauth_native_mod._claude_key(HOLDER_ID) == f"oauth:claude:team:{TEAM_OWNER_ID}"
    with credential_route_context(owner_user_id=MEMBER_ID, scope="personal"):
        assert oauth_native_mod._claude_key(MEMBER_ID) == f"oauth:claude:{MEMBER_ID}"


# ---------------------------------------------------------------------------
# 8. In-flight races: the upstream answer arrives AFTER a disconnect (or a
#    disconnect + newer sign-in) that landed while it was being waited on
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_muse_approval_in_flight_when_admin_disconnects_does_not_revive(
    monkeypatch: pytest.MonkeyPatch,
):
    """The real low-level poll runs to the point of returning credentials (the
    mint call is what's held), while an admin disconnect lands mid-flight: the
    minted key is never saved, and a newer sign-in's pending flow survives."""
    import gzip
    import httpx

    _enable_team_sharing(monkeypatch)
    store = _FakeRedisStore()
    cache = _fake_cache_with_store(store)
    monkeypatch.setattr(
        "src.utils.cache.redis_cache.get_cache_client",
        create_autospec(lambda: cache, return_value=cache),
    )
    get_db_conn, _, executed = _make_autospec_db()
    monkeypatch.setattr(oauth_tokens_db, "get_db_connection", get_db_conn)

    mint_release: asyncio.Future[httpx.Response] = asyncio.get_event_loop().create_future()
    mint_body = gzip.compress(
        json.dumps({"api_key": "late-minted-key", "base_url": "https://api.meta.ai/v1", "subs_tier_name": "Pro"}).encode()
    )

    async def _fake_post(self, url: str, *, data=None, json=None, headers=None, **kwargs):
        if url == muse_oauth_mod.MUSE_TOKEN_URL:
            return httpx.Response(200, json={"access_token": "transient-tok", "token_type": "Bearer"})
        if url == muse_oauth_mod.MUSE_MINT_KEY_URL:
            return await mint_release
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(
        httpx.AsyncClient,
        "post",
        create_autospec(httpx.AsyncClient.post, side_effect=_fake_post),
    )
    fake_save = create_autospec(muse_oauth_mod.save_minted_credentials)
    monkeypatch.setattr(oauth_native_app, "muse_save_minted_credentials", fake_save)

    device_codes = iter(["dc-old", "dc-new"])

    async def _device_code():
        code = next(device_codes)
        return {"device_code": code, "user_code": f"UC-{code}", "verification_url": "https://auth.meta.com/device", "interval": 5, "expires_in": 600}

    monkeypatch.setattr(
        oauth_native_app,
        "muse_request_device_code",
        create_autospec(oauth_native_app.muse_request_device_code, side_effect=_device_code),
    )
    team_muse_key = f"oauth:muse:device:team:{TEAM_OWNER_ID}"
    await oauth_native_app.team_muse_device_initiate(admin_user_id=SECOND_PM_ID)
    old_raw = store.store[team_muse_key]

    poll_task = asyncio.ensure_future(oauth_native_app.team_muse_device_poll(admin_user_id=SECOND_PM_ID))
    await asyncio.sleep(0)  # let the poll reach the held mint call

    # Mid-flight: the admin disconnects, then a newer sign-in starts.
    await oauth_native_app.team_muse_disconnect(admin_user_id=HOLDER_ID)
    await oauth_native_app.team_muse_device_initiate(admin_user_id=SECOND_PM_ID)
    new_raw = store.store[team_muse_key]
    assert new_raw != old_raw

    # The approval lands.
    mint_release.set_result(
        httpx.Response(200, headers={"content-encoding": "gzip"}, content=mint_body)
    )
    with pytest.raises(HTTPException) as late:
        await poll_task
    assert late.value.status_code == 400
    # The minted key was never stored, and the newer sign-in's flow survives.
    fake_save.assert_not_awaited()
    assert store.store[team_muse_key] == new_raw
    assert not any(
        "INSERT INTO user_oauth_tokens" in str(sql) for sql, _ in executed
    )


@pytest.mark.asyncio
async def test_xai_slow_down_in_flight_does_not_resurrect_cleared_flow(
    monkeypatch: pytest.MonkeyPatch,
):
    """A slow_down answer held past a disconnect (or a newer sign-in) cannot
    write the old pending payload back: the swap is conditional on the raw
    value this poll read, so the cleared key stays cleared and a newer flow
    stays intact."""
    _enable_team_sharing(monkeypatch)
    store = _FakeRedisStore()
    cache = _fake_cache_with_store(store)
    monkeypatch.setattr(
        "src.utils.cache.redis_cache.get_cache_client",
        create_autospec(lambda: cache, return_value=cache),
    )
    get_db_conn, _, executed = _make_autospec_db()
    monkeypatch.setattr(oauth_tokens_db, "get_db_connection", get_db_conn)

    device_codes = iter(["dc-old", "dc-new"])

    async def _device_code(user_id=None, owner_user_id=None):
        code = next(device_codes)
        return {"device_code": code, "user_code": f"UC-{code}", "verification_url": "https://auth.x.ai/device", "interval": 5, "expires_in": 600}

    monkeypatch.setattr(
        oauth_native_app,
        "xai_request_device_code",
        create_autospec(oauth_native_app.xai_request_device_code, side_effect=_device_code),
    )
    team_xai_key = f"oauth:xai:device:team:{TEAM_OWNER_ID}"
    await oauth_native_app.team_xai_device_initiate(admin_user_id=SECOND_PM_ID)
    old_raw = store.store[team_xai_key]

    poll_release: asyncio.Future[dict] = asyncio.get_event_loop().create_future()
    real_poll = oauth_native_app.xai_poll_device_authorization

    async def _held_poll(*args, **kwargs):
        return await poll_release

    monkeypatch.setattr(
        oauth_native_app,
        "xai_poll_device_authorization",
        create_autospec(real_poll, side_effect=_held_poll),
    )

    poll_task = asyncio.ensure_future(oauth_native_app.team_xai_device_poll(admin_user_id=SECOND_PM_ID))
    await asyncio.sleep(0)

    # Mid-flight: disconnect clears the flow; a newer sign-in starts.
    await oauth_native_app.team_xai_disconnect(admin_user_id=HOLDER_ID)
    await oauth_native_app.team_xai_device_initiate(admin_user_id=SECOND_PM_ID)
    new_raw = store.store[team_xai_key]
    assert new_raw != old_raw

    # The slow_down answer arrives: the old poll must not touch the new flow.
    poll_release.set_result({"pending": True, "interval": 9})
    with pytest.raises(HTTPException) as late:
        await poll_task
    assert late.value.status_code == 400
    assert "cancelled or replaced" in str(late.value.detail)
    assert store.store[team_xai_key] == new_raw

    # And with no newer sign-in, the cleared key stays cleared.
    await store.delete(team_xai_key)
    store.store[team_xai_key] = old_raw
    poll2_release: asyncio.Future[dict] = asyncio.get_event_loop().create_future()

    async def _held_poll2(*args, **kwargs):
        return await poll2_release

    monkeypatch.setattr(
        oauth_native_app,
        "xai_poll_device_authorization",
        create_autospec(real_poll, side_effect=_held_poll2),
    )
    poll2 = asyncio.ensure_future(oauth_native_app.team_xai_device_poll(admin_user_id=SECOND_PM_ID))
    await asyncio.sleep(0)
    await store.delete(team_xai_key)
    poll2_release.set_result({"pending": True, "interval": 9})
    with pytest.raises(HTTPException) as late2:
        await poll2
    assert late2.value.status_code == 400
    assert team_xai_key not in store.store


@pytest.mark.asyncio
async def test_xai_approval_in_flight_when_admin_disconnects_does_not_revive(
    monkeypatch: pytest.MonkeyPatch,
):
    _enable_team_sharing(monkeypatch)
    store = _FakeRedisStore()
    cache = _fake_cache_with_store(store)
    monkeypatch.setattr(
        "src.utils.cache.redis_cache.get_cache_client",
        create_autospec(lambda: cache, return_value=cache),
    )
    get_db_conn, _, executed = _make_autospec_db()
    monkeypatch.setattr(oauth_tokens_db, "get_db_connection", get_db_conn)

    import src.dalton.llm.providers.xai_grok.oauth as xai_oauth_mod

    fake_xai_save = create_autospec(xai_oauth_mod.save_xai_tokens)
    monkeypatch.setattr(oauth_native_app, "save_xai_tokens", fake_xai_save)

    async def _device_code(user_id=None, owner_user_id=None):
        return {"device_code": "dc-old", "user_code": "UC-OLD", "verification_url": "https://auth.x.ai/device", "interval": 5, "expires_in": 600}

    monkeypatch.setattr(
        oauth_native_app,
        "xai_request_device_code",
        create_autospec(oauth_native_app.xai_request_device_code, side_effect=_device_code),
    )
    await oauth_native_app.team_xai_device_initiate(admin_user_id=SECOND_PM_ID)
    poll_release: asyncio.Future[dict] = asyncio.get_event_loop().create_future()
    real_poll = oauth_native_app.xai_poll_device_authorization

    async def _held_poll(*args, **kwargs):
        return await poll_release

    monkeypatch.setattr(
        oauth_native_app,
        "xai_poll_device_authorization",
        create_autospec(real_poll, side_effect=_held_poll),
    )

    poll_task = asyncio.ensure_future(oauth_native_app.team_xai_device_poll(admin_user_id=SECOND_PM_ID))
    await asyncio.sleep(0)
    await oauth_native_app.team_xai_disconnect(admin_user_id=HOLDER_ID)

    poll_release.set_result({"access_token": "late-tok", "refresh_token": "late-ref", "expires_in": 3600})
    with pytest.raises(HTTPException) as late:
        await poll_task
    assert late.value.status_code == 400
    fake_xai_save.assert_not_awaited()
    assert not any("INSERT INTO user_oauth_tokens" in str(sql) for sql, _ in executed)


@pytest.mark.asyncio
async def test_antigravity_old_callback_after_disconnect_and_new_login(
    monkeypatch: pytest.MonkeyPatch,
):
    """A paste callback reads its flow, spends the authorization, and only then
    finds a disconnect plus a newer login landed: the old authorization refuses
    to save, the newer login's flow survives, and the stored row stays gone."""
    _enable_team_sharing(monkeypatch)
    store = _FakeRedisStore()
    cache = _fake_cache_with_store(store)
    monkeypatch.setattr(
        "src.utils.cache.redis_cache.get_cache_client",
        create_autospec(lambda: cache, return_value=cache),
    )
    get_db_conn, _, executed = _make_autospec_db()
    monkeypatch.setattr(oauth_tokens_db, "get_db_connection", get_db_conn)

    fake_upsert = create_autospec(agy_oauth_mod.upsert_oauth_tokens, return_value=None)
    monkeypatch.setattr(agy_oauth_mod, "upsert_oauth_tokens", fake_upsert)

    team_agy_key = f"oauth:antigravity:team:{TEAM_OWNER_ID}"
    team_agy_done_key = f"oauth:antigravity:done:team:{TEAM_OWNER_ID}"
    team_agy_cur_key = f"oauth:antigravity:current:team:{TEAM_OWNER_ID}"
    from src.dalton.personal_credentials import record_oauth_state_binding

    flow1 = json.dumps({
        "verifier": "v1", "state": "s1", "port": 51121, "redirect_uri": "http://localhost:51121/callback",
        "actor_user_id": SECOND_PM_ID, "owner_user_id": TEAM_OWNER_ID, "credential_scope": "team",
    })
    store.store[team_agy_key] = flow1
    store.store[team_agy_cur_key] = agy_oauth_mod._flow_marker(
        flow1, actor_user_id=SECOND_PM_ID, scope="team"
    )
    await record_oauth_state_binding(
        cache,
        provider_key="antigravity",
        state="s1",
        actor_user_id=SECOND_PM_ID,
        owner_user_id=TEAM_OWNER_ID,
        scope="team",
    )

    exchange_release: asyncio.Future[dict] = asyncio.get_event_loop().create_future()

    async def _held_exchange(code, verifier, redirect_uri):
        return await exchange_release

    monkeypatch.setattr(
        agy_oauth_mod,
        "exchange_code",
        create_autospec(agy_oauth_mod.exchange_code, side_effect=_held_exchange),
    )

    paste_task = asyncio.ensure_future(
        agy_oauth_mod.submit_callback_url(
            SECOND_PM_ID,
            "http://localhost:51121/callback?code=old-code&state=s1",
            owner_user_id=TEAM_OWNER_ID,
            scope="team",
        )
    )
    await asyncio.sleep(0)  # the paste has read flow1 and holds in the exchange

    # Mid-flight: disconnect, then a newer login writes its own flow.
    await oauth_native_app.team_antigravity_disconnect(admin_user_id=HOLDER_ID)
    flow2 = json.dumps({
        "verifier": "v2", "state": "s2", "port": 51122, "redirect_uri": "http://localhost:51122/callback",
        "actor_user_id": SECOND_PM_ID, "owner_user_id": TEAM_OWNER_ID, "credential_scope": "team",
    })
    store.store[team_agy_key] = flow2
    store.store[team_agy_cur_key] = agy_oauth_mod._flow_id(flow2)

    exchange_release.set_result({"access_token": "old-agy-tok", "refresh_token": "old-ref", "id_token": "", "expires_in": 3600})
    with pytest.raises(ValueError):
        await paste_task
    fake_upsert.assert_not_awaited()
    # The newer login's flow is untouched; no done marker for the old one.
    assert store.store[team_agy_key] == flow2
    assert team_agy_done_key not in store.store
    assert not any("INSERT INTO user_oauth_tokens" in str(sql) for sql, _ in executed)


@pytest.mark.asyncio
async def test_antigravity_save_without_cache_refuses(monkeypatch: pytest.MonkeyPatch):
    """No pending-flow store means no verifiable login: the save refuses with a
    clear error instead of writing unconditionally."""
    _enable_team_sharing(monkeypatch)
    disabled = create_autospec(RedisCacheClient(), instance=True)
    disabled.enabled = False
    monkeypatch.setattr(
        "src.utils.cache.redis_cache.get_cache_client",
        create_autospec(lambda: disabled, return_value=disabled),
    )
    fake_upsert = create_autospec(agy_oauth_mod.upsert_oauth_tokens, return_value=None)
    monkeypatch.setattr(agy_oauth_mod, "upsert_oauth_tokens", fake_upsert)

    with pytest.raises(ValueError) as refused:
        await agy_oauth_mod._finalize_token_save(
            SECOND_PM_ID,
            {"access_token": "t", "refresh_token": "r", "id_token": "", "expires_in": 3600},
            expected_flow_raw="{}",
        )
    assert "cannot be verified" in str(refused.value)
    fake_upsert.assert_not_awaited()


@pytest.mark.asyncio
async def test_antigravity_stale_done_marker_cannot_complete_newer_login(
    monkeypatch: pytest.MonkeyPatch,
):
    """The completion marker rides the save's connection-lock section: an old
    callback that saved its tokens cannot mark completion AFTER a disconnect
    and a newer login landed — the newer login's poll stays pending instead of
    being reported complete."""
    _enable_team_sharing(monkeypatch)
    store = _FakeRedisStore()
    cache = _fake_cache_with_store(store)
    monkeypatch.setattr(
        "src.utils.cache.redis_cache.get_cache_client",
        create_autospec(lambda: cache, return_value=cache),
    )
    get_db_conn, _, executed = _make_autospec_db()
    monkeypatch.setattr(oauth_tokens_db, "get_db_connection", get_db_conn)

    team_agy_key = f"oauth:antigravity:team:{TEAM_OWNER_ID}"
    team_agy_done_key = f"oauth:antigravity:done:team:{TEAM_OWNER_ID}"
    team_agy_cur_key = f"oauth:antigravity:current:team:{TEAM_OWNER_ID}"
    flow1 = json.dumps({"verifier": "v1", "state": "s1", "port": 51121, "redirect_uri": "http://localhost:51121/callback"})
    flow1_marker = agy_oauth_mod._flow_marker(
        flow1, actor_user_id=SECOND_PM_ID, scope="team"
    )
    store.store[team_agy_key] = flow1
    store.store[team_agy_cur_key] = flow1_marker

    # Hold the save mid-critical-section (the token write), Future-gated.
    upsert_release: asyncio.Future[None] = asyncio.get_event_loop().create_future()

    async def _held_upsert(**kwargs):
        await upsert_release

    fake_upsert = create_autospec(agy_oauth_mod.upsert_oauth_tokens, side_effect=_held_upsert)
    monkeypatch.setattr(agy_oauth_mod, "upsert_oauth_tokens", fake_upsert)

    save_task = asyncio.ensure_future(
        agy_oauth_mod._finalize_token_save(
            SECOND_PM_ID,
            {"access_token": "old-agy-tok", "refresh_token": "old-ref", "id_token": "", "expires_in": 3600},
            expected_flow_raw=flow1,
            owner_user_id=TEAM_OWNER_ID,
            scope="team",
        )
    )
    await asyncio.sleep(0)  # the save holds inside its critical section

    # "Saved tokens and released the lock": the save finishes here.
    upsert_release.set_result(None)
    await save_task
    fake_upsert.assert_awaited_once()
    assert store.store[team_agy_done_key] == flow1_marker

    # Disconnect + a newer login land after the save.
    await oauth_native_app.team_antigravity_disconnect(admin_user_id=HOLDER_ID)
    flow2 = json.dumps({"verifier": "v2", "state": "s2", "port": 51122, "redirect_uri": "http://localhost:51122/callback"})
    store.store[team_agy_key] = flow2
    store.store[team_agy_cur_key] = agy_oauth_mod._flow_marker(
        flow2, actor_user_id=SECOND_PM_ID, scope="team"
    )

    # The old callback has nothing left to write, so the newer login's poll stays pending.
    resp = await oauth_native_app.team_antigravity_poll(admin_user_id=SECOND_PM_ID)
    assert resp == {"pending": True}
    assert team_agy_done_key not in store.store
    assert store.store[team_agy_key] == flow2
    delete_params = [p for sql, p in executed if "DELETE FROM user_oauth_tokens" in str(sql)]
    assert any(p == (TEAM_OWNER_ID, "antigravity-oauth") for p in delete_params)


# ---------------------------------------------------------------------------
# 9. Backlog P1: All shared-credential writes require admin; internal non-admin
#    and external members are rejected before any DB / Redis write; mid-flow
#    demotion rejects callback/poll; non-team mode & preferences unaffected
# ---------------------------------------------------------------------------

EXTERNAL_ID = "44444444-4444-4444-8444-444444444444"


@pytest.mark.asyncio
async def test_all_oauth_and_key_write_entrypoints_reject_non_admin_and_external_before_any_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In team mode, both internal non-admin (`MEMBER_ID`) and external member
    (`EXTERNAL_ID`) are rejected with HTTP 403 at every credential write /
    OAuth initiate / poll / callback entry point BEFORE any DB or Redis read/write."""
    _enable_team_sharing(monkeypatch)
    monkeypatch.setenv("DALTON_ALLOWED_EMAILS", "owner@everflow.ai,member@everflow.ai")
    settings_mod.get_dalton_config.cache_clear()
    from tests.unit.dalton.conftest import wire_db_roster_doubles

    wire_db_roster_doubles(
        monkeypatch,
        roles_by_id={
            HOLDER_ID: "admin",
            SECOND_PM_ID: "admin",
            MEMBER_ID: "internal",
            EXTERNAL_ID: "external",
        },
        holder_user_id=HOLDER_ID,
        patch_members_db=False,
    )

    from src.dalton.access_tiers import get_user_tier

    async def _fake_get_user(uid: str) -> dict[str, Any] | None:
        if uid == MEMBER_ID:
            return {"user_id": MEMBER_ID, "email": "member@everflow.ai"}
        if uid == EXTERNAL_ID:
            return {"user_id": EXTERNAL_ID, "email": "guest@external.example"}
        return {"user_id": uid, "email": "owner@everflow.ai"}

    monkeypatch.setattr(
        user_db,
        "get_user",
        create_autospec(user_db.get_user, side_effect=_fake_get_user),
    )
    assert await get_user_tier(HOLDER_ID) == "admin"
    assert await get_user_tier(SECOND_PM_ID) == "admin"
    assert await get_user_tier(MEMBER_ID) == "internal"
    assert await get_user_tier(EXTERNAL_ID) == "external"
    assert cred_mod.is_credential_admin(HOLDER_ID) is True
    assert cred_mod.is_credential_admin(SECOND_PM_ID) is True
    assert cred_mod.is_credential_admin(MEMBER_ID) is False
    assert cred_mod.is_credential_admin(EXTERNAL_ID) is False

    # Strict autospec spies for DB, Redis, throttle, and upstream OAuth helpers:
    # none of them may be called when a non-admin or external user hits any write endpoint.
    get_db_spy = create_autospec(oauth_tokens_db.get_db_connection)
    monkeypatch.setattr(oauth_tokens_db, "get_db_connection", get_db_spy)
    monkeypatch.setattr(api_keys_db, "get_db_connection", get_db_spy)

    cache_spy = create_autospec(RedisCacheClient(), instance=True)
    get_cache_spy = create_autospec(lambda: cache_spy, return_value=cache_spy)
    monkeypatch.setattr("src.utils.cache.redis_cache.get_cache_client", get_cache_spy)

    throttle_spy = create_autospec(oauth_app.throttle)
    monkeypatch.setattr(oauth_app, "throttle", throttle_spy)
    conn_change_spy = create_autospec(oauth_app.connection_change)
    monkeypatch.setattr(oauth_app, "connection_change", conn_change_spy)
    monkeypatch.setattr(oauth_native_app, "connection_change", conn_change_spy)
    monkeypatch.setattr(oauth_tokens_db, "connection_change", conn_change_spy)

    upsert_oauth_spy = create_autospec(oauth_tokens_db.upsert_oauth_tokens)
    monkeypatch.setattr(oauth_tokens_db, "upsert_oauth_tokens", upsert_oauth_spy)
    monkeypatch.setattr(agy_oauth_mod, "upsert_oauth_tokens", upsert_oauth_spy)

    muse_req_spy = create_autospec(oauth_native_app.muse_request_device_code)
    muse_poll_spy = create_autospec(oauth_native_app.muse_poll_device_authorization)
    muse_save_spy = create_autospec(oauth_native_app.muse_save_minted_credentials)
    monkeypatch.setattr(oauth_native_app, "muse_request_device_code", muse_req_spy)
    monkeypatch.setattr(oauth_native_app, "muse_poll_device_authorization", muse_poll_spy)
    monkeypatch.setattr(oauth_native_app, "muse_save_minted_credentials", muse_save_spy)

    xai_req_spy = create_autospec(oauth_native_app.xai_request_device_code)
    xai_poll_spy = create_autospec(oauth_native_app.xai_poll_device_authorization)
    xai_save_spy = create_autospec(oauth_native_app.save_xai_tokens)
    monkeypatch.setattr(oauth_native_app, "xai_request_device_code", xai_req_spy)
    monkeypatch.setattr(oauth_native_app, "xai_poll_device_authorization", xai_poll_spy)
    monkeypatch.setattr(oauth_native_app, "save_xai_tokens", xai_save_spy)

    agy_start_spy = create_autospec(oauth_native_app.antigravity_start_login)
    agy_submit_spy = create_autospec(oauth_native_app.antigravity_submit_callback_url)
    monkeypatch.setattr(oauth_native_app, "antigravity_start_login", agy_start_spy)
    monkeypatch.setattr(oauth_native_app, "antigravity_submit_callback_url", agy_submit_spy)

    # Every team write route uses AdminSessionUserId (require_deployment_admin_session),
    # and team-scoped Antigravity / store_oauth_tokens_for_owner helpers reject non-admin
    # and external callers with 403 before touching DB or Redis.
    from src.dalton.app import team_credentials_router as team_router_mod
    from src.dalton.deployment_credentials import auth as deploy_auth
    from src.dalton.personal_credentials import store_oauth_tokens_for_owner
    from src.server.services.oauth_protocol import TokenSet

    # Verify every team write route binds require_deployment_admin_session
    team_write_routes = [
        (r, m)
        for router in (
            team_router_mod.api_keys_router,
            team_router_mod.oauth_router,
            oauth_native_app.team_router,
        )
        for r in router.routes
        for m in getattr(r, "methods", set())
        if m in {"PUT", "POST", "DELETE"}
    ]
    assert len(team_write_routes) >= 16
    for route, _method in team_write_routes:
        dep_calls = {d.call for d in route.dependant.dependencies}
        assert deploy_auth.require_deployment_admin_session in dep_calls, (
            f"Team write route {route.path} missing require_deployment_admin_session"
        )

    for caller_id in (MEMBER_ID, EXTERNAL_ID):
        for call in [
            lambda uid=caller_id: store_oauth_tokens_for_owner(
                uid,
                TEAM_OWNER_ID,
                "codex-oauth",
                TokenSet(
                    access_token="a",
                    refresh_token="r",
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                ),
            ),
            lambda uid=caller_id: agy_oauth_mod.start_login(
                uid, owner_user_id=TEAM_OWNER_ID, scope="team"
            ),
            lambda uid=caller_id: agy_oauth_mod.submit_callback_url(
                uid,
                "http://localhost:51121/oauth-callback?code=c&state=s",
                owner_user_id=TEAM_OWNER_ID,
                scope="team",
            ),
            lambda uid=caller_id: agy_oauth_mod._finalize_token_save(
                uid,
                {"access_token": "a", "refresh_token": "r", "id_token": "", "expires_in": 3600},
                expected_flow_raw="{}",
                owner_user_id=TEAM_OWNER_ID,
                scope="team",
            ),
        ]:
            with pytest.raises(HTTPException) as exc_info:
                await call()
            assert exc_info.value.status_code == 403
            assert exc_info.value.detail == "团队共用连接只能由管理员设置。"

        # Loopback Google callback in team scope also refuses non-admin without touching Redis or DB
        reader = asyncio.StreamReader()
        reader.feed_data(b"GET /callback?code=code-1&state=state-1 HTTP/1.1\r\nHost: localhost\r\n\r\n")
        reader.feed_eof()
        writer = create_autospec(asyncio.StreamWriter, instance=True)
        written_bytes: list[bytes] = []
        writer.write.side_effect = written_bytes.append
        srv_fut: asyncio.Future[asyncio.AbstractServer] = asyncio.get_running_loop().create_future()
        await agy_oauth_mod._handle_google_callback(
            reader,
            writer,
            caller_id,
            "verifier-1",
            "state-1",
            srv_fut,
            owner_user_id=TEAM_OWNER_ID,
            scope="team",
        )
        assert any(b"HTTP/1.1 403 Forbidden" in chunk for chunk in written_bytes)

    get_db_spy.assert_not_called()
    get_cache_spy.assert_not_called()
    cache_spy.set.assert_not_called()
    cache_spy.claim.assert_not_called()
    cache_spy.swap.assert_not_called()
    throttle_spy.assert_not_called()
    conn_change_spy.assert_not_called()
    upsert_oauth_spy.assert_not_called()
    muse_req_spy.assert_not_called()
    muse_poll_spy.assert_not_called()
    muse_save_spy.assert_not_called()
    xai_req_spy.assert_not_called()
    xai_poll_spy.assert_not_called()
    xai_save_spy.assert_not_called()
    agy_start_spy.assert_not_called()
    agy_submit_spy.assert_not_called()


@pytest.mark.asyncio
async def test_oauth_demotion_mid_flow_rejects_callback_and_poll_without_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When an admin (`SECOND_PM_ID`) initiates team OAuth and is demoted while the
    upstream poll/exchange is in flight, the commit step re-checks live admin status
    and rejects with 403 before claiming the flow or writing tokens."""
    from src.dalton.app import team_credentials_router as team_router_mod

    _enable_team_sharing(monkeypatch)
    store = _FakeRedisStore()
    cache = _fake_cache_with_store(store)
    monkeypatch.setattr(
        "src.utils.cache.redis_cache.get_cache_client",
        create_autospec(lambda: cache, return_value=cache),
    )
    get_db_conn, _, executed = _make_autospec_db()
    monkeypatch.setattr(oauth_tokens_db, "get_db_connection", get_db_conn)

    from src.dalton.app.oauth_native import AntigravityCallbackRequest

    monkeypatch.setattr(
        oauth_native_app,
        "xai_request_device_code",
        create_autospec(
            oauth_native_app.xai_request_device_code,
            return_value={
                "device_code": "dc-xai",
                "user_code": "UC-XAI",
                "verification_url": "https://auth.x.ai/device",
                "interval": 5,
                "expires_in": 600,
            },
        ),
    )

    await oauth_native_app.team_xai_device_initiate(admin_user_id=SECOND_PM_ID)
    team_agy_key = f"oauth:antigravity:team:{TEAM_OWNER_ID}"
    team_agy_cur_key = f"oauth:antigravity:current:team:{TEAM_OWNER_ID}"
    agy_flow = json.dumps(
        {
            "verifier": "v-agy",
            "state": "s-agy",
            "port": 51121,
            "redirect_uri": "http://localhost:51121/oauth-callback",
            "actor_user_id": SECOND_PM_ID,
            "owner_user_id": TEAM_OWNER_ID,
            "credential_scope": "team",
        }
    )
    store.store[team_agy_key] = agy_flow
    store.store[team_agy_cur_key] = agy_oauth_mod._flow_id(agy_flow)

    fake_xai_save = create_autospec(oauth_native_app.save_xai_tokens)
    monkeypatch.setattr(oauth_native_app, "save_xai_tokens", fake_xai_save)
    fake_agy_upsert = create_autospec(agy_oauth_mod.upsert_oauth_tokens)
    monkeypatch.setattr(agy_oauth_mod, "upsert_oauth_tokens", fake_agy_upsert)

    xai_release: asyncio.Future[dict[str, Any]] = asyncio.get_event_loop().create_future()

    async def _held_xai_poll(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return await xai_release

    monkeypatch.setattr(
        oauth_native_app,
        "xai_poll_device_authorization",
        create_autospec(oauth_native_app.xai_poll_device_authorization, side_effect=_held_xai_poll),
    )
    agy_release: asyncio.Future[dict[str, Any]] = asyncio.get_event_loop().create_future()

    async def _held_agy_exchange(code: str, verifier: str, redirect_uri: str) -> dict[str, Any]:
        return await agy_release

    monkeypatch.setattr(
        agy_oauth_mod,
        "exchange_code",
        create_autospec(agy_oauth_mod.exchange_code, side_effect=_held_agy_exchange),
    )

    xai_task = asyncio.ensure_future(oauth_native_app.team_xai_device_poll(admin_user_id=SECOND_PM_ID))
    agy_task = asyncio.ensure_future(
        oauth_native_app.team_antigravity_callback(
            admin_user_id=SECOND_PM_ID,
            body=AntigravityCallbackRequest(
                callback_input="http://localhost:51121/oauth-callback?code=c&state=s-agy"
            ),
        )
    )
    await asyncio.sleep(0)

    # Demote SECOND_PM_ID in DB while both upstream exchanges are in flight
    _enable_team_sharing(monkeypatch, pm_ids=HOLDER_ID)
    assert cred_mod.is_credential_admin(SECOND_PM_ID) is False
    assert cred_mod.is_credential_admin(HOLDER_ID) is True

    xai_release.set_result({"access_token": "tok", "refresh_token": "ref", "expires_in": 3600})
    agy_release.set_result({"access_token": "tok", "refresh_token": "ref", "id_token": "", "expires_in": 3600})

    with pytest.raises(HTTPException) as exc_xai:
        await xai_task
    assert exc_xai.value.status_code == 403

    with pytest.raises(HTTPException) as exc_agy:
        await agy_task
    assert exc_agy.value.status_code == 403

    # Also verify team_router_mod route references stay intact
    assert team_router_mod.oauth_router is not None
    fake_xai_save.assert_not_awaited()
    fake_agy_upsert.assert_not_awaited()
    assert executed == []
    assert team_agy_key in store.store
    assert f"oauth:xai:device:team:{TEAM_OWNER_ID}" in store.store


@pytest.mark.asyncio
async def test_non_team_mode_and_personal_model_preferences_unaffected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When `credentials.sharing == 'off'`, non-admin users can write their own
    API keys and OAuth credentials; in team mode, personal default model
    selection (`PUT /api/v1/users/me/preferences`) remains open to non-admins."""
    # 1. Non-team mode (`sharing="off"`): non-admin member can write own API keys and initiate OAuth
    _enable_team_sharing(monkeypatch, sharing="off")
    assert cred_mod.is_team_credential_sharing_enabled() is False
    assert cred_mod.is_credential_admin(MEMBER_ID) is True
    assert cred_mod.is_credential_admin(EXTERNAL_ID) is True

    monkeypatch.setattr(
        api_keys_app,
        "_get_custom_providers",
        create_autospec(api_keys_app._get_custom_providers, return_value=[]),
    )
    fake_upsert_key = create_autospec(api_keys_app.upsert_api_key, return_value=None)
    fake_inv_byok = create_autospec(api_keys_app.invalidate_byok_cache, return_value=None)
    fake_inv_models = create_autospec(api_keys_app.invalidate_available_models, return_value=None)
    fake_get_keys = create_autospec(
        api_keys_app.get_user_api_keys,
        return_value={"byok_enabled": True, "keys": {"openai": "sk-...1234"}, "base_urls": {}},
    )
    fake_complete = create_autospec(onboarding_svc.maybe_complete_personalization, return_value=None)
    monkeypatch.setattr(api_keys_app, "upsert_api_key", fake_upsert_key)
    monkeypatch.setattr(api_keys_app, "invalidate_byok_cache", fake_inv_byok)
    monkeypatch.setattr(api_keys_app, "invalidate_available_models", fake_inv_models)
    monkeypatch.setattr(api_keys_app, "get_user_api_keys", fake_get_keys)
    monkeypatch.setattr(onboarding_svc, "maybe_complete_personalization", fake_complete)
    monkeypatch.setattr(api_keys_app, "key_writes", _no_key_transaction)

    res = await api_keys_app.update_api_keys(
        body=UpdateApiKeysRequest(api_keys={"openai": "sk-personal-1234"}),
        user_id=MEMBER_ID,
    )
    assert res["byok_enabled"] is True
    fake_upsert_key.assert_awaited_once_with(
        MEMBER_ID, "openai", "sk-personal-1234", base_url=None, conn=None, owner_user_id=MEMBER_ID
    )

    # 2. In team mode, personal default model preferences still succeed for non-admin MEMBER_ID
    _enable_team_sharing(monkeypatch, sharing="team")
    assert cred_mod.is_credential_admin(MEMBER_ID) is False

    import src.server.app.users as users_app
    from src.server.models.user import UserPreferencesUpdate

    get_db_prefs, _, _ = _make_autospec_db(fetchone_row={"model_preference": {}})
    monkeypatch.setattr(users_app, "get_db_connection", get_db_prefs)
    monkeypatch.setattr(
        users_app,
        "db_get_user",
        create_autospec(users_app.db_get_user, return_value={"user_id": MEMBER_ID, "email": "member@everflow.ai"}),
    )
    monkeypatch.setattr(
        users_app,
        "db_get_user_preferences",
        create_autospec(users_app.db_get_user_preferences, return_value={"model_preference": {}}),
    )
    monkeypatch.setattr(
        users_app,
        "db_lock_user_preferences",
        create_autospec(users_app.db_lock_user_preferences, return_value={"model_preference": {}}),
    )
    now_dt = datetime.now(timezone.utc)
    fake_upsert_prefs = create_autospec(
        users_app.upsert_user_preferences,
        return_value={
            "user_preference_id": "11111111-1111-4111-8111-111111111111",
            "user_id": MEMBER_ID,
            "risk_preference": None,
            "investment_preference": None,
            "agent_preference": None,
            "other_preference": {"preferred_flash_model": "gpt-5-mini"},
            "model_preference": {},
            "created_at": now_dt,
            "updated_at": now_dt,
        },
    )
    monkeypatch.setattr(users_app, "upsert_user_preferences", fake_upsert_prefs)
    monkeypatch.setattr(
        users_app,
        "invalidate_user_prefs_cache",
        create_autospec(users_app.invalidate_user_prefs_cache, return_value=None),
    )
    monkeypatch.setattr(
        users_app,
        "invalidate_user_profile_cache",
        create_autospec(users_app.invalidate_user_profile_cache, return_value=None),
    )
    monkeypatch.setattr(
        users_app,
        "maybe_complete_onboarding",
        create_autospec(users_app.maybe_complete_onboarding, return_value=None),
    )
    prefs_res = await users_app.update_preferences(
        request=UserPreferencesUpdate(),
        user_id=MEMBER_ID,
    )
    assert prefs_res is not None
    fake_upsert_prefs.assert_awaited_once()

