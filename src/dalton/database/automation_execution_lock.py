"""Shared execution identity checks and row-locking helpers for automations.

Lock order matches ``settle_execution``: peek the execution's ``automation_id``
without a lock, lock the ``automations`` row, then lock the
``automation_executions`` row whose automation id still matches. A joined
``FOR UPDATE`` / ``FOR SHARE`` of both tables locks the execution first and
deadlocks with settlement.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any

from psycopg.rows import dict_row

from src.dalton.access_tiers import is_internal_or_admin
from src.dalton.company_identity import is_company_system_user
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

# Lock order matches settle_execution: the automation row, then the execution
# row. A joined FOR UPDATE/FOR SHARE of both tables locks the execution first
# and deadlocks with that settlement. The peek is not a lock.
_PEEK_EXECUTION_AUTOMATION_SQL = """
SELECT automation_id::text AS automation_id
FROM automation_executions
WHERE automation_execution_id = %s::uuid
"""

_LOCK_AUTOMATION_FOR_UPDATE_SQL = """
SELECT automation_id::text AS automation_id,
       user_id,
       workspace_id::text AS workspace_id,
       name,
       metadata,
       delivery_config,
       scope,
       notify_storage_mode,
       notify_enabled,
       notify_routes
FROM automations
WHERE automation_id = %s::uuid
FOR UPDATE
"""

_LOCK_AUTOMATION_FOR_SHARE_SQL = """
SELECT automation_id::text AS automation_id,
       user_id,
       workspace_id::text AS workspace_id,
       name,
       metadata,
       delivery_config,
       scope,
       notify_storage_mode,
       notify_enabled,
       notify_routes
FROM automations
WHERE automation_id = %s::uuid
FOR SHARE
"""

_LOCK_EXECUTION_FOR_UPDATE_SQL = """
SELECT automation_execution_id::text AS automation_execution_id,
       automation_id::text AS automation_id,
       status,
       EXTRACT(EPOCH FROM (NOW() - completed_at))::double precision AS completed_age_seconds,
       conversation_thread_id::text AS conversation_thread_id,
       conversation_response_id::text AS conversation_response_id,
       coverage_unit_id::text AS coverage_unit_id,
       coverage_unit_version,
       delivery AS execution_delivery,
       delivery_result AS execution_delivery_result
FROM automation_executions
WHERE automation_execution_id = %s::uuid
  AND automation_id = %s::uuid
FOR UPDATE
"""

_LOCK_EXECUTION_FOR_SHARE_SQL = """
SELECT automation_execution_id::text AS automation_execution_id,
       automation_id::text AS automation_id,
       status,
       EXTRACT(EPOCH FROM (NOW() - completed_at))::double precision AS completed_age_seconds,
       conversation_thread_id::text AS conversation_thread_id,
       conversation_response_id::text AS conversation_response_id,
       coverage_unit_id::text AS coverage_unit_id,
       coverage_unit_version,
       delivery AS execution_delivery,
       delivery_result AS execution_delivery_result
FROM automation_executions
WHERE automation_execution_id = %s::uuid
  AND automation_id = %s::uuid
FOR SHARE
"""


def _clean_identity(
    *,
    user_id: str,
    workspace_id: str,
    thread_id: str,
    run_id: str,
    automation_id: str,
    execution_id: str,
    continues_run_id: str | None = None,
) -> dict[str, str]:
    identity = {
        "user_id": str(user_id or "").strip(),
        "workspace_id": str(workspace_id or "").strip(),
        "thread_id": str(thread_id or "").strip(),
        "run_id": str(run_id or "").strip(),
        "automation_id": str(automation_id or "").strip(),
        "execution_id": str(execution_id or "").strip(),
    }
    continues = str(continues_run_id or "").strip()
    if continues:
        identity["continues_run_id"] = continues
    return identity


def _early_identity_code(identity: Mapping[str, str]) -> str | None:
    if not all(identity.get(key) for key in (
        "user_id",
        "workspace_id",
        "thread_id",
        "run_id",
        "automation_id",
        "execution_id",
    )):
        return "not_automation_run"
    if not _UUID_RE.fullmatch(identity["execution_id"]):
        return "invalid_execution"
    return None


def check_execution_identity(
    row: Mapping[str, Any] | None,
    identity: Mapping[str, str],
) -> str | None:
    if row is None:
        return "invalid_execution"
    if str(row.get("user_id") or "").strip() != identity["user_id"]:
        return "owner_mismatch"
    row_workspace = str(row.get("workspace_id") or "").strip().lower()
    if not row_workspace or row_workspace != identity["workspace_id"].lower():
        return "workspace_mismatch"
    row_automation = str(row.get("automation_id") or "").strip().lower()
    if not row_automation or row_automation != identity["automation_id"].lower():
        return "not_automation_run"
    row_thread = str(row.get("conversation_thread_id") or "").strip().lower()
    if not row_thread or row_thread != identity["thread_id"].lower():
        return "thread_mismatch"
    # A retry or approval resume of the execution's run reports for it after
    # the firing settled: the row still names the run it continues.
    continues = identity.get("continues_run_id")
    row_run = str(row.get("conversation_response_id") or "").strip().lower()
    if not row_run or row_run != (continues or identity["run_id"]).lower():
        return "run_mismatch"
    if not continues and str(row.get("status") or "").strip().lower() != "running":
        return "execution_not_running"
    return None


async def is_automation_execution_account_allowed(user_id: str) -> bool:
    """Return True when ``user_id`` may act as an automation execution account.

    A company task runs as the company identity, which reports as itself.
    """
    return is_company_system_user(user_id) or await is_internal_or_admin(user_id)


async def verify_automation_execution_identity(
    *,
    user_id: str,
    workspace_id: str,
    thread_id: str,
    run_id: str,
    automation_id: str,
    execution_id: str,
    continues_run_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Verify server run identity against ``automations`` + ``automation_executions``.

    Returns the locked execution/task row dict when ``check_execution_identity``
    passes, or ``None`` on any mismatch, invalid UUID, or lookup error.
    """
    identity = _clean_identity(
        user_id=user_id,
        workspace_id=workspace_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=automation_id,
        execution_id=execution_id,
        continues_run_id=continues_run_id,
    )
    if _early_identity_code(identity) is not None:
        return None
    if not _UUID_RE.fullmatch(identity["automation_id"]):
        return None
    try:
        async with get_db_connection(conn) as owned:
            async with owned.transaction():
                async with owned.cursor(row_factory=dict_row) as cur:
                    row = await lock_report_execution(
                        cur,
                        identity["execution_id"],
                        for_update=False,
                    )
                    if check_execution_identity(row, identity) is not None:
                        return None
                    return row
    except Exception as exc:
        logger.warning(
            "Could not verify automation execution %s for automation %s: %s",
            execution_id,
            automation_id,
            exc,
        )
        return None


