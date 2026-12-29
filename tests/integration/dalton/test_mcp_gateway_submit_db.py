"""The MCP submission tools create their conversation on real PostgreSQL.

The unit tests stand in for ``create_thread``, so a value the table's own checks
refuse passes there and fails every call in production.
"""

from __future__ import annotations

import uuid
from unittest.mock import create_autospec

import pytest

from src.dalton.mcp_gateway import agent_tools, agent_tools_more
from tests.unit.dalton.test_mcp_gateway_step_a import _bind, _unbind, env  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

USER = "ext-user-1"


@pytest.fixture(autouse=True)
def _tuple_rows(patched_get_db_connection, monkeypatch):
    from tests.integration.thread_fixtures import app_rows

    app_rows(monkeypatch)


async def test_submissions_create_their_conversations(
    env,  # noqa: F811
    patched_get_db_connection,
    cleanup_tables,
    monkeypatch,
):
    workspace = uuid.uuid4()
    async with patched_get_db_connection() as conn:
        await conn.execute("INSERT INTO users (user_id) VALUES (%s)", (USER,))
        await conn.execute(
            "INSERT INTO workspaces (workspace_id, user_id, name, status)"
            " VALUES (%s, %s, 'W', 'running')",
            (workspace, USER),
        )
    threads = set()
    # One test for both: a module first imported here keeps this test's connection.
    for module, tool, arguments in (
        (agent_tools, "submit_research_task", {"prompt": "只回复OK"}),
        (agent_tools_more, "run_company_model", {"ticker": "NVDA", "mode": "build"}),
    ):
        dispatch = create_autospec(
            module._dispatch_thread_message_asgi,
            spec_set=True,
            return_value=(200, {"status": "dispatched", "run_id": str(uuid.uuid4())}),
        )
        monkeypatch.setattr(module, "_dispatch_thread_message_asgi", dispatch)
        tokens = _bind(auth="oauth")
        try:
            result = await env["server"].call_tool(
                tool, {"workspace_id": str(workspace), **arguments}
            )
        finally:
            _unbind(tokens)
        assert result.is_error is False, (tool, result)
        threads.add((dispatch.await_args.kwargs["thread_id"], "mcp", USER))

    async with patched_get_db_connection() as conn:
        cursor = await conn.execute(
            "SELECT conversation_thread_id::text AS id, platform, user_id"
            " FROM conversation_threads WHERE workspace_id = %s",
            (workspace,),
        )
        rows = {(r["id"], r["platform"], r["user_id"]) for r in await cursor.fetchall()}
    assert rows == threads
