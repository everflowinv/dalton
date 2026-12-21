"""Personal automation write tools for the Dalton MCP gateway.

Registers three tools requiring ``automation:write``:
- ``create_automation``
- ``pause_automation``
- ``resume_automation``

Calls backend service functions directly (wrapped in ``automation_history_context``),
restricts mutations strictly to ``scope == "personal"`` rows owned by the caller,
and requires caller-owned workspaces (colleague-shared writable workspaces are refused
with ``not_found``). Count checking and creation share a single serialized user
transaction (``acquire_catalog_shared_lock`` -> ``lock_user_automations``).
Frequency (at most hourly across the next ~year in the task's timezone via
``AutomationScheduler._calculate_next_run``) is enforced at ``create_automation`` entry.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from croniter import CroniterError, croniter
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import ValidationError

from src.dalton.autonomy.sector import resolve_user_timezone_name
from src.dalton.database.company_automations import (
    list_automations_for_scope_db,
    resolve_automation_scope_for_write,
)
from src.dalton.database.team_model_catalog import acquire_catalog_shared_lock
from src.dalton.mcp_gateway.agent_tools import _automation_url, _iso
from src.dalton.mcp_gateway.guards import (
    McpToolError,
    hash_text_for_audit,
    run_tool,
)
from src.dalton.mcp_gateway.server import current_mcp_principal
from src.dalton.services.company_automations import automation_history_context
from src.dalton.services.report_delivery import build_missing_report_profile_warning
from src.server.database import automation as auto_db
from src.server.database import workspace as ws_db
from src.server.database.home_workspace import (
    get_home_workspace_id,
    is_home_id,
    is_home_stand_in_id,
)
from src.server.database.pool import get_db_connection
from src.server.models.automation import (
    AutomationCreate,
    _ScheduleFields,
    region_zone,
    zone_or_none,
)
from src.server.services.automation_scheduler import AutomationScheduler
from src.server.services.automations import lifecycle as automation_lifecycle
from src.server.services.llm import user_models
from src.server.utils.pg_sanitize import normalize_uuid

logger = logging.getLogger(__name__)

MAX_PERSONAL_AUTOMATIONS_PER_USER: int = 50
MIN_AUTOMATION_INTERVAL_SECONDS: int = 3600
_CRON_HORIZON_DAYS: int = 366
_CRON_MAX_SAMPLES: int = 10_000
_RANDOM_CRON_TOKEN_RE = re.compile(r"(?<![A-Za-z])[RH](?![A-Za-z])", re.IGNORECASE)
_MIN_NAME_CHARS: int = next(
    int(m.min_length)
    for m in AutomationCreate.model_fields["name"].metadata
    if getattr(m, "min_length", None) is not None
)
_MAX_NAME_CHARS: int = next(
    int(m.max_length)
    for m in AutomationCreate.model_fields["name"].metadata
    if getattr(m, "max_length", None) is not None
)

_READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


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


def _validate_five_field_cron_and_interval(raw_cron: str | None, tz_name: str) -> str:
    """Validate a 5-field cron expression using backend rules and enforce >= 1h real interval."""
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
    if _RANDOM_CRON_TOKEN_RE.search(cleaned):
        raise McpToolError(
            "invalid_argument",
            "cron_expression 不支持随机或散列写法（R / H），请使用固定时间表达式。",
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

    tz = zone_or_none(tz_name)
    if tz is None:
        raise McpToolError(
            "invalid_argument",
            f"未知的 IANA 时区：{tz_name}",
            retryable=False,
        )

    try:
        prev_utc = AutomationScheduler._calculate_next_run(cleaned, tz_name)
        horizon_utc = prev_utc + timedelta(days=_CRON_HORIZON_DAYS)
        cron = croniter(cleaned, prev_utc.astimezone(tz))
        sample_count = 1
        while sample_count < _CRON_MAX_SAMPLES and prev_utc <= horizon_utc:
            nxt_local = cron.get_next(datetime)
            if nxt_local.tzinfo is None:
                nxt_local = nxt_local.replace(tzinfo=tz)
            nxt_utc = nxt_local.astimezone(timezone.utc)
            if (nxt_utc - prev_utc).total_seconds() < MIN_AUTOMATION_INTERVAL_SECONDS:
                raise McpToolError(
                    "invalid_argument",
                    "定时任务频率上限为每小时一次（相邻两次触发间隔至少 60 分钟）。",
                    retryable=False,
                )
            prev_utc = nxt_utc
            sample_count += 1
    except McpToolError:
        raise
    except (CroniterError, ValueError) as exc:
        raise McpToolError(
            "invalid_argument",
            f"cron_expression 无法产生有效的触发时间：{exc}",
            retryable=False,
        ) from None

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

    ws_id = normalize_uuid(cleaned)
    if ws_id is None or is_home_stand_in_id(user_id, ws_id):
        raise _not_found_workspace()

    if is_home_id(user_id, ws_id):
        return get_home_workspace_id(user_id)

    ws_row = await ws_db.get_workspace(ws_id)
    if not ws_row or str(ws_row.get("user_id") or "") != user_id:
        raise _not_found_workspace()
    return ws_id


async def _get_owned_personal_automation(user_id: str, raw_automation_id: str | None) -> str:
    """Verify ``automation_id`` exists, belongs to ``user_id``, has ``scope == 'personal'``, and lives in an owned workspace."""
    cleaned = str(raw_automation_id or "").strip()
    if not cleaned or cleaned.startswith("data:"):
        raise _not_found_automation()
    aid = normalize_uuid(cleaned)
    if aid is None:
        raise _not_found_automation()

    row = await auto_db.get_automation(aid, user_id)
    if not row:
        raise _not_found_automation()
    row_user = str(row.get("user_id") or "")
    row_scope = str(row.get("scope") or "").strip().lower()
    if row_user != user_id or row_scope != "personal":
        raise _not_found_automation()

    ws_id = str(row.get("workspace_id") or "").strip()
    if ws_id:
        try:
            await _resolve_owned_workspace_id(user_id, ws_id)
        except McpToolError:
            raise _not_found_automation() from None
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
            f"参数：name（任务名称，{_MIN_NAME_CHARS}–{_MAX_NAME_CHARS} 字符）、instruction（执行指令）、cron_expression（五字段 cron，最高每小时一次，如 '0 9 * * 1-5'）、"
            "timezone（可选 IANA 时区，默认本人时区，为空用部署时区）、workspace_id（可选，默认本人 Home 工作区，须为本人拥有）。"
            "返回：automation_id、name、status、cron_expression、timezone、workspace_id、next_run_at、dalton_url，"
            "以及 report_delivery_warning（若有）。"
            f"限制：本人个人定时任务上限 {MAX_PERSONAL_AUTOMATIONS_PER_USER} 个（超出返回 limit_reached）。"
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

            if len(clean_name) < _MIN_NAME_CHARS or len(clean_name) > _MAX_NAME_CHARS:
                raise McpToolError(
                    "invalid_argument",
                    f"name 长度须为 {_MIN_NAME_CHARS}–{_MAX_NAME_CHARS} 个字符。",
                    retryable=False,
                )
            if not clean_instruction:
                raise McpToolError(
                    "invalid_argument",
                    "instruction 不能为空。",
                    retryable=False,
                )

            resolved_tz = await _resolve_timezone(uid, raw_tz)
            valid_cron = _validate_five_field_cron_and_interval(raw_cron, resolved_tz)
            target_ws_id = await _resolve_owned_workspace_id(uid, raw_ws)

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

            # Pre-read model_pref outside the transaction so create_automation(conn=...) never opens a second pool connection.
            raw_pref = await user_models.get_model_preference(uid)
            model_pref = raw_pref if isinstance(raw_pref, dict) else {}

            try:
                async with get_db_connection() as tx_conn, tx_conn.transaction():
                    # Lock order matches team_model_catalog requirement: catalog shared lock before user automation lock.
                    await acquire_catalog_shared_lock(tx_conn)
                    await auto_db.lock_user_automations(uid, conn=tx_conn)

                    _rows, total = await list_automations_for_scope_db(
                        scope="personal",
                        caller_user_id=uid,
                        limit=1,
                        offset=0,
                        include_deleted=False,
                        conn=tx_conn,
                    )
                    if total >= MAX_PERSONAL_AUTOMATIONS_PER_USER:
                        raise McpToolError(
                            "limit_reached",
                            f"个人定时任务数量已达上限（最多 {MAX_PERSONAL_AUTOMATIONS_PER_USER} 个），请先删除不再使用的任务后再创建。",
                            retryable=False,
                        )

                    resolved_scope = await resolve_automation_scope_for_write(
                        uid,
                        name=clean_name,
                        workspace_id=target_ws_id,
                        metadata={},
                        conn=tx_conn,
                    )
                    if resolved_scope != "personal":
                        raise McpToolError(
                            "invalid_argument",
                            "这个名称会被识别为研究跟踪任务，请换一个名称。",
                            retryable=False,
                        )

                    with automation_history_context(actor_user_id=uid, action="create"):
                        created = await automation_lifecycle.create_automation(
                            user_id=uid,
                            data=create_data,
                            conn=tx_conn,
                            model_pref=model_pref,
                        )
                    persisted_scope = str(created.get("scope") or "").strip().lower()
                    if persisted_scope != "personal":
                        raise McpToolError(
                            "invalid_argument",
                            "这个名称会被识别为研究跟踪任务，请换一个名称。",
                            retryable=False,
                        )
            except McpToolError:
                raise
            except automation_lifecycle.TargetRefused as exc:
                if exc.field == "workspace_id":
                    raise _not_found_workspace() from None
                raise McpToolError(
                    "invalid_argument",
                    str(exc),
                    retryable=False,
                ) from None
            except (
                automation_lifecycle.AutomationRefusal,
                automation_lifecycle.DeliveryRefused,
                ValueError,
            ) as exc:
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
            "暂停当前用户本人的一条个人定时任务（仅支持 scope=personal、任务及所在工作区均属于本人；"
            "公司任务、他人任务、同事工作区或不存在统一返回 not_found；状态冲突返回 conflict）。"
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
            except (automation_lifecycle.AutomationRefusal, ValueError) as exc:
                raise McpToolError(
                    "conflict",
                    str(exc),
                    retryable=False,
                ) from None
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
            "仅支持 scope=personal、任务及所在工作区均属于本人；公司任务、他人任务、同事工作区或不存在统一返回 not_found；"
            "状态冲突返回 conflict）。"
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
            except (automation_lifecycle.AutomationRefusal, ValueError) as exc:
                raise McpToolError(
                    "conflict",
                    str(exc),
                    retryable=False,
                ) from None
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