async def lock_report_execution(
    cur: Any,
    execution_id: str,
    *,
    for_update: bool,
) -> dict[str, Any] | None:
    """Lock the task row, then its execution row, and return both.

    ``for_update`` is the submit path (``FOR UPDATE``). Status uses ``FOR SHARE``.
    Both paths peek the execution's ``automation_id`` without a lock, lock that
    ``automations`` row, then lock the ``automation_executions`` row whose
    automation id still matches. Settlement takes ``FOR NO KEY UPDATE`` on the
    task and then ``FOR UPDATE`` on the execution; this function takes the task
    first so the two wait in one order. Returns None when either row is gone
    or the execution no longer belongs to the locked task.
    """
    await cur.execute(_PEEK_EXECUTION_AUTOMATION_SQL, (execution_id,))
    peeked = await cur.fetchone()
    if not isinstance(peeked, Mapping):
        return None
    automation_id = str(peeked.get("automation_id") or "").strip()
    if not automation_id:
        return None
    await cur.execute(
        _LOCK_AUTOMATION_FOR_UPDATE_SQL if for_update else _LOCK_AUTOMATION_FOR_SHARE_SQL,
        (automation_id,),
    )
    automation = await cur.fetchone()
    if not isinstance(automation, Mapping):
        return None
    await cur.execute(
        _LOCK_EXECUTION_FOR_UPDATE_SQL if for_update else _LOCK_EXECUTION_FOR_SHARE_SQL,
        (execution_id, automation_id),
    )
    execution = await cur.fetchone()
    if not isinstance(execution, Mapping):
        return None
    locked_task = str(automation.get("automation_id") or "").strip()
    locked_execution_task = str(execution.get("automation_id") or "").strip()
    if not locked_task or locked_task != locked_execution_task or locked_task != automation_id:
        return None
    return {
        "automation_execution_id": execution.get("automation_execution_id"),
        "automation_id": locked_execution_task,
        "status": execution.get("status"),
        "completed_age_seconds": execution.get("completed_age_seconds"),
        "conversation_thread_id": execution.get("conversation_thread_id"),
        "conversation_response_id": execution.get("conversation_response_id"),
        "user_id": automation.get("user_id"),
        "workspace_id": automation.get("workspace_id"),
        "name": automation.get("name"),
        "metadata": automation.get("metadata"),
        "delivery_config": automation.get("delivery_config"),
        "scope": automation.get("scope"),
        "notify_storage_mode": automation.get("notify_storage_mode"),
        "notify_enabled": automation.get("notify_enabled"),
        "notify_routes": automation.get("notify_routes"),
        "execution_delivery": (
            execution.get("execution_delivery")
            if "execution_delivery" in execution
            else execution.get("delivery")
        ),
        "execution_delivery_result": (
            execution.get("execution_delivery_result")
            if "execution_delivery_result" in execution
            else execution.get("delivery_result")
        ),
        "coverage_unit_id": execution.get("coverage_unit_id"),
        "coverage_unit_version": execution.get("coverage_unit_version"),
    }


__all__ = [
    "_LOCK_AUTOMATION_FOR_SHARE_SQL",
    "_LOCK_AUTOMATION_FOR_UPDATE_SQL",
    "_LOCK_EXECUTION_FOR_SHARE_SQL",
    "_LOCK_EXECUTION_FOR_UPDATE_SQL",
    "_PEEK_EXECUTION_AUTOMATION_SQL",
    "_UUID_RE",
    "_clean_identity",
    "_early_identity_code",
    "check_execution_identity",
    "is_automation_execution_account_allowed",
    "lock_report_execution",
    "verify_automation_execution_identity",
]
