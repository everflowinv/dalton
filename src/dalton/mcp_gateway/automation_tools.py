"""Personal automation write tools for the Dalton MCP gateway.

Registers three tools requiring ``automation:write``:
- ``create_automation``
- ``pause_automation``
- ``resume_automation``

Calls backend service functions directly (wrapped in ``automation_history_context``),
restricts mutations strictly to ``scope == "personal"`` rows owned by the caller,
and requires caller-owned workspaces (colleague-shared writable workspaces are refused
with ``not_found``). Frequency (at most hourly) and per-user personal task count (50)
are enforced at ``create_automation`` entry.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import quote
from uuid import UUID

from croniter import croniter
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import ValidationError

from src.dalton.autonomy.sector import resolve_user_timezone_name
from src.dalton.database.company_automations import list_automations_for_scope_db
from src.dalton.mcp_gateway.guards import (
    McpToolError,
    hash_text_for_audit,
    run_tool,
)
from src.dalton.mcp_gateway.oauth import get_mcp_public_base_url
from src.dalton.mcp_gateway.server import current_mcp_principal
from src.dalton.services.company_automations import automation_history_context
from src.dalton.services.report_delivery import build_missing_report_profile_warning
from src.dalton.settings import get_dalton_public_app_url
from src.server.database import automation as auto_db
from src.server.database import workspace as ws_db
from src.server.database.home_workspace import (
    get_home_workspace_id,
    is_home_id,
    is_home_stand_in_id,
)
from src.server.models.automation import (
    AutomationCreate,
    _ScheduleFields,
    region_zone,
    zone_or_none,
)
from src.server.services.automations import lifecycle as automation_lifecycle

logger = logging.getLogger(__name__)

MAX_PERSONAL_AUTOMATIONS_PER_USER: int = 50
MIN_AUTOMATION_INTERVAL_SECONDS: int = 3600
_CRON_INTERVAL_SAMPLE_PAIRS: int = 48
_MAX_NAME_CHARS: int = 255

_READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


def _public_base_url() -> str:
    base = get_mcp_public_base_url()
    if base:
        return base.rstrip("/")
    return get_dalton_public_app_url().strip().rstrip("/")


def _automation_url(automation_id: str) -> str:
    base = _public_base_url()
    path = f"/automations/{quote(str(automation_id), safe='')}"
    return f"{base}{path}" if base else path


def _iso(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    return str(val)


def _parse_uuid_or_none(value: str | None) -> str | None:
    cleaned = str(value or "").strip()
    if not cleaned:
        return None
    try:
        return str(UUID(cleaned))
    except ValueError:
        return None


def _not_found_automation() -> McpToolError:
    return McpToolError(
        "not_found",
        "定时任务不存在或无权访问。",
        retryable=False,
    )


def _not_found_workspace() -> McpToolError:
    return McpToolError(
        "not_found",
        "工作区不存在或无权访问。",
        retryable=False,
    )


def _validate_five_field_cron_and_interval(raw_cron: str | None) -> str:
    """Validate a 5-field cron expression using backend rules and enforce >= 1h interval."""
    cleaned = str(raw_cron or "").strip()
    if not cleaned:
        raise McpToolError(
            "invalid_argument",
            "请提供五字段 cron_expression（分 时 日 月 周），例如 '0 9 * * 1-5'。",
            retryable=False,
        )
    if len(cleaned.split()) != 5:
        raise McpToolError(
            "invalid_argument",
            "cron_expression 必须是五字段表达式（分 时 日 月 周），不支持秒字段或 @ 简写。",
            retryable=False,
        )
    try:
        _ScheduleFields._cron_parses(cleaned)
    except ValueError as exc:
        raise McpToolError(
            "invalid_argument",
            f"cron_expression 无效：{exc}",
            retryable=False,
        ) from None

    base_utc = datetime.now(timezone.utc)
    it = croniter(cleaned, base_utc)
    prev = it.get_next(datetime)
    for _ in range(_CRON_INTERVAL_SAMPLE_PAIRS):
        nxt = it.get_next(datetime)
        if (nxt - prev).total_seconds() < MIN_AUTOMATION_INTERVAL_SECONDS:
            raise McpToolError(
                "invalid_argument",
                "定时任务频率上限为每小时一次（相邻两次触发间隔至少 60 分钟）。",
                retryable=False,
            )
        prev = nxt
    return cleaned


async def _resolve_timezone(user_id: str, raw_timezone: str | None) -> str:
    """Use caller timezone if provided; otherwise user profile timezone, then deployment timezone."""
    cleaned = str(raw_timezone or "").strip()
    if not cleaned:
        tz_name, _source = await resolve_user_timezone_name(user_id)
        return tz_name
    try:
        region_zone(cleaned)
    except ValueError as exc:
        raise McpToolError(
            "invalid_argument",
            f"timezone 无效：{exc}",
            retryable=False,
        ) from None
    if zone_or_none(cleaned) is None:
        raise McpToolError(
            "invalid_argument",
            f"未知的 IANA 时区：{cleaned}",
            retryable=False,
        )
    return cleaned


async def _resolve_owned_workspace_id(user_id: str, raw_workspace_id: str | None) -> str:
    """Require a workspace owned by ``user_id`` (defaults to Home; rejects colleague-shared workspaces)."""
    cleaned = str(raw_workspace_id or "").strip()
    if not cleaned:
        return get_home_workspace_id(user_id)

    ws_id = _parse_uuid_or_none(cleaned)
    if ws_id is None or is_home_stand_in_id(user_id, ws_id):
        raise _not_found_workspace()

    if is_home_id(user_id, ws_id):
        return get_home_workspace_id(user_id)

    ws_row = await ws_db.get_workspace(ws_id)
    if not ws_row or str(ws_row.get("user_id") or "") != user_id:
        raise _not_found_workspace()
    return ws_id


async def _get_owned_personal_automation(user_id: str, raw_automation_id: str | None) -> str:
    """Verify ``automation_id`` exists, belongs to ``user_id``, and has ``scope == 'personal'``."""
    cleaned = str(raw_automation_id or "").strip()
    if not cleaned or cleaned.startswith("data:"):
        raise _not_found_automation()
    aid = _parse_uuid_or_none(cleaned)
    if aid is None:
        raise _not_found_automation()

    row = await auto_db.get_automation(aid, user_id)
    if not row:
        raise _not_found_automation()
    row_user = str(row.get("user_id") or "")
    row_scope = str(row.get("scope") or "").strip().lower()
    if row_user != user_id or row_scope != "personal":
        raise _not_found_automation()
    return aid


def _format_automation_result(
    row: dict[str, Any],
    *,
    report_delivery_warning: str | None = None,
) -> dict[str, Any]:
    aid = str(row.get("automation_id") or "")
    payload: dict[str, Any] = {
        "automation_id": aid,
        "name": str(row.get("name") or ""),
        "status": str(row.get("status") or ""),
        "cron_expression": row.get("cron_expression"),
        "timezone": row.get("timezone"),
        "workspace_id": str(row["workspace_id"]) if row.get("workspace_id") is not None else None,
        "next_run_at": _iso(row.get("next_run_at")),
        "dalton_url": _automation_url(aid),
    }
    if report_delivery_warning:
        payload["report_delivery_warning"] = report_delivery_warning
    return payload


def register_automation_tools(server: MCPServer) -> None:
    """Register ``create_automation``, ``pause_automation``, and ``resume_automation`` on ``server``."""

    @server.tool(
        name="create_automation",
        description=(
            "创建当前用户本人的个人定时任务（按计划自动运行，运行按调度器现有规则计费与限额，不计入 MCP 每日提交额度）。"
            "参数：name（任务名称，1–255 字符）、instruction（执行指令）、cron_expression（五字段 cron，最高每小时一次，如 '0 9 * * 1-5'）、"
            "timezone（可选 IANA 时区，默认本人时区，为空用部署时区）、workspace_id（可选，默认本人 Home 工作区，须为本人拥有）。"
            "返回：automation_id、name、status、cron_expression、timezone、workspace_id、next_run_at、dalton_url，"
            "以及report_delivery_warning（若有）。"
            "限制：本人个人定时任务上限 50 个（超出返回 limit_reached）。"
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def create_automation(
        name: str,
        instruction: str,
        cron_expression: str,
        timezone: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        clean_name = str(name or "").strip()
        raw_instruction = str(instruction or "")
        clean_instruction = raw_instruction.strip()
        raw_cron = str(cron_expression or "").strip()
        raw_tz = str(timezone or "").strip() or None
        raw_ws = str(workspace_id or "").strip() or None

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            uid = principal.user_id

            if not clean_name or len(clean_name) > _MAX_NAME_CHARS:
                raise McpToolError(
                    "invalid_argument",
                    f"name 长度须为 1–{_MAX_NAME_CHARS} 个字符。",
                    retryable=False,
                )
            if not clean_instruction:
                raise McpToolError(
                    "invalid_argument",
                    "instruction 不能为空。",
                    retryable=False,
                )

            valid_cron = _validate_five_field_cron_and_interval(raw_cron)
            resolved_tz = await _resolve_timezone(uid, raw_tz)
            target_ws_id = await _resolve_owned_workspace_id(uid, raw_ws)

            _rows, total = await list_automations_for_scope_db(
                scope="personal",
                caller_user_id=uid,
                limit=1,
                offset=0,
                include_deleted=False,
            )
            if total >= MAX_PERSONAL_AUTOMATIONS_PER_USER:
                raise McpToolError(
                    "limit_reached",
                    f"个人定时任务数量已达上限（最多 {MAX_PERSONAL_AUTOMATIONS_PER_USER} 个），请先删除不再使用的任务后再创建。",
                    retryable=False,
                )

            try:
                create_data = AutomationCreate(
                    name=clean_name,
                    trigger_type="cron",
                    instruction=clean_instruction,
                    cron_expression=valid_cron,
                    timezone=resolved_tz,
                    workspace_id=UUID(target_ws_id),
                )
            except ValidationError as exc:
                raise McpToolError(
                    "invalid_argument",
                    f"参数校验失败：{exc.errors(include_url=False, include_context=False, include_input=False)}",
                    retryable=False,
                ) from None

            try:
                with automation_history_context(actor_user_id=uid, action="create"):
                    created = await automation_lifecycle.create_automation(
                        user_id=uid,
                        data=create_data,
                    )
            except automation_lifecycle.TargetRefused as exc:
                if exc.field == "workspace_id":
                    raise _not_found_workspace() from None
                raise McpToolError(
                    "invalid_argument",
                    str(exc),
                    retryable=False,
                ) from None
            except (automation_lifecycle.AutomationRefusal, automation_lifecycle.DeliveryRefused, ValueError) as exc:
                raise McpToolError(
                    "invalid_argument",
                    str(exc),
                    retryable=False,
                ) from None

            warning = created.get("report_delivery_warning")
            if not warning:
                warning = build_missing_report_profile_warning(
                    created.get("instruction") or clean_instruction,
                    created.get("metadata"),
                )
            return _format_automation_result(
                created,
                report_delivery_warning=str(warning) if warning else None,
            )

        # Audit records only length + SHA-256 digest of instruction, never plaintext.
        return await run_tool(
            "create_automation",
            scope="automation:write",
            kind="read",
            args_summary={
                "name": clean_name[:80],
                "cron_expression": raw_cron,
                "timezone": raw_tz,
                "workspace_id": raw_ws,
                "instruction_summary": hash_text_for_audit(raw_instruction),
            },
            fn=_impl,
        )

    @server.tool(
        name="pause_automation",
        description=(
            "暂停当前用户本人的一条个人定时任务（仅支持 scope=personal 且属于本人的任务；公司任务、他人任务或不存在统一返回 not_found）。"
            "参数：automation_id（来自 list_automations 或 create_automation）。"
            "返回：automation_id、name、status、cron_expression、timezone、workspace_id、next_run_at、dalton_url。"
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def pause_automation(automation_id: str) -> dict[str, Any]:
        raw_aid = str(automation_id or "").strip()

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            uid = principal.user_id

            aid = await _get_owned_personal_automation(uid, raw_aid)
            try:
                with automation_history_context(actor_user_id=uid, action="pause"):
                    updated = await automation_lifecycle.pause_automation(aid, uid)
            except automation_lifecycle.TargetRefused:
                raise _not_found_automation() from None
            if not updated:
                raise _not_found_automation()
            return _format_automation_result(updated)

        return await run_tool(
            "pause_automation",
            scope="automation:write",
            kind="read",
            args_summary={"automation_id": raw_aid},
            fn=_impl,
        )

    @server.tool(
        name="resume_automation",
        description=(
            "恢复当前用户本人的一条已暂停或已停用的个人定时任务（重新计算下次触发时间并重置连续失败计数；"
            "仅支持 scope=personal 且属于本人的任务；公司任务、他人任务或不存在统一返回 not_found）。"
            "参数：automation_id（来自 list_automations 或 create_automation）。"
            "返回：automation_id、name、status、cron_expression、timezone、workspace_id、next_run_at、dalton_url。"
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def resume_automation(automation_id: str) -> dict[str, Any]:
        raw_aid = str(automation_id or "").strip()

        async def _impl() -> dict[str, Any]:
            principal = current_mcp_principal()
            assert principal is not None
            uid = principal.user_id

            aid = await _get_owned_personal_automation(uid, raw_aid)
            try:
                with automation_history_context(actor_user_id=uid, action="resume"):
                    updated = await automation_lifecycle.resume_automation(aid, uid)
            except automation_lifecycle.TargetRefused:
                raise _not_found_automation() from None
            if not updated:
                raise _not_found_automation()
            return _format_automation_result(updated)

        return await run_tool(
            "resume_automation",
            scope="automation:write",
            kind="read",
            args_summary={"automation_id": raw_aid},
            fn=_impl,
        )


__all__ = [
    "MAX_PERSONAL_AUTOMATIONS_PER_USER",
    "MIN_AUTOMATION_INTERVAL_SECONDS",
    "register_automation_tools",
]
