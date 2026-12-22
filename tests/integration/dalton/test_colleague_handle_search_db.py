"""The colleague-workspace handle search SQL runs on real Postgres (first page and next page)."""

from __future__ import annotations

import datetime as dt
import uuid
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.asyncio


async def test_colleague_handle_candidate_query_executes(seed_workspace, patched_get_db_connection):
    from src.dalton import sharing
    from src.dalton.database import thread_handles

    user_id = seed_workspace["user_id"]
    with patch.object(sharing, "_sharing_auth_enabled", autospec=True, return_value=True):
        first = await thread_handles._query_colleague_handle_candidates(
            user_id, "nvda", fetch_limit=5, needed=2
        )
        later = await thread_handles._query_colleague_handle_candidates(
            user_id,
            "nvda",
            fetch_limit=5,
            needed=2,
            workspace_id=str(seed_workspace["workspace_id"]),
            shared=[str(uuid.uuid4())],
            after=(True, dt.datetime.now(dt.timezone.utc), str(uuid.uuid4())),
        )
    assert first == []
    assert later == []
