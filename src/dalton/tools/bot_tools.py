"""Chief of Staff ``manage_threads(action="create_bot")`` handler.

Validates custom or plugin-preset bot creation inputs, enforces user-started
own-space turn boundaries, pauses on a ``dalton_create_bot`` confirmation card
with a frozen ``confirm_token``, re-verifies feature enablement and ownership
after approval, and delegates creation solely to
``src.server.services.bots.service.create_bot``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from fastapi import HTTPException
from langgraph.types import Command
from pydantic import ValidationError

from harness.agent.wire import rejection_feedback
from src.dalton.confirm_tokens import (
    compute_confirm_token,
    extract_decision_confirm_token,
    verify_confirm_token,
)
from src.dalton.plugin_loader import load_declared_bot_presets
from src.dalton.thread_handles import attach_handle
from src.dalton.turn_origin import is_user_started_turn
from src.dalton.user_locale import default_user_locale
from src.server.database import bots as bots_db
from src.server.database.conversation.threads_read import get_thread_auth_meta
from src.server.database.user import get_user
from src.server.database.workspace import get_workspace
from src.server.models.bot import BotCreateIn, BotSettings
from src.server.services.bots import service as bots_service
from src.tools.secretary._commands import (
    decline_command,
    error_command,
    hitl_confirm,
    success_command,
)
from src.tools.secretary.tools import _http_error_message

logger = logging.getLogger(__name__)

CREATE_BOT_ACTION_TYPE = "dalton_create_bot"

_ALLOWED_BOT_KEYS: frozenset[str] = frozenset(
    {
        "preset",
        "name",
        "handle",
        "description",
        "reach",
        "workspace_id",
        "reply_style",
        "work_style",
    }
)

_WORK_STYLE_LABELS: dict[str, str] = {
    "hand_off": "深入的工作另开对话（hand_off）",
    "in_chat": "在聊天里完成（in_chat）",
    "auto": "由它自行决定（auto）",
}

_REPLY_STYLE_LABELS: dict[str, str] = {
    "messages": "边做边发消息（messages）",
    "one_answer": "一次回复（one_answer）",
}


def _http_error_code(exc: HTTPException) -> str | None:
    detail = exc.detail
    if isinstance(detail, Mapping):
        raw = detail.get("type") or detail.get("code")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


async def _pick_preset_locale(user_id: str) -> str:
    """Resolve preset language from the user's saved account locale (never request locale)."""
    user = await get_user(user_id)
    saved = str(user.get("locale") or "").strip() if isinstance(user, Mapping) else ""
    chosen = saved or default_user_locale() or "en-US"
    return "zh-CN" if chosen.lower().startswith("zh") else "en-US"


