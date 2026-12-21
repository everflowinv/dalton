"""Whitelist ownership guards for Dalton MCP gateway tools.

Core-universal module (zero deployment-proprietary or single-vendor identifiers).
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from src.dalton.mcp_gateway.guards import McpToolError
from src.dalton.mcp_gateway.shared import is_valid_uuid
from src.server.contracts.group_chat import is_group_chat
from src.server.database import conversation as conv_db
from src.server.dependencies.principal import Principal
from src.server.models.bot import conversation_bot_id

_INACTIVE_WORKSPACE_STATUSES: frozenset[str] = frozenset({"deleted", "unbound"})


def _is_side_chat(meta: dict[str, Any]) -> bool:
    if bool(meta.get("is_side_chat")):
        return True
    raw_meta = meta.get("metadata")
    if isinstance(raw_meta, dict):
        fork = raw_meta.get("fork")
        if isinstance(fork, dict) and str(fork.get("kind") or "").strip().lower() == "side_chat":
            return True
    return False


async def require_own_thread(principal: Principal, thread_id: str) -> dict[str, Any]:
    """Allow only the caller's own active-workspace direct conversation thread.

    Rejects foreign threads, colleague/shared-workspace threads, deleted or
    unbound workspaces, group chats, bot conversations, and side chats with a
    uniform ``not_found`` error so existence is never leaked.
    """
    tid_raw = str(thread_id or "").strip()
    if not is_valid_uuid(tid_raw):
        raise McpToolError("not_found", "任务不存在或无权访问。")

    tid = str(UUID(tid_raw))
    meta = await conv_db.get_thread_auth_meta(tid)
    if not isinstance(meta, dict):
        raise McpToolError("not_found", "任务不存在或无权访问。")

    uid = principal.user_id
    workspace_id = str(meta.get("workspace_id") or "").strip()
    workspace_status = str(meta.get("workspace_status") or "").strip().lower()
    if (
        not uid
        or str(meta.get("user_id") or "") != uid
        or str(meta.get("workspace_owner_id") or "") != uid
        or not workspace_id
        or workspace_status in _INACTIVE_WORKSPACE_STATUSES
        or is_group_chat(meta)
        or conversation_bot_id(meta) is not None
        or _is_side_chat(meta)
    ):
        raise McpToolError("not_found", "任务不存在或无权访问。")

    return meta


__all__ = ["require_own_thread"]
