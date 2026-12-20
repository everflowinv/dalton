"""Dalton ``list_message_targets`` tool wrapping upstream ``message_targets.listing()``.

Dalton images do not ship the ``la`` CLI, so the agent keeps a direct
``list_message_targets`` tool whose body delegates to upstream's target listing
service after enforcing the same shared-workspace refusal as ``send_message``.
"""

from __future__ import annotations

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool

LIST_MESSAGE_TARGETS_DESCRIPTION = (
    "List where send_message can deliver for this user: the conversation this turn "
    "is in, if any, the group chats a bot's seats cover, and the user's direct "
    "messages and allowed shared chats on each connected messaging app (Feishu, "
    "Discord, and personal WeChat) with each app's preferred chat marked, plus any "
    "unavailable apps with the reason. A direct message is listed as `<app>:@me` "
    "(personal WeChat supports `weixin:@me` only); use returned addresses for group "
    "chats.\n\n"
    "Returns:\n"
    "    Addresses to pass as send_message's target, and a link to the settings "
    "where the user allows more."
)


async def list_message_targets(config: RunnableConfig) -> str:
    """List every place ``send_message`` can reach for the current turn."""
    from src.server.services.message_targets import Asker, listing
    from src.tools.messaging.tools import _SHARED_REFUSAL, _in_shared_workspace, _turn

    turn = _turn(config)
    if not turn["user_id"]:
        return "This turn has no user attached, so there is no one to message."
    if await _in_shared_workspace(turn):
        return _SHARED_REFUSAL
    return await listing(
        Asker(
            user_id=turn["user_id"],
            thread_id=turn["thread_id"],
            run_id=turn["run_id"],
            platform=turn["turn_platform"],
        )
    )


def build_list_message_targets_tool() -> BaseTool:
    """Build the ``list_message_targets`` tool for a messaging-enabled turn."""
    return StructuredTool.from_function(
        coroutine=list_message_targets,
        name="list_message_targets",
        description=LIST_MESSAGE_TARGETS_DESCRIPTION,
    )
