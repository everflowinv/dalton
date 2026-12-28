"""Upstream migrations 189-193 on real PostgreSQL, under Dalton's own reads."""

from __future__ import annotations

import json
import uuid

from alembic import command
import psycopg
from psycopg.rows import dict_row
import pytest

from src.server.contracts.group_chat import chat_for, is_chat_conversation
from tests.integration.dalton._isolated_migration_db import (
    build_upstream_alembic_cfg,
    isolated_dalton_db,
)

pytestmark = [pytest.mark.integration]


@pytest.mark.asyncio
async def test_thread_rows_carry_what_the_group_chat_checks_index(seed_workspace):
    """Both checks raise KeyError on a row read without the bot columns."""
    from src.server.database.conversation import (
        create_thread,
        get_thread_auth_meta,
        get_thread_by_id,
    )

    thread_id = str(uuid.uuid4())
    await create_thread(thread_id, str(seed_workspace["workspace_id"]), "completed")
    for read in (get_thread_auth_meta, get_thread_by_id):
        row = await read(thread_id)
        assert row is not None
        assert chat_for(row) is None
        assert is_chat_conversation(row) is False


def test_193_leaves_the_claude_sign_in_and_its_choices(test_db_uri: str) -> None:
    models = {"preferred_model": "claude-opus-5-6-oauth", "fallback_models": ["claude-opus-5-5-low-oauth"]}
    with isolated_dalton_db(test_db_uri, target_revision="head", prefix="up193") as (dsn, _):
        upstream = build_upstream_alembic_cfg(dsn)
        command.downgrade(upstream, "192")
        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            conn.execute("INSERT INTO users (user_id) VALUES ('u193')")
            conn.execute(
                "INSERT INTO user_preferences (user_id, model_preference) VALUES ('u193', %s::jsonb)",
                (json.dumps(models),),
            )
            conn.execute(
                "INSERT INTO user_oauth_tokens (user_id, provider, access_token, refresh_token, account_id, expires_at)"
                " VALUES ('u193', 'claude-oauth', 'a', 'r', 'acct', NOW())"
            )
        command.upgrade(upstream, "193")
        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            assert conn.execute("SELECT version_num FROM alembic_version").fetchone()["version_num"] == "193"
            row = conn.execute("SELECT * FROM user_preferences WHERE user_id = 'u193'").fetchone()
            assert row["model_preference"] == models
            assert not (row["other_preference"] or {}).get("claude_sign_in_retired")
            assert conn.execute(
                "SELECT count(*) AS n FROM user_oauth_tokens WHERE user_id = 'u193' AND provider = 'claude-oauth'"
            ).fetchone()["n"] == 1
