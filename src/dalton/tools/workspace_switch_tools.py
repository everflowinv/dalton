"""Workspace switches the Chief of Staff changes for the user once they confirm
on a card: a workspace's auto-filing (``workspaces.config.dalton_auto_ingest``)
and team memory (a workspace's, or Home's in the user's settings).

Team memory writes go through the same handlers the web's switches call, so the
tool keeps their permission checks: ``PUT /dalton/workspaces/{id}/settings``, or
``PUT /dalton/user-settings`` for Home. Auto-filing checks the access the web's
``PUT /workspaces/{id}`` checks, then sets only its own config key in one
statement, so a config write landing meanwhile is kept.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from fastapi import HTTPException
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool
from langgraph.types import Command

from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.confirm_tokens import (
    compute_confirm_token,
    extract_decision_confirm_token,
    verify_confirm_token,
)
from src.dalton.turn_origin import is_user_started_turn
from src.dalton.user_locale import card_locale_code, resolve_user_locale
from langchain_core.tools import InjectedToolCallId
from src.tools.secretary._commands import (
    decline_command,
    error_command,
    hitl_confirm,
    success_command,
)

logger = logging.getLogger(__name__)

WORKSPACE_SETTING_ACTION_TYPE = "dalton_workspace_setting"
WORKSPACE_AUTO_INGEST_TOOL_NAME = "set_workspace_auto_ingest"

WorkspaceSettingAction = Literal["get_settings", "set_auto_ingest", "set_team_memory"]

HOME_AUTO_INGEST_ERROR = "自动入库开关仅适用于具体工作区，请提供目标工作区的 workspace_id。"

#: Capabilities under which workspace auto-filing applies; any one will do.
AUTO_INGEST_CAPABILITIES = (CapabilityId.COMPANY_WIKI, CapabilityId.SALES_NOTES)

_CARD_COPY: dict[str, dict[str, str]] = {
    "zh-CN": {
        "auto_ingest": "自动入库",
        "team_memory": "团队记忆",
        "scope_key": "范围",
        "workspace_fmt": "工作区「{name}」",
        "state_on": "开启",
        "state_off": "关闭",
        "verb_on": "开启",
        "verb_off": "关闭",
        "title_fmt": "修改{setting}开关",
        "summary_fmt": "{verb}{where}的{setting}",
        "desc_fmt": "确认{summary}",
    },
    "en-US": {
        "auto_ingest": "Auto-ingest",
        "team_memory": "Team Memory",
        "scope_key": "Scope",
        "workspace_fmt": 'Workspace "{name}"',
        "state_on": "On",
        "state_off": "Off",
        "verb_on": "Turn on",
        "verb_off": "Turn off",
        "title_fmt": "Update {setting}",
        "summary_fmt": "{verb} {setting} for {where}",
        "desc_fmt": "Confirm: {summary}",
    },
}


def _http_error_text(exc: HTTPException) -> str:
    """The refusal a user can read; a 500's detail stays in the log."""
    if exc.status_code >= 500:
        return "操作工作区设置失败，请稍后再试。"
    detail = exc.detail
    if isinstance(detail, dict):
        return str(detail.get("message") or detail.get("detail") or detail)
    return str(detail)


def _is_home_ref(workspace_id: str | None) -> bool:
    return (workspace_id or "").strip().lower() in ("", "home")


async def _read_auto_ingest(
    user_id: str, workspace_id: str, *, manage: bool = False
) -> tuple[dict[str, Any], bool | None, Any]:
    """The workspace row, its auto-filing flag and the caller's access.

    The flag is None for Home, which has no switch on the web; ``manage`` asks
    for the access the web's ``PUT /workspaces/{id}`` asks for.
    """
    from src.dalton.tools.ingest_tools import AUTO_INGEST_CONFIG_KEY
    from src.server.database.home_workspace import is_reserved_row
    from src.server.database.workspace import get_workspace
    from src.server.services.shared_workspaces.access import workspace_access

    workspace = await get_workspace(workspace_id)
    access = await workspace_access(workspace, user_id, manage=manage)
    if is_reserved_row(workspace) or bool(workspace.get("is_home")):
        return workspace, None, access
    config = workspace.get("config")
    return workspace, isinstance(config, dict) and config.get(AUTO_INGEST_CONFIG_KEY) is True, access


