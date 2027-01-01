"""Real-database integration test for ``update_oauth_plan_identity``."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.dalton.llm.plan_identity import update_oauth_plan_identity
from src.server.database import oauth_tokens as oauth_tokens_db


@pytest.mark.integration
@pytest.mark.asyncio
async def test_update_oauth_plan_identity_guard_and_columns(
    test_db_pool,
    patched_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only updates email (when non-None) and plan_type when refresh_token matches;
    never touches updated_at, account_id, tokens, or needs_reauth_at."""
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-encryption-key-plan-identity")
    user_id = "u-plan-identity-db"
    provider = "claude-oauth"
    expires_at = datetime.now(timezone.utc) + timedelta(hours=2)

    async with test_db_pool.connection() as conn:
        await conn.execute(
            "INSERT INTO users (user_id, email) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (user_id, "owner@example.com"),
        )
        await conn.execute(
            "DELETE FROM user_oauth_tokens WHERE user_id = %s AND provider = %s",
            (user_id, provider),
        )
    try:
        await oauth_tokens_db.upsert_oauth_tokens(
            user_id=user_id,
            provider=provider,
            access_token="acc-initial",
            refresh_token="ref-current",
            account_id="acct-original",
            email="old@example.com",
            plan_type="old-plan",
            expires_at=expires_at,
            owner_user_id=user_id,
        )
        before = await oauth_tokens_db.get_oauth_tokens(
            user_id, provider, owner_user_id=user_id
        )
        assert before is not None

        # 1. Mismatched refresh token -> no update.
        changed_wrong = await update_oauth_plan_identity(
            user_id,
            provider,
            expected_refresh_token="ref-stale",
            email="wrong@example.com",
            plan_type="WrongTier",
        )
        assert changed_wrong is False
        after_wrong = await oauth_tokens_db.get_oauth_tokens(
            user_id, provider, owner_user_id=user_id
        )
        assert after_wrong is not None
        assert after_wrong["email"] == "old@example.com"
        assert after_wrong["plan_type"] == "old-plan"

        # 2. Matching refresh token with email=None -> keeps email, updates plan_type only.
        changed_plan = await update_oauth_plan_identity(
            user_id,
            provider,
            expected_refresh_token="ref-current",
            email=None,
            plan_type="Ultra",
        )
        assert changed_plan is True
        after_plan = await oauth_tokens_db.get_oauth_tokens(
            user_id, provider, owner_user_id=user_id
        )
        assert after_plan is not None
        assert after_plan["email"] == "old@example.com"
        assert after_plan["plan_type"] == "Ultra"
        assert after_plan["account_id"] == before["account_id"]
        assert after_plan["access_token"] == before["access_token"]
        assert after_plan["refresh_token"] == before["refresh_token"]
        assert after_plan["updated_at"] == before["updated_at"]
        assert after_plan["needs_reauth_at"] == before["needs_reauth_at"]

        # 3. Matching refresh token with email set -> updates both email and plan_type.
        changed_both = await update_oauth_plan_identity(
            user_id,
            provider,
            expected_refresh_token="ref-current",
            email="user@example.com",
            plan_type=None,
        )
        assert changed_both is True
        after_both = await oauth_tokens_db.get_oauth_tokens(
            user_id, provider, owner_user_id=user_id
        )
        assert after_both is not None
        assert after_both["email"] == "user@example.com"
        assert after_both["plan_type"] is None
        assert after_both["updated_at"] == before["updated_at"]
    finally:
        async with test_db_pool.connection() as conn:
            await conn.execute(
                "DELETE FROM user_oauth_tokens WHERE user_id = %s AND provider = %s",
                (user_id, provider),
            )
            await conn.execute("DELETE FROM users WHERE user_id = %s", (user_id,))
