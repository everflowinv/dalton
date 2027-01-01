"""Unit tests for try_claim_computer_for_start caller guard + archiving guard composition."""

from __future__ import annotations

import re
from unittest.mock import create_autospec, patch

import psycopg
import pytest
from psycopg import sql

from src.server.database import computer as C

COMPUTER_ID = "11111111-1111-4111-8111-111111111111"
WORKSPACE_ID = "22222222-2222-4222-8222-222222222222"


def _computer_row():
    return {
        "computer_id": COMPUTER_ID,
        "user_id": "user-1",
        "kind": "ssh",
        "provider_ref": "sbx-1",
        "name": "Dev box",
        "is_primary": False,
        "status": "starting",
        "resource_tier": "standard",
        "is_always_on": False,
        "platform_secret_version": 0,
        "mcp_config_version": 0,
        "root_dir": "/home/workspace",
        "layout_version": 0,
        "provider_config": {},
        "artifacts": {},
        "last_activity_at": None,
        "stopped_at": None,
        "created_at": None,
        "updated_at": None,
        "config": {},
        "start_claim_id": "claim-1",
        "shadowed_workspace_ids": [WORKSPACE_ID],
    }


@pytest.mark.asyncio
async def test_try_claim_computer_for_start_keeps_caller_guard_and_archiving_guard():
    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False
    cur.fetchone.return_value = _computer_row()

    claim_guard = sql.SQL("c.config->>'runtime_upgrade' = 'switching' AND c.name NOT LIKE '100%'")

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _fake_cursor():
        yield cur

    with (
        patch.object(C, "_computer_cursor", _fake_cursor),
        patch(
            "src.server.ports.workspace_status_pubsub.publish_status_change",
            autospec=True,
        ),
        patch.object(C, "_note_usage", autospec=True),
    ):
        claimed = await C.try_claim_computer_for_start(
            COMPUTER_ID,
            expected_provider_ref="sbx-1",
            require_provider_ref=True,
            guard=claim_guard,
        )

    assert claimed is not None
    # The claim comes first; the run ledger is written after it on the same connection.
    executed_sql = re.sub(r"\s+", " ", cur.execute.call_args_list[0][0][0])
    assert "c.provider_ref IS NOT DISTINCT FROM %(expected_ref)s" in executed_sql
    assert "AND (c.config->>'runtime_upgrade' = 'switching' AND c.name NOT LIKE '100%%')" in executed_sql
    assert "NOT COALESCE(c.config, '{}'::jsonb) @> '{\"archiving\": true}'::jsonb" in executed_sql