async def _write_auto_ingest(workspace_id: str, enabled: bool, access: Any) -> None:
    """Set or drop only ``config.dalton_auto_ingest`` in one statement."""
    from src.dalton.tools.ingest_tools import AUTO_INGEST_CONFIG_KEY
    from src.server.database.pool import get_db_connection
    from src.server.services.shared_workspaces.feed import publish_workspace_changed

    async with get_db_connection() as conn, conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE workspaces
            SET config = CASE
                    WHEN %(on)s
                    THEN jsonb_set(COALESCE(config, '{}'::jsonb), ARRAY[%(key)s], 'true'::jsonb)
                    ELSE COALESCE(config, '{}'::jsonb) - %(key)s
                END,
                updated_at = NOW()
            WHERE workspace_id = %(id)s AND status <> 'deleted'
            """,
            {"on": enabled, "key": AUTO_INGEST_CONFIG_KEY, "id": workspace_id},
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Workspace not found")
    if access.is_shared:
        await publish_workspace_changed(access.org_id, workspace_id, "updated")


async def _read_team_memory(user_id: str, workspace_id: str | None) -> dict[str, Any]:
    """``{"scope", "enabled", "can_edit"}`` as the settings page reads it; Home is the user's setting."""
    from src.dalton.app.router import (
        get_user_settings_endpoint,
        get_workspace_settings_endpoint,
    )

    if not _is_home_ref(workspace_id):
        row = await get_workspace_settings_endpoint(str(workspace_id), user_id)
        if not row.get("is_home"):
            from src.server.database.workspace import get_workspace

            workspace = await get_workspace(str(workspace_id)) or {}
            return {
                "scope": f"workspace:{workspace_id}",
                "name": workspace.get("name"),
                "enabled": bool(row.get("team_memory_enabled")),
                "can_edit": bool(row.get("can_edit_team_memory")),
            }
    row = await get_user_settings_endpoint(user_id)
    return {
        "scope": "home",
        "enabled": bool(row.get("home_team_memory_enabled")),
        "can_edit": bool(row.get("can_edit")),
    }


async def _write_team_memory(user_id: str, scope: str, enabled: bool) -> None:
    from src.dalton.app.router import (
        UserSettingsUpdateRequest,
        WorkspaceSettingsUpdateRequest,
        update_user_settings_endpoint,
        update_workspace_settings_endpoint,
    )

    if scope == "home":
        await update_user_settings_endpoint(
            UserSettingsUpdateRequest(home_team_memory_enabled=enabled), user_id
        )
    else:
        await update_workspace_settings_endpoint(
            scope.removeprefix("workspace:"),
            WorkspaceSettingsUpdateRequest(team_memory_enabled=enabled),
            user_id,
        )


async def workspaces_pin(
    user_id: str, workspace_id: str | None, pinned: bool, tool_call_id: str
) -> Command:
    """``manage_workspaces`` pin / unpin, through the web's PUT /workspaces/{id}.

    The web offers pinning only on the user's own workspaces, not on an
    organization's shared ones, so those are refused here too.
    """
    from src.server.app.workspaces import update_workspace
    from src.server.database.shared_workspaces import is_holder
    from src.server.database.workspace import get_workspace
    from src.server.models.workspace import WorkspaceUpdate
    from src.server.services.shared_workspaces.access import workspace_access

    if not workspace_id:
        return error_command("workspace_id is required for pin and unpin", tool_call_id)
    try:
        workspace = await get_workspace(workspace_id)
        # A workspace the user can't reach answers as the web does (404) before
        # it is called shared.
        await workspace_access(workspace, user_id)
        if is_holder(workspace.get("user_id")):
            return error_command(
                "Only the user's own workspaces can be pinned (shared workspaces are excluded).",
                tool_call_id,
            )
        updated = await update_workspace(
            workspace_id, WorkspaceUpdate(is_pinned=pinned), user_id
        )
    except HTTPException as exc:
        return error_command(_http_error_text(exc), tool_call_id)
    return success_command(
        {
            "success": True,
            "workspace_id": str(updated.workspace_id),
            "name": updated.name,
            "is_pinned": updated.is_pinned,
        },
        tool_call_id,
    )


