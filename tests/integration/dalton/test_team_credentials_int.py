"""Integration test for team-shared model credentials against the `_test` database (`DALTON-HOOK(team-credentials)`)."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import create_autospec

import pytest

import src.dalton.settings as settings_mod
from src.dalton import access_tiers as access_tiers_mod
from src.dalton.auth.roles import set_user_role
from src.dalton.credentials import TEAM_CREDENTIAL_OWNER_ID
from src.dalton.llm.role_policy import explain_model_availability
from src.server.database import pool as pool_mod
from src.server.database.oauth_tokens import (
    delete_oauth_tokens,
    get_oauth_connection,
    get_oauth_tokens,
    upsert_oauth_tokens,
)
from src.server.database.user import create_user, get_user

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_ORIG_LOAD_BASE_CONFIG = settings_mod._load_base_dalton_config


async def test_member_reads_team_oauth_token_and_role_policy_marks_available(
    patched_get_db_connection,
    cleanup_tables,
    test_db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two users in `_test` DB: admin saves a personal token (member cannot read it), then saves a team token under `TEAM_CREDENTIAL_OWNER_ID` and member reads it and `role_policy` marks `*-oauth` models available."""
    admin_id = f"admin-{uuid.uuid4().hex[:8]}"
    member_id = f"member-{uuid.uuid4().hex[:8]}"

    # Pin environment before any DB writes so setup is deterministic and self-contained
    if not os.getenv("BYOK_ENCRYPTION_KEY"):
        monkeypatch.setenv("BYOK_ENCRYPTION_KEY", f"test-byok-key-{uuid.uuid4().hex}")
    monkeypatch.setenv("HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setattr(
        pool_mod,
        "get_db_connection_string",
        create_autospec(pool_mod.get_db_connection_string, return_value=test_db_uri),
    )
    monkeypatch.setattr(settings_mod, "_load_base_dalton_config", _ORIG_LOAD_BASE_CONFIG)
    settings_mod.get_dalton_config.cache_clear()
    access_tiers_mod.reset_access_tier_caches_for_test()

    await create_user(
        user_id=admin_id,
        email="admin@everflow.ai",
        name="Team Admin",
    )
    await create_user(
        user_id=member_id,
        email="member@everflow.ai",
        name="Team Member",
    )
    if await get_user(TEAM_CREDENTIAL_OWNER_ID) is None:
        await create_user(
            user_id=TEAM_CREDENTIAL_OWNER_ID,
            email="team@system.local",
            name="Team Credentials Owner",
        )
    await set_user_role(admin_id, "admin", granted_by="test")
    # Ensure a clean team codex-oauth slot even when reusing an existing system user row
    await delete_oauth_tokens(
        admin_id, "codex-oauth", owner_user_id=TEAM_CREDENTIAL_OWNER_ID
    )

    expires_at = datetime.now(timezone.utc) + timedelta(hours=2)

    try:
        # 1. Seed a personal OAuth token under admin_id: member cannot read it and `role_policy` marks codex-oauth models unavailable
        await upsert_oauth_tokens(
            user_id=admin_id,
            provider="codex-oauth",
            access_token="admin-personal-codex-token",
            refresh_token="admin-refresh-token",
            account_id="acct-admin-1",
            email="admin@everflow.ai",
            plan_type="pro",
            expires_at=expires_at,
            owner_user_id=admin_id,
        )

        assert await get_oauth_tokens(member_id, "codex-oauth") is None
        off_report = await explain_model_availability(user_id=member_id)
        codex_models = [
            k
            for k, v in off_report.items()
            if v.get("provider") == "codex-oauth"
            and "forbidden_for_roles" not in v.get("reasons", [])
            and "hidden" not in v.get("reasons", [])
        ]
        assert codex_models, "Expected at least one visible codex-oauth model in catalog"
        for mkey in codex_models:
            assert off_report[mkey]["available"] is False
            assert "oauth_not_connected" in off_report[mkey]["reasons"]

        # 2. Admin saves a team OAuth token under TEAM_CREDENTIAL_OWNER_ID: member reads it and `role_policy` marks codex-oauth models available
        await upsert_oauth_tokens(
            user_id=admin_id,
            provider="codex-oauth",
            access_token="team-live-codex-token",
            refresh_token="team-refresh-token",
            account_id="acct-team-1",
            email="team@everflow.ai",
            plan_type="pro",
            expires_at=expires_at,
            owner_user_id=TEAM_CREDENTIAL_OWNER_ID,
        )

        member_tok = await get_oauth_tokens(member_id, "codex-oauth")
        assert member_tok is not None
        assert member_tok["access_token"] == "team-live-codex-token"
        assert member_tok["account_id"] == "acct-team-1"
        assert member_tok["email"] == "team@everflow.ai"

        member_status = await get_oauth_connection(member_id, "codex-oauth")
        assert member_status is not None
        assert member_status["email"] == "team@everflow.ai"

        member_user_row = await get_user(member_id)
        assert member_user_row is not None
        assert member_user_row["user_id"] == member_id
        assert member_user_row["has_oauth_token"] is True

        team_report = await explain_model_availability(user_id=member_id)
        for mkey in codex_models:
            assert "oauth_not_connected" not in team_report[mkey]["reasons"]
            assert team_report[mkey]["available"] is True
    finally:
        settings_mod.get_dalton_config.cache_clear()
        await delete_oauth_tokens(admin_id, "codex-oauth", owner_user_id=admin_id)
        await delete_oauth_tokens(
            admin_id, "codex-oauth", owner_user_id=TEAM_CREDENTIAL_OWNER_ID
        )
        access_tiers_mod.reset_access_tier_caches_for_test()
