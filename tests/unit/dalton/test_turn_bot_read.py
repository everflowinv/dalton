"""A turn started off the web (an automation, a report back) brings no bot, so
the run reads it itself, with the group chat its thread is for."""

from __future__ import annotations

from unittest.mock import MagicMock, create_autospec, patch

import pytest

from src.server.contracts.group_chat import ChatFor
from src.server.handlers.chat.request_prep import PriorThread
from src.server.models.chat import ChatRequest
from src.server.services.agent_profiles import TurnBot
from src.server.services.shared_workspaces.turn import TurnIdentity
from src.server.services.turn_runtime import TurnRoute

AGENT_RUN = "src.server.handlers.chat.agent_run"


class _Read(Exception):
    """Ends the run once the bot was read."""


@pytest.mark.asyncio
async def test_a_turn_off_the_web_reads_its_bot_with_the_threads_chat():
    from src.server.database.runs import lifecycle
    from src.server.handlers.chat import agent_run
    from src.server.handlers.chat.agent_run import astream_agent_workflow

    chat = ChatFor("chat-1", outside=False)
    read = create_autospec(TurnBot.read, side_effect=_Read())
    with (
        patch(f"{AGENT_RUN}.runtime"),
        patch(f"{AGENT_RUN}.WorkspaceManager"),
        patch(f"{AGENT_RUN}.ensure_thread", new=create_autospec(agent_run.ensure_thread, return_value=PriorThread(bot_id="b-1", chat=chat))),
        patch(f"{AGENT_RUN}.TurnBot.read", new=read),
        patch(f"{AGENT_RUN}.moving_with_computer", new=create_autospec(agent_run.moving_with_computer, return_value=False)),
        patch(f"{AGENT_RUN}.wait_or_steer", new=create_autospec(agent_run.wait_or_steer, return_value=(True, None))),
        patch(f"{AGENT_RUN}.init_tracking", return_value=(MagicMock(), MagicMock())),
        patch.object(lifecycle, "get_latest_attempt", new=create_autospec(lifecycle.get_latest_attempt, return_value=None)),
    ):
        gen = astream_agent_workflow(
            request=ChatRequest(workspace_id="ws-1", messages=[{"role": "user", "content": "hi"}]),
            thread_id="t-1",
            run_id="r-1",
            user_input="hi",
            user_id="u-1",
            route=TurnRoute("ws-1", "analyst", "u-1"),
            identity=TurnIdentity("u-1", "u-1", "u-1"),
            is_byok=False,
            config=None,
        )
        try:
            async for _ in gen:
                pass
        except Exception:  # noqa: BLE001 - how the run reports it is not this test's
            pass
        finally:
            await gen.aclose()
    read.assert_awaited_once_with("b-1", user_id="u-1", chat=chat)