def _find_preset(raw_preset: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    needle = raw_preset.strip().lstrip("@").lower()
    presets = load_declared_bot_presets()
    for preset in presets:
        pid = str(preset.get("id") or "").strip().lower()
        phandle = str(preset.get("handle") or "").strip().lower()
        if needle and needle in (pid, phandle):
            return preset, presets
    return None, presets


async def _verify_own_thread(
    user_id: str,
    current_thread_id: str,
    tool_call_id: str,
) -> Command | None:
    """Ensure the current thread and its workspace both belong to ``user_id``."""
    if not current_thread_id:
        return error_command("无法确认当前对话归属，不能创建 Bot。", tool_call_id)
    meta = await get_thread_auth_meta(current_thread_id)
    if not isinstance(meta, Mapping):
        return error_command("无法确认当前对话归属，不能创建 Bot。", tool_call_id)
    thread_owner = str(meta.get("user_id") or "").strip()
    workspace_owner = str(meta.get("workspace_owner_id") or "").strip()
    if thread_owner != user_id or workspace_owner != user_id:
        return error_command(
            "新建 Bot 只能在本人发起且位于本人空间的对话中进行，不能在同事共享空间或他人对话中创建。",
            tool_call_id,
        )
    return None


def _format_card_args(
    body: BotCreateIn,
    *,
    workspace_name: str | None,
) -> dict[str, str]:
    settings = body.settings or BotSettings()
    if body.reach == "workspace":
        scope_text = f"仅工作区「{workspace_name or '指定工作区'}」"
    elif body.workspace_id is not None:
        scope_text = f"全部工作区（默认派活到「{workspace_name or '指定工作区'}」）"
    else:
        scope_text = "全部工作区（主对话位于 Home）"

    args: dict[str, str] = {
        "名称": body.name,
        "短名": f"@{body.handle}",
        "工作范围": scope_text,
    }
    if body.reach == "all":
        args["分工方式"] = _WORK_STYLE_LABELS.get(settings.work_style, settings.work_style)
    args["回复方式"] = _REPLY_STYLE_LABELS.get(settings.reply_style, settings.reply_style)
    args["职责说明"] = (
        body.description if body.description else "在对话中自动整理并维护说明"
    )
    return args


def _format_card_description(summary: str, card_args: Mapping[str, str]) -> str:
    """Render all submitted fields line-by-line so channel cards (which only display
    ``description``) show the same details as the web ``args`` table."""
    lines = [f"请核对下方 Bot 配置，确认{summary}："]
    lines.extend(f"- {label}：{value}" for label, value in card_args.items())
    return "\n".join(lines)


async def _build_create_body(
    user_id: str,
    bot: Any,
    outer_workspace_id: str | None,
    tool_call_id: str,
) -> BotCreateIn | Command:
    if not isinstance(bot, Mapping) or not bot:
        return error_command(
            "create_bot 需要传入 bot 参数字典（可传 preset，或 name 与 handle 等字段）。",
            tool_call_id,
        )
    unknown = sorted(k for k in bot.keys() if k not in _ALLOWED_BOT_KEYS)
    if unknown:
        return error_command(
            f"bot 包含不支持的字段：{', '.join(str(k) for k in unknown)}。",
            tool_call_id,
        )

    merged: dict[str, Any] = {}
    if "preset" in bot and bot["preset"] is not None:
        raw_preset = bot["preset"]
        if not isinstance(raw_preset, str) or not raw_preset.strip():
            return error_command("bot.preset 必须是非空字符串（预设 id 或短名）。", tool_call_id)
        matched, all_presets = _find_preset(raw_preset)
        if matched is None:
            if all_presets:
                available = ", ".join(
                    f"{p['id']} (@{p['handle']})" for p in all_presets
                )
                return error_command(
                    f"未找到 Bot 预设「{raw_preset.strip()}」。当前可用预设：{available}。",
                    tool_call_id,
                )
            return error_command(
                f"当前部署没有可用的 Bot 预设「{raw_preset.strip()}」，请直接提供 name 与 handle 创建自定义 Bot。",
                tool_call_id,
            )
        locale = await _pick_preset_locale(user_id)
        name_map = matched.get("name") if isinstance(matched.get("name"), Mapping) else {}
        desc_map = (
            matched.get("description")
            if isinstance(matched.get("description"), Mapping)
            else {}
        )
        merged["name"] = name_map.get(locale) or name_map.get("en-US") or ""
        merged["handle"] = matched.get("handle") or ""
        merged["description"] = desc_map.get(locale) or desc_map.get("en-US") or ""
        if matched.get("work_style") is not None:
            merged["work_style"] = matched["work_style"]
        if matched.get("reply_style") is not None:
            merged["reply_style"] = matched["reply_style"]

    for key in ("name", "handle", "description", "reach", "reply_style", "work_style"):
        if key in bot and bot[key] is not None:
            merged[key] = bot[key]

    if "name" not in merged or "handle" not in merged:
        return error_command(
            "未传入 preset 时，bot.name 和 bot.handle 为必填项。",
            tool_call_id,
        )

    for str_key in ("name", "handle", "description", "reach", "reply_style", "work_style"):
        if str_key in merged and not isinstance(merged[str_key], str):
            return error_command(f"bot.{str_key} 必须是字符串。", tool_call_id)

    raw_ws = (
        bot["workspace_id"]
        if "workspace_id" in bot and bot["workspace_id"] is not None
        else outer_workspace_id
    )
    if raw_ws is not None and not isinstance(raw_ws, str):
        return error_command("workspace_id 必须是字符串。", tool_call_id)
    ws_id_arg = raw_ws.strip() or None if isinstance(raw_ws, str) else None

    desc_str = merged.get("description", "").strip()
    keeps_description = not bool(desc_str)

    settings_data: dict[str, Any] = {}
    if "reply_style" in merged:
        settings_data["reply_style"] = merged["reply_style"]
    if merged.get("reach") == "workspace":
        if "work_style" in bot and bot["work_style"] is not None:
            try:
                BotSettings.model_validate({"work_style": bot["work_style"]})
            except ValidationError as exc:
                return error_command(exc.errors()[0].get("msg") or str(exc), tool_call_id)
    elif "work_style" in merged:
        settings_data["work_style"] = merged["work_style"]
    if keeps_description:
        settings_data["keeps_description"] = True

    create_kwargs: dict[str, Any] = {
        "name": merged["name"],
        "handle": merged["handle"],
        "description": desc_str,
        "workspace_id": ws_id_arg,
    }
    if "reach" in merged:
        create_kwargs["reach"] = merged["reach"]

    try:
        if settings_data:
            create_kwargs["settings"] = BotSettings.model_validate(settings_data)
        body = BotCreateIn.model_validate(create_kwargs)
    except ValidationError as exc:
        return error_command(exc.errors()[0].get("msg") or str(exc), tool_call_id)

    if body.reach == "workspace" and body.workspace_id is None:
        return error_command("reach 为 workspace 时必须提供 workspace_id。", tool_call_id)
    return body


async def threads_create_bot(
    user_id: str,
    bot: Any,
    workspace_id: str | None,
    tool_call_id: str,
    *,
    config: Mapping[str, Any] | None = None,
) -> Command:
    """Create a bot via ``manage_threads(action="create_bot")`` after confirmation."""
    uid = str(user_id or "").strip()
    if not uid:
        return error_command("user_id not found in config", tool_call_id)

    if not is_user_started_turn(config):
        return error_command(
            "新建 Bot 只能在用户本人发起的对话轮次里操作并确认"
            "（自动任务、定时唤醒、任务汇报、派发、子智能体和令牌发起的轮次除外）。",
            tool_call_id,
        )

    cfg = config.get("configurable") if isinstance(config, Mapping) else None
    current_thread_id = str((cfg or {}).get("thread_id") or "").strip()
    if err := await _verify_own_thread(uid, current_thread_id, tool_call_id):
        return err

    if not await bots_service.enabled(uid):
        return error_command("当前账号未开启 Bot 功能。", tool_call_id)

    built = await _build_create_body(uid, bot, workspace_id, tool_call_id)
    if isinstance(built, Command):
        return built
    body = built

    workspace_name: str | None = None
    if body.workspace_id is not None:
        try:
            resolved_ws_id = await bots_service.own_workspace_id(uid, body.workspace_id)
        except HTTPException as exc:
            code = _http_error_code(exc)
            return error_command(
                _http_error_message(exc),
                tool_call_id,
                **({"code": code} if code else {}),
            )
        ws_row = await get_workspace(resolved_ws_id)
        workspace_name = str((ws_row or {}).get("name") or "").strip() or "指定工作区"
        body = body.model_copy(update={"workspace_id": resolved_ws_id})

    existing_handles = await bots_db.list_handles(uid)
    if body.handle.lower() in existing_handles:
        return error_command(
            f"短名 @{body.handle} 已被你现有的 Bot 占用，请换一个短名。",
            tool_call_id,
            code="handle_taken",
            handle=body.handle,
        )

    settings = body.settings or BotSettings()
    token = compute_confirm_token(
        CREATE_BOT_ACTION_TYPE,
        {
            "user_id": uid,
            "thread_id": current_thread_id,
            "tool_call_id": tool_call_id,
            "name": body.name,
            "handle": body.handle,
            "description": body.description,
            "reach": body.reach,
            "workspace_id": body.workspace_id,
            "work_style": settings.work_style if body.reach == "all" else None,
            "reply_style": settings.reply_style,
            "keeps_description": settings.keeps_description,
        },
        scope_key="action",
        ensure_ascii=True,
    )
    summary = f"新建 Bot「{body.name}」（@{body.handle}）"
    card_args = _format_card_args(body, workspace_name=workspace_name)
    approved, response = hitl_confirm(
        CREATE_BOT_ACTION_TYPE,
        {
            "name": "新建 Bot",
            "args": card_args,
            "summary": summary,
            "description": _format_card_description(summary, card_args),
            "tool_call_id": tool_call_id,
            "confirm_token": token,
        },
    )

    if not approved and not response.get("scope_changed"):
        decisions = response.get("decisions") or []
        raw_msg = (
            decisions[0].get("message")
            if decisions and isinstance(decisions[0], Mapping)
            else None
        )
        feedback = rejection_feedback(raw_msg)
        if feedback:
            return decline_command(f"未创建。用户附言：{feedback}", tool_call_id)
        return decline_command("未创建", tool_call_id)

    returned = extract_decision_confirm_token(response)
    if response.get("scope_changed") or not verify_confirm_token(returned, token):
        return error_command(
            "确认校验未通过，未创建。如需继续请重新发起。",
            tool_call_id,
            code="scope_changed",
            message_status="error",
        )

    # Re-verify feature enablement and ownership after resume before creating.
    if not await bots_service.enabled(uid):
        return error_command("当前账号未开启 Bot 功能，未创建。", tool_call_id)
    if err := await _verify_own_thread(uid, current_thread_id, tool_call_id):
        return err
    if body.workspace_id is not None:
        try:
            await bots_service.own_workspace_id(uid, body.workspace_id)
        except HTTPException as exc:
            code = _http_error_code(exc)
            return error_command(
                _http_error_message(exc),
                tool_call_id,
                **({"code": code} if code else {}),
            )

    try:
        row = await bots_service.create_bot(uid, body)
    except HTTPException as exc:
        code = _http_error_code(exc)
        return error_command(
            _http_error_message(exc),
            tool_call_id,
            **({"code": code} if code else {}),
        )
    except Exception as exc:
        logger.error(
            "threads_create_bot_failed user_id=%s handle=%s exc_type=%s",
            uid,
            body.handle,
            type(exc).__name__,
        )
        return error_command("创建 Bot 失败，请稍后再试。", tool_call_id)

    conversation = (
        row.get("conversation")
        if isinstance(row.get("conversation"), Mapping)
        else {}
    )
    bot_thread_id = str(
        row.get("thread_id") or conversation.get("conversation_thread_id") or ""
    ).strip()
    thread_workspace_id = (
        str(conversation.get("workspace_id") or row.get("thread_workspace_id") or "").strip()
        or None
    )
    thread_handle = str(conversation.get("handle") or "").strip() or None
    thread_ref = thread_handle or bot_thread_id
    chat_path = f"/chat/t/{thread_ref}" if thread_ref else ""

    conv_info: dict[str, Any] = {
        "thread_id": bot_thread_id,
        "workspace_id": thread_workspace_id,
    }
    attach_handle(conv_info, thread_handle)

    result: dict[str, Any] = {
        "success": True,
        "bot_id": str(row["bot_id"]),
        "name": str(row.get("name") or body.name),
        "handle": str(row.get("handle") or body.handle),
        "reach": str(row.get("reach") or body.reach),
        "workspace_id": row.get("workspace_id"),
        "thread_id": bot_thread_id,
        "thread_workspace_id": thread_workspace_id,
        "chat_path": chat_path,
        "conversation": conv_info,
    }
    if thread_handle:
        result["thread_handle"] = thread_handle
    return success_command(result, tool_call_id)


__all__ = [
    "CREATE_BOT_ACTION_TYPE",
    "threads_create_bot",
]