async def workspaces_settings(
    user_id: str,
    action: str,
    workspace_id: str | None,
    enabled: bool | None,
    tool_call_id: str,
    config: Mapping[str, Any] | None = None,
) -> Command:
    """``manage_workspaces`` get_settings / set_auto_ingest / set_team_memory handler.

    Checks capabilities and permissions matching the web switches, and pauses
    on a confirmation card (only on user-started turns) before writing
    auto-filing or team memory changes.
    """
    uid = str(user_id or "").strip()
    if not uid:
        return error_command("缺少用户身份。", tool_call_id)
    can_ingest = any(has_capability(cap) for cap in AUTO_INGEST_CAPABILITIES)
    can_memory = has_capability(CapabilityId.CONVERSATION_ARCHIVE)
    ws_id = None if _is_home_ref(workspace_id) else str(workspace_id).strip()

    if action == "get_settings":
        if not can_ingest and not can_memory:
            return error_command("当前部署没有可设置的工作区开关。", tool_call_id)
        payload: dict[str, Any] = {"success": True}
        try:
            if can_ingest and ws_id:
                _, flag, _ = await _read_auto_ingest(uid, ws_id)
                if flag is not None:
                    payload["auto_ingest"] = flag
            if can_memory:
                payload["team_memory"] = await _read_team_memory(uid, ws_id)
        except HTTPException as exc:
            return error_command(_http_error_text(exc), tool_call_id)
        if "auto_ingest" not in payload and "team_memory" not in payload:
            return error_command("自动入库开关按具体工作区设置，请提供目标工作区的 workspace_id 再查看。", tool_call_id)
        return success_command(payload, tool_call_id)

    if action not in ("set_auto_ingest", "set_team_memory"):
        return error_command(
            f"不支持的 action `{action}`，可选 get_settings、set_auto_ingest、set_team_memory。",
            tool_call_id,
        )
    if not is_user_started_turn(config):
        return error_command(
            "这项设置只能在用户本人发起的对话轮次里修改并确认。",
            tool_call_id,
        )
    if not isinstance(enabled, bool):
        return error_command(f"{action} 需要提供 enabled（true 开启，false 关闭）。", tool_call_id)
    if action == "set_auto_ingest" and not can_ingest:
        return error_command("当前部署未开启自动入库。", tool_call_id)
    if action == "set_team_memory" and not can_memory:
        return error_command("当前部署未开启团队记忆。", tool_call_id)
    if action == "set_auto_ingest" and not ws_id:
        return error_command(HOME_AUTO_INGEST_ERROR, tool_call_id)

    access: Any = None
    try:
        if action == "set_auto_ingest":
            workspace, current, access = await _read_auto_ingest(
                uid, ws_id or "", manage=True
            )
            if current is None:
                return error_command(HOME_AUTO_INGEST_ERROR, tool_call_id)
            scope = f"workspace:{ws_id}"
            setting_key = "auto_ingest"
            ws_name = str(workspace.get("name") or ws_id)
        else:
            state = await _read_team_memory(uid, ws_id)
            if not state["can_edit"]:
                return error_command("修改此项团队记忆开关需具备对应权限（工作区由所有者本人修改，Home 由内部成员本人修改）。", tool_call_id)
            current, scope = state["enabled"], state["scope"]
            setting_key = "team_memory"
            ws_name = str(state.get("name") or ws_id)
    except HTTPException as exc:
        return error_command(_http_error_text(exc), tool_call_id)

    if current == enabled:
        return success_command(
            {"success": True, "changed": False, "enabled": enabled, "scope": scope},
            tool_call_id,
        )

    locale = await resolve_user_locale(uid)
    copy = _CARD_COPY[locale]
    setting_label = copy[setting_key]
    where = "Home" if scope == "home" else copy["workspace_fmt"].format(name=ws_name)
    state_text = copy["state_on"] if enabled else copy["state_off"]
    verb = copy["verb_on"] if enabled else copy["verb_off"]
    summary = copy["summary_fmt"].format(verb=verb, where=where, setting=setting_label)
    token = compute_confirm_token(
        action,
        {"user_id": uid, "scope": scope, "enabled": enabled},
        scope_key="action",
        ensure_ascii=True,
    )
    approved, response = hitl_confirm(
        WORKSPACE_SETTING_ACTION_TYPE,
        {
            "name": copy["title_fmt"].format(setting=setting_label),
            "args": {copy["scope_key"]: where, setting_label: state_text},
            "summary": summary,
            "description": copy["desc_fmt"].format(summary=summary),
            "card_locale": card_locale_code(locale),
            "tool_call_id": tool_call_id,
            "confirm_token": token,
        },
    )
    if not approved:
        return decline_command(f"用户取消了{summary}，没有修改。", tool_call_id)
    returned = extract_decision_confirm_token(response)
    if not verify_confirm_token(returned, token):
        return error_command("确认校验未通过，没有修改。如需继续请重新发起。", tool_call_id)

    try:
        if action == "set_auto_ingest":
            await _write_auto_ingest(str(workspace["workspace_id"]), enabled, access)
        else:
            await _write_team_memory(uid, scope, enabled)
    except HTTPException as exc:
        return error_command(_http_error_text(exc), tool_call_id)
    return success_command(
        {"success": True, "changed": True, "enabled": enabled, "scope": scope, "summary": summary},
        tool_call_id,
    )


def build_workspace_auto_ingest_tool() -> BaseTool:
    """Build the analyst tool that toggles auto-ingest for the current workspace."""

    @tool(WORKSPACE_AUTO_INGEST_TOOL_NAME)
    async def set_workspace_auto_ingest(
        enabled: bool,
        *,
        config: RunnableConfig = None,  # type: ignore[assignment]
        tool_call_id: Annotated[str, InjectedToolCallId] = "",
    ) -> Command:
        """开关当前工作区的自动入库，只改当前工作区且用户确认后生效。默认关闭时入库要先预览、再等用户确认。"""
        from src.dalton.tools.knowledge_tools import _extract_run_identity

        user_id, workspace_id, _, _ = _extract_run_identity(config)
        return await workspaces_settings(
            user_id or "",
            "set_auto_ingest",
            workspace_id,
            enabled,
            tool_call_id,
            config=config,
        )

    return set_workspace_auto_ingest


__all__ = [
    "WORKSPACE_AUTO_INGEST_TOOL_NAME",
    "WORKSPACE_SETTING_ACTION_TYPE",
    "build_workspace_auto_ingest_tool",
    "workspaces_pin",
    "workspaces_settings",
]
