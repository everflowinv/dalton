"""Dalton ``list_message_targets`` tool wrapping upstream ``message_targets.listing()``.

Dalton images do not ship the ``la`` CLI, so the agent keeps a direct
``list_message_targets`` tool whose body delegates to upstream's target listing
service after enforcing the same shared-workspace refusal as ``send_message``.
"""

from __future__ import annotations

import functools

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
    from src.dalton.thread_handles import message_targets_ref
    from src.server.services.message_targets import Asker, listing
    from src.tools.messaging.tools import _SHARED_REFUSAL, _in_shared_workspace, _turn

    turn = _turn(config)
    if not turn["user_id"]:
        return "This turn has no user attached, so there is no one to message."
    if await _in_shared_workspace(turn):
        return _SHARED_REFUSAL
    text = await listing(
        Asker(
            user_id=turn["user_id"],
            thread_id=turn["thread_id"],
            run_id=turn["run_id"],
            platform=turn["turn_platform"],
        )
    )
    return message_targets_ref(text)


def build_list_message_targets_tool() -> BaseTool:
    """Build the ``list_message_targets`` tool for a messaging-enabled turn."""
    return StructuredTool.from_function(
        coroutine=list_message_targets,
        name="list_message_targets",
        description=LIST_MESSAGE_TARGETS_DESCRIPTION,
    )


def _list_message_agents_description(page: int, page_max: int) -> str:
    return (
        "List the user's other conversations and bots that message_agent can reach. "
        "The first page opens with the user's bots by @handle, then conversations "
        "by recency (starting with conversations this thread started and the one "
        "that started it). Pass a returned @handle or conversation handle as "
        "message_agent's target.\n\n"
        "Args:\n"
        "    workspace_id: Optional workspace id to list only one workspace's bots and conversations.\n"
        f"    limit: Maximum conversations to return (default {page}, max {page_max}).\n"
        "    offset: Number of conversations to skip for pagination (default 0).\n\n"
        "Returns:\n"
        "    Formatted listing of reachable bots and conversations."
    )


async def list_message_agents(
    config: RunnableConfig,
    workspace_id: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> str:
    """List every conversation and bot ``message_agent`` can reach for this turn."""
    from src.dalton.thread_handles import message_targets_ref
    from src.server.database.home_workspace import get_home_workspace_id
    from src.server.services import agent_targets
    from src.server.utils.pg_sanitize import normalize_uuid

    configurable = (config or {}).get("configurable") or {}
    user_id = configurable.get("user_id")
    thread_id = configurable.get("thread_id")
    if not user_id or not thread_id:
        return message_targets_ref(agent_targets.NO_TURN)
    resolved_workspace: str | None = None
    if workspace_id is not None and (cleaned := workspace_id.strip()):
        if cleaned.lower() == "home":
            resolved_workspace = get_home_workspace_id(str(user_id))
        else:
            resolved_workspace = normalize_uuid(cleaned)
            if resolved_workspace is None:
                return "workspace_id is not a workspace id"
    effective_limit = agent_targets.PAGE if limit is None else int(limit)
    text = await agent_targets.listing(
        str(user_id),
        str(thread_id),
        workspace_id=resolved_workspace,
        limit=max(1, min(effective_limit, agent_targets.PAGE_MAX)),
        offset=max(0, int(offset)),
    )
    return message_targets_ref(text)


def build_list_message_agents_tool() -> BaseTool:
    """Build the ``list_message_agents`` tool for a turn with ``message_agent``."""
    from src.server.services import agent_targets

    page = agent_targets.PAGE
    page_max = agent_targets.PAGE_MAX

    async def _run(
        config: RunnableConfig,
        workspace_id: str | None = None,
        limit: int = page,
        offset: int = 0,
    ) -> str:
        return await list_message_agents(
            config,
            workspace_id=workspace_id,
            limit=limit,
            offset=offset,
        )

    return StructuredTool.from_function(
        coroutine=_run,
        name="list_message_agents",
        description=_list_message_agents_description(page, page_max),
    )


def _wrap_message_agent_result(tool: BaseTool) -> BaseTool:
    """Rewrite CLI-only refs in ``message_agent`` return text when la CLI is off."""
    from src.dalton.settings import is_computer_cli_tokens_enabled
    from src.dalton.thread_handles import message_targets_ref

    orig = getattr(tool, "coroutine", None)
    if orig is None or is_computer_cli_tokens_enabled():
        return tool

    @functools.wraps(orig)
    async def _wrapped(*args, **kwargs):
        res = await orig(*args, **kwargs)
        if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], str):
            return message_targets_ref(res[0]), res[1]
        return res

    return tool.model_copy(update={"coroutine": _wrapped})


def agent_message_tools(message: BaseTool) -> tuple[BaseTool, ...]:
    """Return ``message_agent`` (CLI-off wording rewritten) with ``list_message_agents``."""
    from src.dalton.thread_handles import message_targets_tool_copy

    return (
        _wrap_message_agent_result(message_targets_tool_copy(message)),
        build_list_message_agents_tool(),
    )
